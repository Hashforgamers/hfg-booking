from services.legacy_pass_checkout import pass_order_auth, is_legacy_pass_request, is_legacy_pass_order, claim_legacy_payment, LEGACY_PASS_VERSION
from flask import Blueprint, request, jsonify, current_app, g,  make_response
from services.booking_service import BookingService
from services.desk_payments import refund_shares, split_rows
from services.cafe_payment_policy import PLATFORM_PURPOSES, SELF_ORDERING_OFF_MESSAGE, cafe_context_required
from db.extensions import db
from models.slot import Slot
from models.booking import Booking
from models.booking import Booking
import logging
import random
import os
from rq import Queue
from rq_scheduler import Scheduler
from sqlalchemy import func
from models.transaction import Transaction
from models.availableGame import AvailableGame, available_game_console
from models.vendor import Vendor
from models.user import User
from models.contactInfo import ContactInfo
from models.console import Console
from models.voucher import Voucher
from models.voucherRedemptionLog import VoucherRedemptionLog
from models.paymentTransactionMapping import PaymentTransactionMapping
from models.bookingGatewayPayment import BookingGatewayPayment
from models.userHashCoin import UserHashCoin
from models.accessBookingCode import AccessBookingCode
from models.bookingExtraService  import BookingExtraService
from models.bookingSquadMember import BookingSquadMember
from models.extraServiceCategory import ExtraServiceCategory
from models.extraServiceMenu import ExtraServiceMenu
from models.passModels import UserPass, PassRedemptionLog
from models.consolePricingOffer import ConsolePricingOffer
from models.controllerPricingRule import ControllerPricingRule
from models.controllerPricingTier import ControllerPricingTier  # noqa: F401 (mapper registration)
from models.vendorTaxProfile import VendorTaxProfile
from models.squadPricingRule import SquadPricingRule
from models.timeWallet import TimeWalletAccount, TimeWalletLedger
from models.monthlyCredit import MonthlyCreditAccount, MonthlyCreditLedger
from datetime import datetime, timedelta, timezone, date
import pytz
from flask import current_app, jsonify
from sqlalchemy.orm import joinedload

IST = pytz.timezone("Asia/Kolkata")

# Squad discount baseline used when vendor has not configured custom rules.
SQUAD_DEFAULT_DISCOUNT_BASELINE = {
    2: 0,
    3: 3,
    4: 5,
    5: 8,
    6: 10,
    7: 12,
    8: 15,
    9: 18,
    10: 20,
}

from sqlalchemy.sql import text
from sqlalchemy.orm import joinedload
from sqlalchemy import and_, or_, cast, String
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy import func, distinct
from services.walkin_contact import storable_contact, public_email, public_phone
from services.flex_timing import FlexError
from services.mail_service import booking_mail, reject_booking_mail, extra_booking_time_mail, vendor_booking_notification_mail
from services.console_catalog_service import (
    get_merged_console_catalog,
    resolve_console_capabilities,
    normalize_console_slug,
    legacy_console_group,
)

from models.hashWallet import HashWallet
from models.hashWalletTransaction import HashWalletTransaction
import time
import json
import base64
import html
import requests
import hmac
import hashlib
import razorpay
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from services.security import auth_required_self
from services.vendor_access import require_vendor_permission, internal_booking_headers
from services import app_checkout, app_offers, gamer_food_orders, payment_alerts
from services.slot_capacity import booking_units

from utils.realtime import build_booking_event_payload
from utils.vendor_route_guard import token_vendor_id
from utils.realtime import emit_booking_event
from utils.realtime import sanitize_realtime_payload

import uuid
from collections import defaultdict
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from utils.common import generate_fid, generate_access_code, get_razorpay_keys

booking_blueprint = Blueprint('bookings', __name__)
_ASYNC_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="booking-bg")
_READ_MICROCACHE = {}
_READ_MICROCACHE_LOCK = Lock()
_SCHEMA_INIT_LOCK = Lock()
_VENDOR_PAY_AT_CAFE_SETTINGS_READY = False
_PAY_AT_CAFE_ACTION_LOGS_READY = False


def _read_cache_get(cache_key):
    now_ts = time.time()
    with _READ_MICROCACHE_LOCK:
        item = _READ_MICROCACHE.get(cache_key)
        if not item:
            return None
        if item["expires_at"] <= now_ts:
            _READ_MICROCACHE.pop(cache_key, None)
            return None
        return item["payload"]


def _read_cache_set(cache_key, payload, ttl_sec):
    ttl = max(int(ttl_sec or 0), 1)
    max_items = int(current_app.config.get("READ_MICROCACHE_MAX_ITEMS", 25000))
    with _READ_MICROCACHE_LOCK:
        if len(_READ_MICROCACHE) >= max_items:
            _READ_MICROCACHE.pop(next(iter(_READ_MICROCACHE)), None)
        _READ_MICROCACHE[cache_key] = {"payload": payload, "expires_at": time.time() + ttl}


def _read_cache_invalidate_prefix(prefix: str):
    if not prefix:
        return 0
    removed = 0
    with _READ_MICROCACHE_LOCK:
        keys = [k for k in _READ_MICROCACHE.keys() if str(k).startswith(prefix)]
        for key in keys:
            _READ_MICROCACHE.pop(key, None)
            removed += 1
    return removed


def _invalidate_user_bookings_cache(user_id):
    return _read_cache_invalidate_prefix(f"user-bookings|u:{int(user_id)}|") if user_id else 0


def _invalidate_pay_at_cafe_vendor_cache(vendor_id: int):
    prefix = f"pay-at-cafe|v:{int(vendor_id)}|"
    return _read_cache_invalidate_prefix(prefix)



def get_effective_price(vendor_id: int, available_game) -> float:
    """
    Returns offered_price if an active pricing offer exists right now,
    otherwise returns the default single_slot_price.
    """
    now_ist = datetime.now(IST)
    current_date = now_ist.date()
    current_time = now_ist.time().replace(tzinfo=None)

    current_offer = (
        ConsolePricingOffer.query
        .filter(
            ConsolePricingOffer.vendor_id == vendor_id,
            ConsolePricingOffer.available_game_id == available_game.id,
            ConsolePricingOffer.is_active == True,
            ConsolePricingOffer.start_date <= current_date,
            ConsolePricingOffer.end_date >= current_date,
            or_(
                and_(
                    ConsolePricingOffer.start_date == ConsolePricingOffer.end_date,
                    ConsolePricingOffer.start_time <= current_time,
                    ConsolePricingOffer.end_time > current_time
                ),
                and_(
                    ConsolePricingOffer.start_date == current_date,
                    ConsolePricingOffer.end_date > current_date,
                    ConsolePricingOffer.start_time <= current_time
                ),
                and_(
                    ConsolePricingOffer.start_date < current_date,
                    ConsolePricingOffer.end_date == current_date,
                    ConsolePricingOffer.end_time > current_time
                ),
                and_(
                    ConsolePricingOffer.start_date < current_date,
                    ConsolePricingOffer.end_date > current_date
                )
            )
        )
        .order_by(ConsolePricingOffer.offered_price.asc())
        .first()
    )
    if current_offer is not None:
        return min(float(current_offer.offered_price), float(available_game.single_slot_price))
    return float(available_game.single_slot_price)


def _json_text_equals(column, key: str, value: str):
    """
    Dialect-safe JSON text comparison (SQLAlchemy 2.0 removed .astext).
    """
    return func.replace(cast(column[key], String), '"', '') == str(value)


def _parse_json_details(raw_value):
    if raw_value is None:
        return {}
    if isinstance(raw_value, dict):
        return raw_value
    if isinstance(raw_value, str):
        try:
            parsed = json.loads(raw_value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _menu_stock_qty(menu_item):
    qty = getattr(menu_item, "stock_quantity", None)
    if qty is None:
        return None
    try:
        return int(qty)
    except (TypeError, ValueError):
        return None


def _menu_stock_unit(menu_item):
    return str(getattr(menu_item, "stock_unit", None) or "units")


def _ensure_menu_stock_available(menu_item, required_qty: int):
    """
    Returns (is_available, error_message_or_none). stock_quantity=None means unlimited.
    """
    required = max(int(required_qty or 0), 0)
    available_qty = _menu_stock_qty(menu_item)
    if available_qty is None:
        return True, None
    if available_qty < required:
        return (
            False,
            f"Insufficient stock for '{menu_item.name}'. Required {required} {_menu_stock_unit(menu_item)}, available {available_qty}.",
        )
    return True, None


def _consume_menu_stock(menu_item, quantity: int):
    """
    Decrement stock in-memory; caller transaction controls commit/rollback.
    """
    requested = max(int(quantity or 0), 0)
    available_qty = _menu_stock_qty(menu_item)
    if available_qty is None:
        return
    menu_item.stock_quantity = max(0, available_qty - requested)


def resolve_app_fee_amount(amount: float, payload=None, source_channel=None) -> float:
    """
    Resolve app fee (platform fee) for transparency.
    App fee must be applied only for app-origin bookings.
    Priority (for app-origin only): explicit app_fee_amount > app_fee_percent > config defaults.
    """
    try:
        amount_val = max(float(amount or 0.0), 0.0)
    except (TypeError, ValueError):
        amount_val = 0.0

    data = payload or {}
    resolved_source = str(
        source_channel
        or data.get("source_channel")
        or data.get("sourceChannel")
        or data.get("booking_source")
        or data.get("bookingSource")
        or ""
    ).strip().lower()
    if resolved_source and resolved_source != "app":
        return 0.0

    explicit_amount_present = ("app_fee_amount" in data) or ("appFeeAmount" in data)
    explicit_percent_present = ("app_fee_percent" in data) or ("appFeePercent" in data)

    fee_amount = data.get("app_fee_amount") if "app_fee_amount" in data else data.get("appFeeAmount")
    fee_percent = data.get("app_fee_percent") if "app_fee_percent" in data else data.get("appFeePercent")

    if explicit_amount_present:
        try:
            resolved = float(fee_amount or 0)
        except (TypeError, ValueError):
            resolved = 0.0
        return max(resolved, 0.0)

    if explicit_percent_present:
        try:
            percent_val = float(fee_percent or 0)
        except (TypeError, ValueError):
            percent_val = 0.0
        return round(amount_val * percent_val / 100.0, 2) if percent_val > 0 else 0.0

    # Config defaults (apply flat only if > 0, otherwise percent)
    config_percent = float(current_app.config.get("APP_FEE_PERCENT", 0) or 0)
    config_flat = float(current_app.config.get("APP_FEE_FLAT", 0) or 0)
    if config_flat > 0:
        return round(config_flat, 2)
    if config_percent > 0:
        return round(amount_val * config_percent / 100.0, 2)

    return 0.0


def _resolve_pay_at_cafe_batch(bookings_query, batch_id, booking, vendor_id, action_label):
    """
    Resolve pay-at-cafe squad bookings by batch_id with a safe fallback that
    avoids JSON-operator incompatibilities across dialects.
    """
    if not batch_id:
        return [booking]

    try:
        bookings = (
            bookings_query
            .filter(_json_text_equals(Booking.squad_details, "batch_id", batch_id))
            .all()
        )
        if bookings:
            return bookings
    except Exception as err:
        current_app.logger.warning(
            "Pay-at-cafe %s batch SQL filter failed vendor_id=%s batch_id=%s err=%s",
            action_label,
            vendor_id,
            batch_id,
            err,
        )

    # Fallback: filter in Python for maximum compatibility
    try:
        pending = bookings_query.all()
        filtered = [
            b for b in pending
            if _parse_json_details(b.squad_details).get("batch_id") == batch_id
        ]
        if filtered:
            current_app.logger.info(
                "Pay-at-cafe %s batch fallback matched vendor_id=%s batch_id=%s count=%s",
                action_label,
                vendor_id,
                batch_id,
                len(filtered),
            )
            return filtered
    except Exception as err:
        current_app.logger.warning(
            "Pay-at-cafe %s batch fallback failed vendor_id=%s batch_id=%s err=%s",
            action_label,
            vendor_id,
            batch_id,
            err,
        )

    # Final fallback: single booking
    return [booking]


def _pricing_log_enabled() -> bool:
    try:
        return bool(current_app.config.get("LOG_BOOKING_PRICING"))
    except Exception:
        return False


def _log_pricing_event(event: str, **fields):
    if not _pricing_log_enabled():
        return
    safe_fields = {k: v for k, v in fields.items() if v is not None}
    try:
        payload = json.dumps(safe_fields, default=str, ensure_ascii=True)
    except Exception:
        payload = str(safe_fields)
    current_app.logger.info("pricing.%s %s", event, payload)


DEFAULT_VENDOR_BOOKING_FIELD_CONFIG = {
    "name": {"visible": True, "required": True},
    # Walk-ins (e.g. kids) may have no phone or email: name alone is enough.
    "phone": {"visible": True, "required": False},
    "email": {"visible": True, "required": False},
}
_VENDOR_BOOKING_FIELD_PREF_TABLE_READY = False


def _to_bool(value, default=False):
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(default)


def _ensure_vendor_booking_field_preferences_table():
    global _VENDOR_BOOKING_FIELD_PREF_TABLE_READY
    if _VENDOR_BOOKING_FIELD_PREF_TABLE_READY:
        return
    try:
        db.session.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS vendor_booking_field_preferences (
                    vendor_id INTEGER PRIMARY KEY REFERENCES vendors(id) ON DELETE CASCADE,
                    require_name BOOLEAN NOT NULL DEFAULT TRUE,
                    show_phone BOOLEAN NOT NULL DEFAULT TRUE,
                    require_phone BOOLEAN NOT NULL DEFAULT TRUE,
                    show_email BOOLEAN NOT NULL DEFAULT TRUE,
                    require_email BOOLEAN NOT NULL DEFAULT FALSE,
                    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW()
                )
                """
            )
        )
        db.session.commit()
        _VENDOR_BOOKING_FIELD_PREF_TABLE_READY = True
    except Exception:
        db.session.rollback()
        raise


def _normalize_vendor_booking_field_config(payload):
    incoming = payload or {}

    show_phone = _to_bool(incoming.get("show_phone", True), True)
    show_email = _to_bool(incoming.get("show_email", True), True)
    require_phone = _to_bool(incoming.get("require_phone", False), False)
    require_email = _to_bool(incoming.get("require_email", False), False)

    # Required contact field must be visible.
    if require_phone:
        show_phone = True
    if require_email:
        show_email = True

    # Desk workflow preference: optional email should not clutter booking form.
    if not require_email:
        show_email = False

    if not show_phone and not show_email:
        # Keep phone on the form so staff can still capture it when available.
        show_phone = True

    # If hidden, it cannot remain required.
    if not show_phone:
        require_phone = False
    if not show_email:
        require_email = False

    return {
        "name": {"visible": True, "required": True},
        "phone": {"visible": bool(show_phone), "required": bool(require_phone)},
        "email": {"visible": bool(show_email), "required": bool(require_email)},
    }, None


def _load_vendor_booking_field_config(vendor_id: int):
    default_config = {
        "name": dict(DEFAULT_VENDOR_BOOKING_FIELD_CONFIG["name"]),
        "phone": dict(DEFAULT_VENDOR_BOOKING_FIELD_CONFIG["phone"]),
        "email": dict(DEFAULT_VENDOR_BOOKING_FIELD_CONFIG["email"]),
    }
    try:
        _ensure_vendor_booking_field_preferences_table()
        row = db.session.execute(
            text(
                """
                SELECT
                    require_name,
                    show_phone,
                    require_phone,
                    show_email,
                    require_email
                FROM vendor_booking_field_preferences
                WHERE vendor_id = :vendor_id
                """
            ),
            {"vendor_id": int(vendor_id)},
        ).fetchone()

        if not row:
            return default_config

        mapping = row._mapping if hasattr(row, "_mapping") else {}
        normalized, err = _normalize_vendor_booking_field_config(
            {
                "show_phone": mapping.get("show_phone"),
                "require_phone": mapping.get("require_phone"),
                "show_email": mapping.get("show_email"),
                "require_email": mapping.get("require_email"),
            }
        )
        if err:
            current_app.logger.warning(
                "Invalid vendor booking field config detected vendor_id=%s err=%s",
                vendor_id,
                err,
            )
            return default_config
        return normalized
    except Exception as err:
        db.session.rollback()
        current_app.logger.warning(
            "Failed to load vendor booking field config vendor_id=%s err=%s",
            vendor_id,
            err,
        )
        return default_config


def _save_vendor_booking_field_config(vendor_id: int, config: dict):
    _ensure_vendor_booking_field_preferences_table()
    db.session.execute(
        text(
            """
            INSERT INTO vendor_booking_field_preferences
                (vendor_id, require_name, show_phone, require_phone, show_email, require_email, updated_at)
            VALUES
                (:vendor_id, TRUE, :show_phone, :require_phone, :show_email, :require_email, NOW())
            ON CONFLICT (vendor_id)
            DO UPDATE SET
                require_name = EXCLUDED.require_name,
                show_phone = EXCLUDED.show_phone,
                require_phone = EXCLUDED.require_phone,
                show_email = EXCLUDED.show_email,
                require_email = EXCLUDED.require_email,
                updated_at = NOW()
            """
        ),
        {
            "vendor_id": int(vendor_id),
            "show_phone": bool(config["phone"]["visible"]),
            "require_phone": bool(config["phone"]["required"]),
            "show_email": bool(config["email"]["visible"]),
            "require_email": bool(config["email"]["required"]),
        },
    )
    db.session.commit()


def _compute_pay_at_cafe_pricing(vendor_id: int, available_game, squad_details: dict, booking_date=None, slot_obj=None,
                                 include_controller: bool = True, offers_in_app=()):
    """
    Resolve pay-at-cafe pricing with squad support.
    include_controller: extra controllers are hired once for a squad visit, so
    callers pricing a multi-slot squad batch pass False for every slot but the
    first (app confirm, dashboard newBooking and pricing-preview charge them once).
    Returns dict: base_amount, discounted_amount, final_amount, controller_amount, controller_qty,
    player_count, pricing_mode, console_group, discount_percent.
    """
    base_price = None
    if booking_date is not None:
        try:
            base_price = float(get_effective_price_for_schedule(vendor_id, available_game, booking_date, slot_obj, offers_in_app) or 0.0)
        except Exception as pricing_err:
            current_app.logger.warning(
                "Pay-at-cafe schedule pricing failed vendor_id=%s game_id=%s date=%s err=%s",
                vendor_id, getattr(available_game, "id", None), booking_date, pricing_err
            )
            base_price = None
    if base_price is None:
        base_price = float(get_effective_price(vendor_id, available_game) or 0.0)
    details = squad_details if isinstance(squad_details, dict) else {}
    if not details.get("enabled"):
        return {
            "base_amount": base_price,
            "discounted_amount": 0.0,
            "final_amount": base_price,
            "controller_amount": 0.0,
            "controller_qty": 0,
            "player_count": 1,
            "pricing_mode": "solo_only",
            "console_group": _resolve_console_group(getattr(available_game, "game_name", "") or "", vendor_id=vendor_id),
            "discount_percent": 0.0,
        }

    console_group = str(
        details.get("console_group") or _resolve_console_group(getattr(available_game, "game_name", "") or "", vendor_id=vendor_id)
    ).lower()
    pricing_mode = str(
        details.get("pricing_mode") or _resolve_squad_pricing_mode(getattr(available_game, "game_name", "") or "", vendor_id=vendor_id)
    ).lower()
    try:
        player_count = int(details.get("player_count") or details.get("playerCount") or 1)
    except (TypeError, ValueError):
        player_count = 1
    player_count = max(player_count, 1)

    discount_percent = float(
            details.get("discount_percent")
            or _resolve_squad_discount_percent(
                getattr(available_game, "game_name", "") or "",
                player_count,
                policy=_load_squad_pricing_policy(vendor_id),
                vendor_id=vendor_id,
            )
            or 0.0
    )

    controller_qty = int(details.get("suggested_extra_controller_qty") or details.get("suggestedExtraControllerQty") or 0)
    if pricing_mode == "controller_pricing":
        controller_qty = max(controller_qty, player_count - 1)
    if not include_controller:
        controller_qty = 0
    controller_amount = 0.0

    if _requires_multi_console_units(getattr(available_game, "game_name", "") or "", vendor_id=vendor_id):
        base_amount = base_price * player_count
        discount_amount = (base_amount * discount_percent / 100.0) if pricing_mode == "squad_discount" else 0.0
        final_amount = max(base_amount - discount_amount, 0.0)
        return {
            "base_amount": base_amount,
            "discounted_amount": discount_amount,
            "final_amount": final_amount,
            "controller_amount": 0.0,
            "controller_qty": 0,
            "player_count": player_count,
            "pricing_mode": pricing_mode,
            "console_group": console_group,
            "discount_percent": discount_percent,
        }

    if is_controller_pricing_supported(getattr(available_game, "game_name", "") or "", vendor_id=vendor_id) and pricing_mode == "controller_pricing" and controller_qty > 0:
        computed_controller_fare = calculate_extra_controller_fare(
            vendor_id=vendor_id,
            available_game_id=available_game.id,
            quantity=controller_qty,
        )
        if computed_controller_fare is None:
            current_app.logger.warning(
                "Pay-at-cafe controller pricing missing vendor_id=%s game_id=%s qty=%s",
                vendor_id, available_game.id, controller_qty
            )
            raise ValueError("Controller pricing is not configured for this console")
        else:
            controller_amount = float(computed_controller_fare or 0.0)

    base_amount = base_price
    final_amount = max(base_amount + controller_amount, 0.0)
    return {
        "base_amount": base_amount,
        "discounted_amount": 0.0,
        "final_amount": final_amount,
        "controller_amount": controller_amount,
        "controller_qty": max(controller_qty, 0),
        "player_count": player_count,
        "pricing_mode": pricing_mode,
        "console_group": console_group,
        "discount_percent": discount_percent,
    }


def get_effective_price_for_schedule(vendor_id: int, available_game, booking_date, slot_obj=None, offers_in_app=()) -> float:
    """
    Returns offered price for the selected booking date/slot window if an active pricing
    offer exists for that schedule. Falls back to the game base price.
    offers_in_app: app offers, passed only when pricing a booking made in the Hash app or on the website.
    """
    if not available_game:
        return 0.0

    try:
        if isinstance(booking_date, str):
            booking_date = datetime.strptime(booking_date, "%Y-%m-%d").date()
    except ValueError:
        return float(available_game.single_slot_price or 0.0)

    from services.app_offers import app_price
    from services.pricing_math import effective_price, slot_window
    if slot_obj is None:
        # Date-only estimates cannot assume that an offer covers an unspecified slot.
        return float(available_game.single_slot_price or 0)
    start, end = slot_window(booking_date, slot_obj.start_time, slot_obj.end_time)
    from services.variant_pricing import variant_slot_price
    variant = variant_slot_price(vendor_id, getattr(available_game, "id", None), int((end - start).total_seconds() // 60))
    if variant is not None:
        # Rate-card device: the desk's default rate, like the desk (offers are
        # not applied to rate cards on any channel). App-only offers do apply.
        return float(app_price(variant, variant, offers_in_app, start, end))
    offers = ConsolePricingOffer.query.filter(
        ConsolePricingOffer.vendor_id == vendor_id,
        ConsolePricingOffer.available_game_id == available_game.id,
        ConsolePricingOffer.is_active == True,
        ConsolePricingOffer.start_date <= end.date(),
        ConsolePricingOffer.end_date >= start.date(),
    ).all()
    price = effective_price(available_game.single_slot_price, offers, start, end)
    return float(app_price(price, available_game.single_slot_price, offers_in_app, start, end))


def _resolve_available_game_for_vendor(vendor_id: int, console_type: str = None, console_id: int = None, game_id: int = None):
    """
    Resolve the available game row using explicit game_id first, then console_id, then console type.
    Mirrors the dashboard booking resolution strategy so app preview stays aligned.
    """
    resolved_game = None

    if game_id:
        resolved_game = db.session.query(AvailableGame).filter_by(vendor_id=vendor_id, id=game_id).first()
        if resolved_game:
            return resolved_game

    if console_id:
        resolved_game = db.session.query(AvailableGame).filter_by(vendor_id=vendor_id, id=console_id).first()
        if resolved_game:
            return resolved_game

    console_type_lower = normalize_console_slug(console_type)
    if not console_type_lower:
        return db.session.query(AvailableGame).filter_by(vendor_id=vendor_id).first()

    pattern_groups = {
        "pc": ["%pc%", "%gaming%", "%computer%"],
        "playstation": ["%ps%", "%ps4%", "%ps5%", "%playstation%", "%sony%"],
        "xbox": ["%xbox%", "%microsoft%"],
        "vr_headset": ["%vr%", "%virtual%", "%reality%"],
        "nintendo_switch": ["%switch%", "%nintendo%"],
        "steam_deck": ["%steam%", "%deck%"],
        "arcade_cabinet": ["%arcade%"],
        "racing_rig": ["%racing%", "%rig%", "%sim%"],
        "simulator": ["%simulator%", "%sim%"],
    }

    for pattern in pattern_groups.get(console_type_lower, [f"%{console_type_lower.replace('_', '%')}%"]):
        resolved_game = db.session.query(AvailableGame).filter(
            AvailableGame.vendor_id == vendor_id,
            AvailableGame.game_name.ilike(pattern)
        ).first()
        if resolved_game:
            return resolved_game

    return db.session.query(AvailableGame).filter_by(vendor_id=vendor_id).first()


def _desk_rate_line_prices(vendor_id, available_game, lines, booked_date, offers_in_app=()):
    """Rate-card checkout prices {key: rupees} for solo app lines [(key, slot)], or {}.

    Only when DESK_RATE_CHECKOUT_VENDORS turns it on for this cafe (off by
    default) and the lines are one back-to-back run on this device whose
    standard desk rate card gives a different total than the slot sum, e.g.
    6 x ₹50 slots on a 1h ₹100 / 2h ₹180 / 3h ₹270 card = ₹270, split ₹45 a
    slot. Same rule as GET /api/bookings/rate-quote. {} keeps today's prices.
    {} too when app-only offers make the slots cost no more than the rate card.
    """
    from services.desk_rate_quote import checkout_enabled, quoted_line_prices
    if not lines or available_game is None or not checkout_enabled(vendor_id):
        return {}
    try:
        from controllers.desk_rate_quote_controller import _load_cards
        cards = _load_cards(vendor_id, available_game.id)
        if not cards:
            return {}
        slot_prices = [
            get_effective_price_for_schedule(vendor_id, available_game, booked_date, slot) for _, slot in lines
        ]
        prices = quoted_line_prices(lines, slot_prices, cards)
        if prices and offers_in_app and sum(
            get_effective_price_for_schedule(vendor_id, available_game, booked_date, slot, offers_in_app)
            for _, slot in lines
        ) <= float(sum(prices.values())):
            return {}
    except Exception:
        current_app.logger.exception(
            "Desk rate checkout pricing failed vendor_id=%s game_id=%s; using slot prices",
            vendor_id, getattr(available_game, "id", None),
        )
        return {}
    return {key: float(price) for key, price in prices.items()}


def calculate_extra_controller_fare(vendor_id: int, available_game_id: int, quantity: int, minutes: int = None):
    """
    Calculate controller fare using tiered pricing rules.
    If no rule exists, returns None; paid checkout must reject missing pricing.
    minutes: session length. Cafes on "per hour" controller charging pay the tiered
    price per hour (30-minute blocks); unknown length counts as one hour.
    """
    if type(quantity) is not int or not 0 <= quantity <= 64:
        raise ValueError("Controller quantity must be an integer from 0 to 64")
    if quantity == 0:
        return 0.0

    rule = ControllerPricingRule.query.filter_by(
        vendor_id=vendor_id,
        available_game_id=available_game_id,
        is_active=True
    ).first()

    if not rule:
        return None

    from services.pricing_math import controller_total
    from services.controller_charge import apply_mode, charge_mode
    total = controller_total(rule.base_price,
        [{'quantity':tier.quantity, 'total_price':tier.total_price} for tier in rule.tiers if tier.is_active], quantity)
    return float(apply_mode(total, charge_mode(db.session, vendor_id, available_game_id), minutes))


def _resolve_console_capabilities(console_name: str, vendor_id: int = None) -> dict:
    return resolve_console_capabilities(vendor_id=vendor_id, raw_console=console_name)


def is_controller_pricing_supported(console_name: str, vendor_id: int = None) -> bool:
    caps = _resolve_console_capabilities(console_name, vendor_id=vendor_id)
    controller_policy = str(caps.get("controller_policy") or "").strip().lower()
    if controller_policy in {"per_player", "controller_pricing", "optional"}:
        return True

    group = legacy_console_group(caps.get("slug"), caps)
    return group in {"ps", "xbox"}


def _resolve_console_group(console_name: str, vendor_id: int = None) -> str:
    caps = _resolve_console_capabilities(console_name, vendor_id=vendor_id)
    group = legacy_console_group(caps.get("slug"), caps)
    if group == "unknown":
        return str(caps.get("slug") or "unknown").strip().lower() or "unknown"
    return group


def _default_squad_policy_for_max_players(max_players: int):
    max_players = max(2, int(max_players or 2))
    policy = {}
    previous_discount = 0.0
    for players in range(2, max_players + 1):
        if players in SQUAD_DEFAULT_DISCOUNT_BASELINE:
            previous_discount = float(SQUAD_DEFAULT_DISCOUNT_BASELINE[players])
        else:
            previous_discount = min(50.0, previous_discount + 2.0)
        policy[players] = float(previous_discount)
    return policy


def _get_vendor_supported_squad_groups(vendor_id: int):
    groups = {}
    available_games = AvailableGame.query.filter_by(vendor_id=int(vendor_id)).all()
    for game in available_games:
        caps = _resolve_console_capabilities(game.game_name or "", vendor_id=vendor_id)
        if not bool(caps.get("supports_multiplayer")):
            continue
        group = _resolve_console_group(game.game_name or "", vendor_id=vendor_id)
        if not group or group in groups:
            continue
        groups[group] = max(2, int(caps.get("default_capacity") or 2))

    if groups:
        return groups

    # Backward-compatible fallback if vendor catalog/games not ready.
    return {"pc": 10}


def _build_vendor_platform_rules(vendor_id: int, supported_groups: dict = None):
    supported_groups = supported_groups or _get_vendor_supported_squad_groups(vendor_id)
    rules = {}
    if not supported_groups:
        return rules

    available_games = AvailableGame.query.filter_by(vendor_id=int(vendor_id)).all()
    game_by_group = {}
    for game in available_games:
        group = _resolve_console_group(game.game_name or "", vendor_id=vendor_id)
        if group and group not in game_by_group:
            game_by_group[group] = game

    for group, max_players in supported_groups.items():
        game = game_by_group.get(group)
        console_name = game.game_name if game else group
        caps = _resolve_console_capabilities(console_name, vendor_id=vendor_id)
        rules[group] = {
            "enabled": bool(caps.get("supports_multiplayer")),
            "max_players": int(max_players),
            "pricing_mode": _resolve_squad_pricing_mode(console_name, vendor_id=vendor_id),
            "console_slug": str(caps.get("slug") or ""),
            "display_name": str(caps.get("display_name") or console_name),
            "input_mode": str(caps.get("input_mode") or ""),
            "controller_policy": str(caps.get("controller_policy") or ""),
        }
    return rules


def _load_squad_pricing_policy(vendor_id: int, supported_groups: dict = None):
    supported_groups = supported_groups or _get_vendor_supported_squad_groups(vendor_id)
    policy = {
        str(group): _default_squad_policy_for_max_players(max_players)
        for group, max_players in supported_groups.items()
    }
    rows = (
        SquadPricingRule.query
        .filter_by(vendor_id=int(vendor_id))
        .all()
    )

    for group in {str(row.console_group).lower() for row in rows}:
        if group in supported_groups:
            policy[group] = {players: 0.0 for players in range(2, int(supported_groups[group])+1)}
    for row in rows:
        group = str(row.console_group or "").strip().lower()
        if not row.is_active or group not in supported_groups:
            continue
        max_rule_players = int(supported_groups.get(group) or 2)
        if int(row.player_count) < 2 or int(row.player_count) > max_rule_players:
            continue
        policy[group][int(row.player_count)] = float(row.discount_percent or 0)

    return policy


def _max_players_for_console(console_name: str, policy: dict = None, vendor_id: int = None) -> int:
    caps = _resolve_console_capabilities(console_name, vendor_id=vendor_id)
    group = legacy_console_group(caps.get("slug"), caps)
    if group == "unknown":
        group = str(caps.get("slug") or "").strip().lower()

    supported_groups = _get_vendor_supported_squad_groups(vendor_id) if vendor_id else {}
    configured = max(int(caps.get("default_capacity") or 1), int(supported_groups.get(group) or 1))
    if isinstance(policy, dict) and isinstance(policy.get(group), dict) and policy.get(group):
        return max(configured, max(int(k) for k in policy[group].keys()))
    return configured


def _resolve_squad_discount_percent(console_name: str, player_count: int, policy: dict = None, vendor_id: int = None) -> float:
    if player_count <= 1:
        return 0.0
    group = _resolve_console_group(console_name, vendor_id=vendor_id)
    if policy is not None:
        source = policy
    elif vendor_id is not None:
        supported_groups = _get_vendor_supported_squad_groups(vendor_id)
        source = _load_squad_pricing_policy(vendor_id, supported_groups=supported_groups)
    else:
        source = {group: _default_squad_policy_for_max_players(10)}
    grid = source.get(group, {}) if isinstance(source, dict) else {}
    if not grid:
        return 0.0
    capped_players = max(2, min(int(player_count), max(grid.keys())))
    return float(grid.get(capped_players, 0.0))


def _resolve_squad_pricing_mode(console_name: str, vendor_id: int = None) -> str:
    caps = _resolve_console_capabilities(console_name, vendor_id=vendor_id)
    if not bool(caps.get("supports_multiplayer")):
        return "solo_only"

    controller_policy = str(caps.get("controller_policy") or "").strip().lower()
    if controller_policy in {"per_player", "controller_pricing", "optional"}:
        return "controller_pricing"
    return "squad_discount"


def _requires_multi_console_units(console_name: str, vendor_id: int = None) -> bool:
    """
    Backward-compatible guard for squad slot-unit reservation.
    PC-like systems (keyboard/mouse computer setups) consume N parallel slots.
    Controller-led multiplayer remains single-slot + controller pricing.
    """
    caps = _resolve_console_capabilities(console_name, vendor_id=vendor_id)
    if not bool(caps.get("supports_multiplayer")):
        return False

    group = legacy_console_group(caps.get("slug"), caps)
    if group == "pc":
        return True

    input_mode = str(caps.get("input_mode") or "").strip().lower()
    family = str(caps.get("family") or "").strip().lower()
    return input_mode == "keyboard_mouse" or family == "computer"


def _safe_decode_jwt_claims(token: str):
    """
    Decode JWT payload without signature verification for telemetry/audit tagging.
    Never use this for auth decisions.
    """
    try:
        parts = (token or "").split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)  # add base64 padding
        decoded = base64.urlsafe_b64decode(payload.encode("utf-8")).decode("utf-8")
        data = json.loads(decoded)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def resolve_transaction_actor(request_obj, default_source="app"):
    """
    Resolve source + staff attribution for transaction audit logs.
    """
    source_header = (request_obj.headers.get("X-Client-Source") or "").strip().lower()
    fallback_source = str(default_source or "app").strip().lower()
    if fallback_source not in {"app", "dashboard", "kiosk"}:
        fallback_source = "app"
    source_channel = source_header if source_header in {"app", "dashboard", "kiosk"} else fallback_source

    actor = {
        "source_channel": source_channel,
        "staff_id": None,
        "staff_name": None,
        "staff_role": None,
    }

    auth_header = request_obj.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        claims = _safe_decode_jwt_claims(token)

        staff_claim = claims.get("staff")
        if isinstance(staff_claim, dict):
            actor["staff_id"] = str(staff_claim.get("id") or staff_claim.get("staff_id") or "")
            actor["staff_name"] = staff_claim.get("name")
            actor["staff_role"] = staff_claim.get("role")
            actor["source_channel"] = "dashboard"

    return actor


def _coerce_date_value(raw_value):
    if raw_value is None:
        return None
    if isinstance(raw_value, datetime):
        return raw_value.date()
    if isinstance(raw_value, date):
        return raw_value
    if isinstance(raw_value, str):
        text_value = raw_value.strip()
        if not text_value:
            return None
        try:
            if len(text_value) == 8 and text_value.isdigit():
                return datetime.strptime(text_value, "%Y%m%d").date()
            if "T" in text_value:
                return datetime.fromisoformat(text_value).date()
            return datetime.strptime(text_value, "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def _normalize_slot_ids(raw_slot_ids):
    if raw_slot_ids is None:
        return [], []

    if isinstance(raw_slot_ids, (str, int)):
        raw_slot_ids = [raw_slot_ids]

    if not isinstance(raw_slot_ids, list):
        return [], [raw_slot_ids]

    normalized = []
    invalid = []
    seen = set()

    for raw_id in raw_slot_ids:
        try:
            slot_id = int(raw_id)
            if slot_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            invalid.append(raw_id)
            continue

        if slot_id in seen:
            continue
        seen.add(slot_id)
        normalized.append(slot_id)

    return normalized, invalid


def _coerce_int_value(value, default=None):
    if value is None:
        return default
    if isinstance(value, str):
        value = value.strip()
        if value == "":
            return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _ensure_vendor_slot_rows_for_date(vendor_id, game_id, booked_date_obj, slot_ids):
    """
    Self-heal missing VENDOR_<id>_SLOT rows for selected date/slots so direct booking
    doesn't fail only because a date row was not pre-generated.
    """
    if not vendor_id or not game_id or not booked_date_obj or not slot_ids:
        return

    table_name = f"VENDOR_{int(vendor_id)}_SLOT"
    game = AvailableGame.query.filter_by(id=int(game_id), vendor_id=int(vendor_id)).first()
    fallback_available = max(int(getattr(game, "total_slot", 0) or 0), 0)
    if not game or fallback_available == 0:
        return

    requested_slot_ids = [int(sid) for sid in slot_ids if sid is not None]
    valid_slot_ids = [
        int(row[0])
        for row in (
            db.session.query(Slot.id)
            .filter(
                Slot.id.in_(requested_slot_ids),
                Slot.gaming_type_id == int(game_id),
            )
            .all()
        )
    ]

    from controllers.slot_controller import _expected_blocks_for_date
    expected = _expected_blocks_for_date(int(vendor_id), booked_date_obj.strftime('%Y-%m-%d'))
    if expected is not None:
        matching = Slot.query.filter(Slot.id.in_(valid_slot_ids)).all()
        valid_slot_ids = [int(slot.id) for slot in matching
                         if (slot.start_time,slot.end_time) in expected]

    candidate_slot_ids = valid_slot_ids

    for slot_id in candidate_slot_ids:
        db.session.execute(
            text(
                f"""
                INSERT INTO {table_name} (vendor_id, date, slot_id, is_available, available_slot)
                SELECT :vendor_id, :booked_date, :slot_id, TRUE, :available_slot
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM {table_name}
                    WHERE vendor_id = :vendor_id
                      AND date = :booked_date
                      AND slot_id = :slot_id
                )
                ON CONFLICT (vendor_id,date,slot_id) DO NOTHING
                """
            ),
            {
                "vendor_id": int(vendor_id),
                "booked_date": booked_date_obj,
                "slot_id": int(slot_id),
                "available_slot": fallback_available,
            },
        )


def _precheck_slot_booking_eligibility(vendor_id, slot_id, booked_date_obj, required_units):
    """
    Returns None when slot is eligible; otherwise returns a user-safe reason string.
    """
    table_name = f"VENDOR_{int(vendor_id)}_SLOT"
    row = db.session.execute(
        text(
            f"""
            SELECT available_slot, is_available
            FROM {table_name}
            WHERE slot_id = :slot_id AND date = :booked_date
            """
        ),
        {"slot_id": int(slot_id), "booked_date": booked_date_obj},
    ).fetchone()

    if not row:
        return "Slot row not found for selected date."

    available_slot = int(row[0] or 0)
    is_available = bool(row[1])

    if available_slot < int(required_units or 1):
        return f"Slot capacity not available (required {int(required_units or 1)}, available {available_slot})."

    if not is_available:
        return "Slot is marked unavailable."

    from services.live_slot_capacity import load_console_holds, free_console_capacity, out_of_service_units
    slot = db.session.execute(text(
        "SELECT gaming_type_id,start_time,end_time FROM slots WHERE id=:id"
    ), {"id": int(slot_id)}).first()
    if not slot:
        return "Slot not found."
    holds = load_console_holds(vendor_id, [int(slot[0])])
    working = available_slot - out_of_service_units(holds, int(slot[0]), booked_date_obj, slot[1], slot[2])
    if working < int(required_units or 1):
        return "The remaining stations are out of service. Choose another time."
    free = free_console_capacity(holds, int(slot[0]), booked_date_obj, slot[1], slot[2])
    if free < int(required_units or 1):
        return "Consoles are occupied or reserved. Check out the active session or choose another time."
    return None


def resolve_booking_booked_date(booking, fallback_date=None):
    if not booking:
        return _coerce_date_value(fallback_date) or datetime.utcnow().date()

    direct_value = getattr(booking, "booked_date", None)
    resolved = _coerce_date_value(direct_value)
    if resolved:
        return resolved

    details = booking.squad_details if isinstance(booking.squad_details, dict) else {}
    resolved = _coerce_date_value(details.get("booked_date") or details.get("book_date"))
    if resolved:
        return resolved

    transaction_day = db.session.execute(text('SELECT MIN(booked_date) FROM transactions WHERE booking_id=:id'),
        {'id':booking.id}).scalar()
    resolved = _coerce_date_value(transaction_day)
    if resolved:
        return resolved

    if booking.created_at:
        return booking.created_at.date()

    return _coerce_date_value(fallback_date) or datetime.utcnow().date()


def _default_repayment_type(payment_use_case: str) -> str:
    normalized = str(payment_use_case or "").strip().lower()
    if normalized in {"wallet", "hash_wallet", "wallet_credit", "monthly_credit", "pass", "cafe_pass", "global_pass"}:
        return "credit"
    if normalized in {"upi", "card", "credit_card", "debit_card", "gateway", "online"}:
        return "refund"
    return "refund"


def _safe_float(value, default=0.0):
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return float(default or 0.0)


def _booking_slot_start_datetime_ist(booking, booked_date):
    booked_on = _coerce_date_value(booked_date) or datetime.utcnow().date()
    slot_obj = getattr(booking, "slot", None)
    start_time = None
    if slot_obj and getattr(slot_obj, "start_time", None):
        start_time = slot_obj.start_time
    elif getattr(booking, "custom_start_time", None):
        start_time = booking.custom_start_time
    if not start_time:
        return None
    local_dt = datetime.combine(booked_on, start_time)
    return IST.localize(local_dt)


def _is_no_show_eligible(booking, booked_date):
    slot_start = _booking_slot_start_datetime_ist(booking, booked_date)
    if not slot_start:
        return False, "Slot start time is unavailable."
    now_ist = datetime.now(IST)
    if now_ist < slot_start:
        return False, "No-show can be marked only after slot start time."
    return True, ""


def _resolve_cancellation_fee(booking, paid_amount: float, is_pay_at_cafe: bool, is_pass_payment: bool):
    if paid_amount <= 0:
        return 0.0

    enabled = bool(current_app.config.get("CANCELLATION_FEE_ENABLED", True))
    if not enabled:
        return 0.0

    if is_pay_at_cafe:
        apply_pay_at_cafe = bool(current_app.config.get("CANCELLATION_FEE_APPLY_ON_PAY_AT_CAFE", False))
        if not apply_pay_at_cafe:
            return 0.0

    if is_pass_payment:
        apply_pass = bool(current_app.config.get("CANCELLATION_FEE_APPLY_ON_PASS", False))
        if not apply_pass:
            return 0.0

    free_before_minutes = max(int(_safe_float(current_app.config.get("CANCELLATION_FREE_BEFORE_MINUTES", 180), 180)), 0)
    now_ist = datetime.now(IST)
    slot_start = _booking_slot_start_datetime_ist(booking, resolve_booking_booked_date(booking))
    if slot_start:
        minutes_until_start = (slot_start - now_ist).total_seconds() / 60.0
        if minutes_until_start >= free_before_minutes:
            return 0.0

    percent = max(_safe_float(current_app.config.get("CANCELLATION_FEE_PERCENT", 5), 5), 0.0)
    flat = max(_safe_float(current_app.config.get("CANCELLATION_FEE_FLAT", 0), 0), 0.0)
    minimum = max(_safe_float(current_app.config.get("CANCELLATION_FEE_MIN", 0), 0), 0.0)
    maximum = max(_safe_float(current_app.config.get("CANCELLATION_FEE_MAX", 50), 50), 0.0)

    fee = 0.0
    if flat > 0:
        fee = flat
    elif percent > 0:
        fee = (paid_amount * percent) / 100.0

    if minimum > 0:
        fee = max(fee, minimum)
    if maximum > 0:
        fee = min(fee, maximum)

    fee = min(max(fee, 0.0), paid_amount)
    return round(fee, 2)


def _resolve_no_show_fee(paid_amount: float, is_pay_at_cafe: bool, is_pass_payment: bool):
    if paid_amount <= 0:
        return 0.0

    enabled = bool(current_app.config.get("NO_SHOW_FEE_ENABLED", True))
    if not enabled:
        return 0.0

    if is_pay_at_cafe:
        apply_pay_at_cafe = bool(current_app.config.get("NO_SHOW_FEE_APPLY_ON_PAY_AT_CAFE", False))
        if not apply_pay_at_cafe:
            return 0.0

    if is_pass_payment:
        apply_pass = bool(current_app.config.get("NO_SHOW_FEE_APPLY_ON_PASS", True))
        if not apply_pass:
            return 0.0

    percent = max(_safe_float(current_app.config.get("NO_SHOW_FEE_PERCENT", 100), 100), 0.0)
    flat = max(_safe_float(current_app.config.get("NO_SHOW_FEE_FLAT", 0), 0), 0.0)
    minimum = max(_safe_float(current_app.config.get("NO_SHOW_FEE_MIN", 0), 0), 0.0)
    maximum = max(_safe_float(current_app.config.get("NO_SHOW_FEE_MAX", paid_amount), paid_amount), 0.0)

    fee = 0.0
    if flat > 0:
        fee = flat
    elif percent > 0:
        fee = (paid_amount * percent) / 100.0

    if minimum > 0:
        fee = max(fee, minimum)
    if maximum > 0:
        fee = min(fee, maximum)

    fee = min(max(fee, 0.0), paid_amount)
    return round(fee, 2)


def _append_cancellation_note(existing_note: str, reason: str):
    existing = (existing_note or "").strip()
    suffix = f"Cancelled: {reason.strip()}" if str(reason or "").strip() else "Cancelled"
    return f"{existing}\n{suffix}".strip() if existing else suffix


def _credit_wallet_for_cancellation(user_id: int, booking_id: int, amount: float):
    credit_units = int(round(max(_safe_float(amount, 0.0), 0.0)))
    if credit_units <= 0:
        return 0

    User.query.filter_by(id=int(user_id)).with_for_update().first()
    wallet = (
        db.session.query(HashWallet)
        .filter(HashWallet.user_id == int(user_id))
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not wallet:
        wallet = HashWallet(user_id=int(user_id), balance=0)
        db.session.add(wallet)
        db.session.flush()

    wallet.balance = int(wallet.balance or 0) + credit_units
    wallet_txn = HashWalletTransaction(
        user_id=int(user_id),
        amount=credit_units,
        type='booking_cancel_credit',
        reference_id=str(booking_id),
    )
    db.session.add(wallet_txn)
    return credit_units


def _release_slot_for_booking(booking, vendor_id: int, booked_date):
    try:
        if not booking or not booking.slot_id or not vendor_id or not booked_date:
            raise ValueError("Booking slot or reserved date is missing; capacity was not released")
        squad_details = booking.squad_details if isinstance(booking.squad_details, dict) else {}
        console_name = ""
        if getattr(booking, "game", None):
            console_name = str(getattr(booking.game, "game_name", "") or "")
        elif getattr(booking, "game_id", None):
            game = AvailableGame.query.filter_by(id=int(booking.game_id)).first()
            console_name = str(getattr(game, "game_name", "") or "") if game else ""
        use_multi_units = (
            str(squad_details.get("console_group", "")).lower() == "pc"
            or _requires_multi_console_units(console_name, vendor_id=vendor_id)
        )
        slot_units = (
            int(squad_details.get("player_count", 1))
            if bool(squad_details.get("enabled")) and use_multi_units
            else 1
        )
        slot_units = max(slot_units, 1)
        from services.slot_capacity import release_slot, booking_units
        if 'slot_units' in squad_details or 'remaining_slot_units' in squad_details:
            slot_units = booking_units(squad_details)
        release_slot(db.session,vendor_id,booking.slot_id,booked_date,slot_units)
        if 'remaining_slot_units' in squad_details:
            updated=dict(squad_details);updated['remaining_slot_units']=0;booking.squad_details=updated
        # Flex windows also hold their other overlapped slots (no rows for slot bookings).
        from services.flex_booking import release_holds
        release_holds(vendor_id, booking.id)
        return True
    except Exception as e:
        current_app.logger.warning("Slot release failed booking_id=%s vendor=%s error=%s", booking.id if booking else None, vendor_id, e)
        raise

def normalize_payment_use_case(payment_type: str, source_channel: str) -> str:
    pt = str(payment_type or "").strip().lower()
    if pt in {"monthly_credit", "credit", "month_end"}:
        return "monthly_credit"
    if pt == "cash":
        return "pay_at_cafe" if source_channel == "app" else "cash"
    if pt == "upi":
        return "upi"
    if pt in {"card", "cards", "credit_card", "debit", "debit_card"}:
        return "card"
    if pt in {"pass", "date_pass", "hour_pass"}:
        return "pass"
    if pt in {"free", "zero", "no_charge"}:
        return "free"
    if pt in {"wallet", "hash_wallet"}:
        return "hash_wallet"
    if pt in {"gateway", "payment_gateway", "paid", "online"}:
        return "payment_gateway"
    return pt or "unknown"


def validate_monthly_credit_capacity(credit_account, requested_charge: float):
    requested_charge = max(float(requested_charge or 0.0), 0.0)
    outstanding_amount = float(getattr(credit_account, "outstanding_amount", 0.0) or 0.0)
    credit_limit = float(getattr(credit_account, "credit_limit", 0.0) or 0.0)
    available_credit = max(credit_limit - outstanding_amount, 0.0)

    if requested_charge > available_credit:
        return {
            "success": False,
            "message": "Monthly credit limit exceeded for this customer.",
            "credit_limit": round(credit_limit, 2),
            "current_outstanding": round(outstanding_amount, 2),
            "requested_charge": round(requested_charge, 2),
            "available_credit": round(available_credit, 2),
        }
    return None


def resolve_settlement_status(payment_use_case: str) -> str:
    if payment_use_case == "pay_at_cafe":
        return "pending"
    if payment_use_case == "monthly_credit":
        return "pending"
    if payment_use_case in {"cash", "upi", "card", "payment_gateway", "hash_wallet", "pass", "hash_global_pass", "cafe_specific_pass", "free"}:
        return "completed"
    return "pending"


def _resolve_or_create_squad_member_user(member_name: str, member_phone: str):
    phone = str(member_phone or "").strip()
    name = str(member_name or "").strip()
    if not phone:
        return None

    contact_match = ContactInfo.query.filter(
        and_(
            ContactInfo.parent_type == "user",
            ContactInfo.phone == phone,
        )
    ).first()
    if contact_match and contact_match.parent_id:
        return int(contact_match.parent_id)

    safe_phone = "".join(ch for ch in phone if ch.isdigit())[-10:] or "0000"
    stored_phone, stored_email = storable_contact(phone, None)

    username_base = "".join(ch for ch in (name.lower() or "player") if ch.isalnum())[:16] or "player"
    game_username = f"{username_base}_{random.randint(1000, 9999)}"
    while User.query.filter(User.game_username == game_username).first():
        game_username = f"{username_base}_{random.randint(1000, 9999)}"

    new_user = User(
        fid=generate_fid(),
        avatar_path="Not defined",
        name=name or f"Player {safe_phone[-4:]}",
        game_username=game_username,
        parent_type="user",
    )
    new_contact = ContactInfo(
        phone=stored_phone,
        email=stored_email,
        parent_type="user",
    )
    new_user.contact_info = new_contact
    db.session.add(new_user)
    db.session.flush()
    return int(new_user.id)


def _normalize_squad_booking_payload(
    squad_payload,
    console_name: str,
    vendor_id: int = None,
    vendor_policy: dict = None,
):
    if not isinstance(squad_payload, dict):
        raise ValueError("squad_details must be an object")

    squad_enabled = bool(squad_payload.get("enabled", False))
    try:
        squad_player_count = int(
            squad_payload.get("player_count")
            or squad_payload.get("playerCount")
            or 1
        )
    except (TypeError, ValueError):
        raise ValueError("squad_details.player_count must be a valid integer")

    try:
        suggested_extra_controller_qty = int(
            squad_payload.get("suggested_extra_controller_qty")
            or squad_payload.get("suggestedExtraControllerQty")
            or 0
        )
    except (TypeError, ValueError):
        raise ValueError("squad_details.suggested_extra_controller_qty must be a valid integer")

    raw_members = squad_payload.get("members", [])
    if raw_members is None:
        raw_members = []
    if not isinstance(raw_members, list):
        raise ValueError("squad_details.members must be an array")

    normalized_members = []
    for member in raw_members[:20]:
        if not isinstance(member, dict):
            continue
        member_name = str(member.get("name", "")).strip()
        member_phone = str(member.get("phone", "")).strip()
        if not member_name and not member_phone:
            continue
        if not member_name:
            raise ValueError("Each squad member must include a name")
        normalized_members.append({
            "name": member_name[:120],
            "phone": member_phone[:32],
        })

    normalized_details = {
        "enabled": squad_enabled,
        "player_count": max(squad_player_count, 1),
        "suggested_extra_controller_qty": max(suggested_extra_controller_qty, 0),
        "members": normalized_members,
    }

    if not squad_enabled:
        return normalized_details

    console_group = _resolve_console_group(console_name or "", vendor_id=vendor_id)
    max_players = _max_players_for_console(console_name or "", policy=vendor_policy, vendor_id=vendor_id)
    pricing_mode = _resolve_squad_pricing_mode(console_name or "", vendor_id=vendor_id)
    capabilities = _resolve_console_capabilities(console_name or "", vendor_id=vendor_id)

    if not bool(capabilities.get("supports_multiplayer")):
        raise ValueError(f"Squad booking is not supported for {console_name}")
    if normalized_details["player_count"] < 2:
        raise ValueError("Squad booking requires at least 2 players")
    if normalized_details["player_count"] > max_players:
        raise ValueError(f"Squad player count cannot exceed {max_players} for this console type")

    discount_pct = _resolve_squad_discount_percent(
        console_name or "",
        normalized_details["player_count"],
        policy=vendor_policy,
        vendor_id=vendor_id,
    )
    normalized_details["console_group"] = console_group
    normalized_details["max_players_for_console"] = max_players
    normalized_details["pricing_mode"] = pricing_mode
    normalized_details["discount_percent"] = discount_pct

    if pricing_mode == "controller_pricing":
        normalized_details["suggested_extra_controller_qty"] = max(
            normalized_details["suggested_extra_controller_qty"],
            normalized_details["player_count"] - 1,
        )

    return normalized_details


def _build_squad_member_bindings(captain_user, captain_name: str, captain_phone: str, normalized_squad_details: dict):
    if not normalized_squad_details or not bool(normalized_squad_details.get("enabled")):
        return []

    bindings = [{
        "member_user_id": int(captain_user.id),
        "member_position": 1,
        "is_captain": True,
        "name_snapshot": str(captain_name or getattr(captain_user, "name", "") or "Captain").strip()[:255] or "Captain",
        "phone_snapshot": str(captain_phone or "").strip()[:50],
    }]

    phone_binding_cache = {}
    for idx, member in enumerate(normalized_squad_details.get("members", []), start=2):
        member_phone = str(member.get("phone", "")).strip()[:50]
        member_name = str(member.get("name", "")).strip()[:255]
        resolved_user_id = None
        if member_phone:
            if member_phone in phone_binding_cache:
                resolved_user_id = phone_binding_cache[member_phone]
            else:
                resolved_user_id = _resolve_or_create_squad_member_user(member_name, member_phone)
                phone_binding_cache[member_phone] = resolved_user_id
        bindings.append({
            "member_user_id": resolved_user_id,
            "member_position": idx,
            "is_captain": False,
            "name_snapshot": member_name,
            "phone_snapshot": member_phone,
        })

    normalized_squad_details["member_user_ids"] = [
        int(binding["member_user_id"])
        for binding in bindings
        if binding.get("member_user_id")
    ]
    return bindings


def _reserve_specific_console(vendor_id: int, game_id: int, console_id: int):
    table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
    row = db.session.execute(
        text(f"""
            WITH candidate AS (
                SELECT console_id
                FROM {table_name}
                WHERE vendor_id = :vendor_id
                  AND game_id = :game_id
                  AND console_id = :console_id
                  AND is_available = TRUE
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            )
            UPDATE {table_name} c
            SET is_available = FALSE
            FROM candidate
            WHERE c.vendor_id = :vendor_id
              AND c.console_id = candidate.console_id
            RETURNING c.console_id
        """),
        {"vendor_id": vendor_id, "game_id": game_id, "console_id": console_id},
    ).fetchone()
    return int(row[0]) if row else None


def _reserve_any_console(vendor_id: int, game_id: int):
    table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
    row = db.session.execute(
        text(f"""
            WITH candidate AS (
                SELECT console_id
                FROM {table_name}
                WHERE vendor_id = :vendor_id
                  AND game_id = :game_id
                  AND is_available = TRUE
                ORDER BY console_id
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            )
            UPDATE {table_name} c
            SET is_available = FALSE
            FROM candidate
            WHERE c.vendor_id = :vendor_id
              AND c.console_id = candidate.console_id
            RETURNING c.console_id
        """),
        {"vendor_id": vendor_id, "game_id": game_id},
    ).fetchone()
    return int(row[0]) if row else None


def _reserve_multiple_consoles(vendor_id: int, game_id: int, quantity: int):
    if int(quantity or 0) <= 0:
        return []
    table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
    rows = db.session.execute(
        text(f"""
            WITH candidate AS (
                SELECT console_id
                FROM {table_name}
                WHERE vendor_id = :vendor_id
                  AND game_id = :game_id
                  AND is_available = TRUE
                ORDER BY console_id
                LIMIT :quantity
                FOR UPDATE SKIP LOCKED
            )
            UPDATE {table_name} c
            SET is_available = FALSE
            FROM candidate
            WHERE c.vendor_id = :vendor_id
              AND c.console_id = candidate.console_id
            RETURNING c.console_id
        """),
        {"vendor_id": vendor_id, "game_id": game_id, "quantity": int(quantity)},
    ).fetchall()

    reserved_ids = []
    seen = set()
    for row in rows or []:
        cid = int(row[0])
        if cid in seen:
            continue
        seen.add(cid)
        reserved_ids.append(cid)
    return reserved_ids


def _release_reserved_consoles(vendor_id: int, console_ids):
    cleaned_ids = [int(cid) for cid in (console_ids or []) if cid is not None]
    if not cleaned_ids:
        return
    table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
    db.session.execute(
        text(f"""
            UPDATE {table_name}
            SET is_available = TRUE
            WHERE vendor_id = :vendor_id
              AND console_id = ANY(:console_ids)
        """),
        {"vendor_id": vendor_id, "console_ids": cleaned_ids},
    )


@booking_blueprint.route('/vendor/<int:vendor_id>/squad-pricing-policy', methods=['GET'])
def get_squad_pricing_policy(vendor_id):
    """
    Return current squad pricing matrix.
    This is a backend source-of-truth policy for frontend previews.
    """
    try:
        supported_groups = _get_vendor_supported_squad_groups(vendor_id)
        console_groups = sorted(supported_groups.keys())
        policy = _load_squad_pricing_policy(vendor_id, supported_groups=supported_groups)
        platform_rules = _build_vendor_platform_rules(vendor_id, supported_groups=supported_groups)

        return jsonify({
            "success": True,
            "policy": {
                group: {str(k): float(v) for k, v in values.items()}
                for group, values in policy.items()
            },
            "available_console_groups": console_groups,
            "platform_rules": platform_rules,
            "rule_engine_scope": sorted(console_groups),
            "discount_basis": "slot_base_only",
            "note": "Capability-driven squad policy. Discount applies on console base amount only; meals/controllers are excluded."
        }), 200
    except Exception as e:
        current_app.logger.error(f"Failed to fetch squad pricing policy: {str(e)}")
        return jsonify({"success": False, "message": "Failed to fetch squad pricing policy"}), 500


@booking_blueprint.route('/bookings/pricing-preview', methods=['POST'])
def booking_pricing_preview():
    try:
        data = request.get_json(force=True) or {}

        vendor_id = data.get("vendor_id")
        game_id = data.get("game_id")
        console_id = data.get("console_id") or data.get("consoleId")
        console_type = data.get("console_type") or data.get("consoleType")
        book_date_str = data.get("book_date")
        raw_slot_ids = data.get("slot_id") or data.get("slot_ids") or []
        raw_selected_slots = data.get("selected_slots") or data.get("selectedSlots") or []
        slot_count = data.get("slot_count") or data.get("slotCount")
        squad_payload = data.get("squad_details") or data.get("squadDetails") or {}
        selected_meals = data.get("selected_meals") or data.get("selectedMeals") or []
        waive_off_total = float(data.get("waive_off_amount") or data.get("waiveOffAmount") or 0.0)

        if not vendor_id or not book_date_str or (not raw_slot_ids and not raw_selected_slots and not slot_count):
            return jsonify({
                "success": False,
                "message": "vendor_id, book_date and one of slot_id, selected_slots or slot_count are required"
            }), 400

        try:
            vendor_id = int(vendor_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "vendor_id must be a valid integer"}), 400

        slot_ids = []
        if raw_slot_ids:
            if isinstance(raw_slot_ids, int):
                slot_ids = [raw_slot_ids]
            elif isinstance(raw_slot_ids, list):
                slot_ids = raw_slot_ids
            else:
                return jsonify({"success": False, "message": "slot_id must be a list or integer"}), 400

            try:
                slot_ids = [int(slot_id) for slot_id in slot_ids]
            except (TypeError, ValueError):
                return jsonify({"success": False, "message": "slot_id contains invalid values"}), 400

        book_date = _coerce_date_value(book_date_str)
        if not book_date:
            return jsonify({"success": False, "message": "Invalid book_date format. Use YYYY-MM-DD or YYYYMMDD."}), 400

        available_game = _resolve_available_game_for_vendor(
            vendor_id=vendor_id,
            console_type=console_type,
            console_id=console_id,
            game_id=game_id,
        )
        if not available_game:
            return jsonify({"success": False, "message": "Game not found for this vendor"}), 404

        vendor_squad_policy = _load_squad_pricing_policy(vendor_id)
        try:
            normalized_squad_details = _normalize_squad_booking_payload(
                squad_payload,
                available_game.game_name or "",
                vendor_id=vendor_id,
                vendor_policy=vendor_squad_policy,
            )
        except ValueError as squad_error:
            return jsonify({"success": False, "message": str(squad_error)}), 400

        squad_enabled = bool(normalized_squad_details.get("enabled"))
        console_group = str(
            normalized_squad_details.get("console_group") or _resolve_console_group(available_game.game_name or "", vendor_id=vendor_id)
        ).strip().lower()
        uses_multi_slot_units = bool(
            squad_enabled and _requires_multi_console_units(available_game.game_name or "", vendor_id=vendor_id)
        )
        squad_player_count = int(normalized_squad_details.get("player_count") or normalized_squad_details.get("playerCount") or 1)
        slot_units_required = squad_player_count if uses_multi_slot_units else 1
        squad_discount_percent = float(normalized_squad_details.get("discount_percent") or 0.0)
        squad_pricing_mode = str(normalized_squad_details.get("pricing_mode") or "").strip().lower()

        def _parse_preview_time(value):
            if value is None:
                return None
            value = str(value).strip()
            for fmt in ("%H:%M:%S", "%H:%M"):
                try:
                    return datetime.strptime(value, fmt).time()
                except ValueError:
                    continue
            return None

        slot_entries = []
        if slot_ids:
            slot_rows = Slot.query.filter(Slot.id.in_(slot_ids)).all()
            slot_map = {int(slot.id): slot for slot in slot_rows}
            missing_slots = [slot_id for slot_id in slot_ids if slot_id not in slot_map]
            if missing_slots:
                return jsonify({
                    "success": False,
                    "message": "One or more slots were not found",
                    "missing_slot_ids": missing_slots,
                }), 404
            for slot_id in slot_ids:
                slot_entries.append({
                    "slot_id": int(slot_id),
                    "slot_obj": slot_map[slot_id],
                    "availability_check": True,
                })
        elif raw_selected_slots:
            if not isinstance(raw_selected_slots, list):
                return jsonify({"success": False, "message": "selected_slots must be an array"}), 400

            fallback_slots = Slot.query.filter(Slot.gaming_type_id == available_game.id).all()
            for idx, raw_slot in enumerate(raw_selected_slots, start=1):
                start_time = None
                end_time = None
                slot_id = None
                matched_slot = None

                if isinstance(raw_slot, dict):
                    slot_id = raw_slot.get("slot_id") or raw_slot.get("slotId")
                    start_time = _parse_preview_time(raw_slot.get("start_time") or raw_slot.get("startTime"))
                    end_time = _parse_preview_time(raw_slot.get("end_time") or raw_slot.get("endTime"))
                elif isinstance(raw_slot, str):
                    normalized = raw_slot.strip()
                    if "-" in normalized:
                        parts = [part.strip() for part in normalized.split("-", 1)]
                        start_time = _parse_preview_time(parts[0])
                        end_time = _parse_preview_time(parts[1])
                    else:
                        start_time = _parse_preview_time(normalized)
                else:
                    return jsonify({"success": False, "message": "selected_slots contains invalid entries"}), 400

                if slot_id is not None:
                    try:
                        slot_id = int(slot_id)
                    except (TypeError, ValueError):
                        return jsonify({"success": False, "message": "selected_slots.slot_id must be a valid integer"}), 400
                    matched_slot = Slot.query.filter_by(id=slot_id, gaming_type_id=available_game.id).first()
                    if not matched_slot:
                        return jsonify({"success": False, "message": f"Slot {slot_id} not found for selected console"}), 404
                    if start_time is None:
                        start_time = matched_slot.start_time
                    if end_time is None:
                        end_time = matched_slot.end_time
                else:
                    for candidate in fallback_slots:
                        if start_time is not None and candidate.start_time != start_time:
                            continue
                        if end_time is not None and candidate.end_time != end_time:
                            continue
                        matched_slot = candidate
                        break

                if start_time is None and matched_slot is not None:
                    start_time = matched_slot.start_time
                if end_time is None and matched_slot is not None:
                    end_time = matched_slot.end_time
                if start_time is None or end_time is None:
                    return jsonify({
                        "success": False,
                        "message": "Each selected slot must include start_time and end_time when slot_id is not provided"
                    }), 400

                slot_entries.append({
                    "slot_id": int(matched_slot.id) if matched_slot else None,
                    "slot_obj": matched_slot or type("PreviewSlot", (), {
                        "id": None,
                        "start_time": start_time,
                        "end_time": end_time
                    })(),
                    "availability_check": bool(matched_slot),
                })
        else:
            try:
                slot_count = int(slot_count or 0)
            except (TypeError, ValueError):
                return jsonify({"success": False, "message": "slot_count must be a valid integer"}), 400
            if slot_count <= 0:
                return jsonify({"success": False, "message": "slot_count must be greater than 0"}), 400

            first_slot = (
                Slot.query
                .filter(Slot.gaming_type_id == available_game.id)
                .order_by(Slot.start_time.asc())
                .first()
            )
            if not first_slot:
                return jsonify({"success": False, "message": "No slots configured for this console"}), 404

            for index in range(slot_count):
                slot_entries.append({
                    "slot_id": None,
                    "slot_obj": first_slot,
                    "availability_check": False,
                    "sequence": index + 1,
                })

        total_meals_cost = 0.0
        meal_breakdown = []
        for meal in selected_meals:
            menu_item_id = meal.get("menu_item_id") or meal.get("item_id")
            quantity = meal.get("quantity", 1)
            try:
                quantity = int(quantity or 1)
            except (TypeError, ValueError):
                return jsonify({"success": False, "message": "Meal quantity must be a valid integer"}), 400
            if not menu_item_id or quantity <= 0:
                return jsonify({"success": False, "message": "Invalid meal data provided"}), 400

            menu_item = db.session.query(ExtraServiceMenu).join(
                ExtraServiceCategory
            ).filter(
                ExtraServiceMenu.id == int(menu_item_id),
                ExtraServiceCategory.vendor_id == vendor_id,
                ExtraServiceMenu.is_active == True,
                ExtraServiceCategory.is_active == True
            ).first()

            if not menu_item:
                return jsonify({
                    "success": False,
                    "message": f"Invalid or inactive menu item {menu_item_id} for this vendor"
                }), 400

            stock_ok, stock_error = _ensure_menu_stock_available(menu_item, quantity)
            if not stock_ok:
                return jsonify({
                    "success": False,
                    "message": stock_error
                }), 400

            item_total = float(menu_item.price or 0.0) * quantity
            total_meals_cost += item_total
            meal_breakdown.append({
                "menu_item_id": int(menu_item.id),
                "name": menu_item.name,
                "quantity": quantity,
                "unit_price": float(menu_item.price or 0.0),
                "total_price": round(item_total, 2),
            })

        try:
            requested_extra_controller_qty = int(
                data.get("extra_controller_qty")
                or data.get("extraControllerQty")
                or 0
            )
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "extra_controller_qty must be a valid integer"}), 400
        if requested_extra_controller_qty < 0:
            return jsonify({"success": False, "message": "extra_controller_qty cannot be negative"}), 400

        if squad_enabled and str(normalized_squad_details.get("pricing_mode") or "").lower() == "controller_pricing":
            requested_extra_controller_qty = max(requested_extra_controller_qty, squad_player_count - 1)
        elif not is_controller_pricing_supported(available_game.game_name, vendor_id=vendor_id):
            requested_extra_controller_qty = 0

        extra_controller_fare = 0.0
        if requested_extra_controller_qty > 0:
            computed_controller_fare = calculate_extra_controller_fare(
                vendor_id=vendor_id,
                available_game_id=available_game.id,
                quantity=requested_extra_controller_qty,
            )
            if computed_controller_fare is None:
                return jsonify({
                    "success": False,
                    "message": "Controller pricing is not configured for this console type."
                }), 400
            extra_controller_fare = float(computed_controller_fare or 0.0)

        slot_breakdown = []
        offers_in_app = app_offers.request_offers(vendor_id)
        total_base_before_discount = 0.0
        total_discount = 0.0

        for entry in slot_entries:
            slot_obj = entry["slot_obj"]
            slot_id = entry.get("slot_id")
            effective_price = get_effective_price_for_schedule(vendor_id, available_game, book_date, slot_obj, offers_in_app)
            slot_base_price = float(effective_price or 0.0) * (squad_player_count if uses_multi_slot_units else 1)
            slot_discount = (
                (slot_base_price * squad_discount_percent / 100.0)
                if squad_pricing_mode == "squad_discount"
                else 0.0
            )

            available_slot = None
            slot_is_available = None
            if entry.get("availability_check") and slot_id is not None:
                availability_row = db.session.execute(
                    text(f"""
                        SELECT available_slot, is_available
                        FROM VENDOR_{vendor_id}_SLOT
                        WHERE slot_id = :slot_id AND date = :book_date
                    """),
                    {"slot_id": slot_id, "book_date": book_date}
                ).fetchone()

                available_slot = int(availability_row[0]) if availability_row and availability_row[0] is not None else None
                slot_is_available = bool(availability_row[1]) if availability_row and availability_row[1] is not None else False

            total_base_before_discount += slot_base_price
            total_discount += slot_discount
            slot_breakdown.append({
                "slot_id": int(slot_id) if slot_id is not None else None,
                "start_time": str(slot_obj.start_time),
                "end_time": str(slot_obj.end_time),
                "slot_unit_price": round(float(effective_price or 0.0), 2),
                "slot_base_price": round(float(slot_base_price or 0.0), 2),
                "slot_discount_amount": round(float(slot_discount or 0.0), 2),
                "slot_final_amount": round(max(float(slot_base_price or 0.0) - float(slot_discount or 0.0), 0.0), 2),
                "available_slot": available_slot,
                "slot_units_required": int(slot_units_required),
                "can_book": (
                    bool(available_slot is not None and available_slot >= slot_units_required and slot_is_available)
                    if entry.get("availability_check")
                    else None
                ),
            })

        final_amount = max(
            float(total_base_before_discount)
            - float(total_discount)
            - float(waive_off_total or 0.0)
            + float(total_meals_cost or 0.0)
            + float(extra_controller_fare or 0.0),
            0.0
        )
        app_fee_amount = resolve_app_fee_amount(
            final_amount,
            data,
            source_channel=(request.headers.get("X-Client-Source") or data.get("source_channel") or "dashboard"),
        )

        if squad_enabled:
            normalized_squad_details["discount_per_slot"] = round(
                (slot_breakdown[0]["slot_discount_amount"] if slot_breakdown else 0.0), 2
            )
            normalized_squad_details["total_discount"] = round(float(total_discount or 0.0), 2)
            normalized_squad_details["slot_base_multiplier"] = int(squad_player_count if uses_multi_slot_units else 1)
            normalized_squad_details["applied_extra_controller_qty"] = int(requested_extra_controller_qty)

        return jsonify({
            "success": True,
            "vendor_id": vendor_id,
            "matched_game_id": int(available_game.id),
            "matched_game_name": available_game.game_name,
            "book_date": str(book_date),
            "slot_breakdown": slot_breakdown,
            "squad_details": normalized_squad_details if squad_enabled else {
                "enabled": False,
                "player_count": 1,
                "suggested_extra_controller_qty": 0,
                "members": [],
            },
            "pricing_engine": {
                "slot_base_total": round(float(total_base_before_discount or 0.0), 2),
                "squad_discount_percent": round(float(squad_discount_percent or 0.0), 2),
                "squad_discount_amount": round(float(total_discount or 0.0), 2),
                "manual_waive_off_amount": round(float(waive_off_total or 0.0), 2),
                "meals_total": round(float(total_meals_cost or 0.0), 2),
                "extra_controller_qty": int(requested_extra_controller_qty),
                "extra_controller_total": round(float(extra_controller_fare or 0.0), 2),
                "app_fee_amount": round(float(app_fee_amount or 0.0), 2),
                "final_amount": round(float(final_amount or 0.0), 2),
            },
            "meal_breakdown": meal_breakdown,
        }), 200

    except Exception as e:
        current_app.logger.exception("Failed to build booking pricing preview")
        return jsonify({
            "success": False,
            "message": "Failed to build booking pricing preview",
            "error": str(e),
        }), 500


@booking_blueprint.route('/bookings/pricing-estimate', methods=['GET'])
def booking_pricing_estimate():
    try:
        payload = request.get_json(silent=True) or {}
        query = request.args

        vendor_id = query.get("vendor_id", payload.get("vendor_id"))
        game_id = query.get("game_id", payload.get("game_id"))
        console_type = query.get("consoleType") or query.get("console_type") or payload.get("consoleType") or payload.get("console_type")
        book_date_param = (
            query.get("book_date")
            or query.get("booking_date")
            or payload.get("book_date")
            or payload.get("booking_date")
        )
        book_date = _coerce_date_value(book_date_param) if book_date_param else None
        squad_payload = payload.get("squadDetails") or payload.get("squad_details") or {}
        if not squad_payload:
            squad_enabled_raw = query.get("squadEnabled", query.get("enabled", payload.get("squadEnabled", payload.get("enabled"))))
            player_count_raw = query.get("playerCount", query.get("player_count", payload.get("playerCount", payload.get("player_count"))))
            squad_payload = {
                "enabled": str(squad_enabled_raw).lower() == "true" if squad_enabled_raw is not None else False,
                "player_count": player_count_raw or 1,
            }

        if not vendor_id:
            return jsonify({"success": False, "message": "vendor_id is required"}), 400

        try:
            vendor_id = int(vendor_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "vendor_id must be a valid integer"}), 400

        if game_id is not None:
            try:
                game_id = int(game_id)
            except (TypeError, ValueError):
                return jsonify({"success": False, "message": "game_id must be a valid integer"}), 400

        cache_key = (
            "booking-pricing-estimate"
            f"|vendor:{vendor_id}"
            f"|game:{game_id or 0}"
            f"|app:{app_offers.booked_with_hash()}"
            f"|qs:{request.query_string.decode('utf-8')}"
            f"|body:{json.dumps(payload, sort_keys=True, separators=(',', ':'))}"
        )
        cached = _read_cache_get(cache_key)
        if cached is not None:
            return jsonify(cached), 200

        available_game = _resolve_available_game_for_vendor(
            vendor_id=vendor_id,
            console_type=console_type,
            game_id=game_id,
        )
        if not available_game:
            return jsonify({"success": False, "message": "Game not found for this vendor"}), 404

        vendor_squad_policy = _load_squad_pricing_policy(vendor_id)
        try:
            normalized_squad_details = _normalize_squad_booking_payload(
                squad_payload,
                available_game.game_name or "",
                vendor_id=vendor_id,
                vendor_policy=vendor_squad_policy,
            )
        except ValueError as squad_error:
            return jsonify({"success": False, "message": str(squad_error)}), 400

        squad_enabled = bool(normalized_squad_details.get("enabled"))
        console_group = str(
            normalized_squad_details.get("console_group") or _resolve_console_group(available_game.game_name or "", vendor_id=vendor_id)
        ).strip().lower()
        uses_multi_slot_units = bool(
            squad_enabled and _requires_multi_console_units(available_game.game_name or "", vendor_id=vendor_id)
        )
        squad_player_count = int(normalized_squad_details.get("player_count") or normalized_squad_details.get("playerCount") or 1)
        effective_price = (
            get_effective_price_for_schedule(vendor_id, available_game, book_date)
            if book_date else get_effective_price(vendor_id, available_game)
        )
        offers_in_app = app_offers.request_offers(vendor_id)
        if offers_in_app and not book_date:
            effective_price = app_offers.app_price(
                effective_price, available_game.single_slot_price, app_offers.running(offers_in_app))

        slot_unit_price = float(effective_price or 0.0)
        slot_base_price = slot_unit_price * (squad_player_count if uses_multi_slot_units else 1)
        squad_discount_percent = float(normalized_squad_details.get("discount_percent") or 0.0)
        squad_pricing_mode = str(normalized_squad_details.get("pricing_mode") or "").strip().lower()
        squad_discount_amount = (
            (slot_base_price * squad_discount_percent / 100.0)
            if squad_pricing_mode == "squad_discount"
            else 0.0
        )
        # Without a date nobody knows which slots are being bought. If their prices
        # differ (offers, rate cards), a per-slot figure times the number of slots is
        # wrong, and 0 makes the app add up the slot prices it already listed.
        price_depends_on_slot = (
            book_date is None and not squad_enabled
            and (bool(offers_in_app) or app_checkout.price_depends_on_slot(vendor_id, available_game.id))
        )

        extra_controller_qty = 0
        extra_controller_fare = 0.0
        if squad_enabled and str(normalized_squad_details.get("pricing_mode") or "").lower() == "controller_pricing":
            extra_controller_qty = max(0, squad_player_count - 1)
            if extra_controller_qty > 0:
                computed_controller_fare = calculate_extra_controller_fare(
                    vendor_id=vendor_id,
                    available_game_id=available_game.id,
                    quantity=extra_controller_qty,
                )
                if computed_controller_fare is None:
                    return jsonify({
                        "success": False,
                        "message": "Controller pricing is not configured for this console type."
                    }), 400
                extra_controller_fare = float(computed_controller_fare or 0.0)

        estimated_final_amount = max((slot_base_price - squad_discount_amount) + extra_controller_fare, 0.0)
        app_fee_amount = resolve_app_fee_amount(
            estimated_final_amount,
            payload,
            source_channel=(request.headers.get("X-Client-Source") or payload.get("source_channel") or "dashboard"),
        )

        if squad_enabled:
            normalized_squad_details["discount_per_slot"] = round(float(squad_discount_amount or 0.0), 2)
            normalized_squad_details["slot_base_multiplier"] = int(squad_player_count if uses_multi_slot_units else 1)
            normalized_squad_details["applied_extra_controller_qty"] = int(extra_controller_qty)

        response_payload = {
            "success": True,
            "vendor_id": vendor_id,
            "matched_game_id": int(available_game.id),
            "matched_game_name": available_game.game_name,
            "estimate_scope": "per_slot",
            "price_basis": (
                "listed_slot_prices" if price_depends_on_slot
                else "scheduled_effective_price" if book_date else "current_effective_price"
            ),
            "squad_details": normalized_squad_details if squad_enabled else {
                "enabled": False,
                "player_count": 1,
                "suggested_extra_controller_qty": 0,
                "members": [],
            },
            "pricing_engine": {
                "slot_unit_price": round(slot_unit_price, 2),
                "slot_base_total": 0.0 if price_depends_on_slot else round(slot_base_price, 2),
                "squad_discount_percent": round(squad_discount_percent, 2),
                "squad_discount_amount": round(squad_discount_amount, 2),
                "extra_controller_qty": int(extra_controller_qty),
                "extra_controller_total": round(extra_controller_fare, 2),
                "app_fee_amount": round(float(app_fee_amount or 0.0), 2),
                "estimated_final_amount": round(estimated_final_amount, 2),
            },
        }
        if book_date and query.get("slot_ids"):
            # Exact bill for these slots, the same arithmetic as /bookings/confirm.
            try:
                slot_ids = list(dict.fromkeys(int(v) for v in query["slot_ids"].split(",")))
            except ValueError:
                return jsonify({"success": False, "message": "slot_ids must be comma separated numbers"}), 400
            slots = {s.id: s for s in Slot.query.filter(Slot.id.in_(slot_ids), Slot.gaming_type_id == available_game.id)}
            if len(slots) != len(slot_ids) or len(slot_ids) > 20:
                return jsonify({"success": False, "message": "slot_ids must be slots of this console"}), 400
            unit_prices = [float(get_effective_price_for_schedule(
                vendor_id, available_game, book_date, slots[i], offers_in_app) or 0.0)
                           for i in slot_ids]
            players = squad_player_count if uses_multi_slot_units else 1
            slots_total = sum(unit_prices) * players
            discount = slots_total * squad_discount_percent / 100.0 if squad_pricing_mode == "squad_discount" else 0.0
            response_payload["checkout"] = {
                "book_date": book_date.isoformat(),
                "slot_prices": [{"slot_id": i, "price": round(p, 2)} for i, p in zip(slot_ids, unit_prices)],
                "slots_total": round(slots_total, 2),
                "squad_discount_total": round(discount, 2),
                "extra_controller_total": round(extra_controller_fare, 2),
                "total": round(slots_total - discount + extra_controller_fare, 2),
            }
        _read_cache_set(
            cache_key,
            response_payload,
            int(current_app.config.get("BOOKING_PRICING_ESTIMATE_CACHE_TTL_SEC", 10)),
        )
        return jsonify(response_payload), 200

    except Exception as e:
        current_app.logger.exception("Failed to build booking pricing estimate")
        return jsonify({
            "success": False,
            "message": "Failed to build booking pricing estimate",
            "error": str(e),
        }), 500


def calculate_slot_minutes(slot_obj: Slot) -> int:
    if not slot_obj or not slot_obj.start_time or not slot_obj.end_time:
        return 0
    start_dt = datetime.combine(datetime.utcnow().date(), slot_obj.start_time)
    end_dt = datetime.combine(datetime.utcnow().date(), slot_obj.end_time)
    if end_dt <= start_dt:
        # A slot such as 23:30-00:30 ends the next day. It used to count as
        # 0 minutes, so crediting it to the time wallet silently skipped it.
        end_dt += timedelta(days=1)
    mins = int((end_dt - start_dt).total_seconds() / 60)
    return max(mins, 0)


def calculate_gst_breakdown(vendor_id: int, amount: float):
    amount = float(amount or 0)
    zero = {
        "taxable_amount": amount,
        "gst_rate": 0.0,
        "cgst_amount": 0.0,
        "sgst_amount": 0.0,
        "igst_amount": 0.0,
        "total_with_tax": amount,
    }
    if amount <= 0:
        zero["taxable_amount"] = 0.0
        zero["total_with_tax"] = 0.0
        return zero

    profile = VendorTaxProfile.query.filter_by(vendor_id=vendor_id).first()
    if not profile or not profile.gst_registered or not profile.gst_enabled:
        return zero

    rate = float(profile.gst_rate or 0)
    if rate <= 0:
        return zero

    # Cafe prices already include GST (decided 2026-11-27): the gamer pays the
    # price as set on every channel and GST is only shown inside it, worked
    # back from the inclusive amount. profile.tax_inclusive is kept for
    # compatibility but no longer adds GST on top when it is off.
    paid = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    taxable_dec = (paid * Decimal(100) / (Decimal(100) + Decimal(str(rate)))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)
    taxable = float(taxable_dec)
    gst_total = float(paid - taxable_dec)
    total = float(paid)

    is_intrastate = bool(
        profile.state_code
        and profile.place_of_supply_state_code
        and str(profile.state_code) == str(profile.place_of_supply_state_code)
    )
    if is_intrastate:
        cgst = round(gst_total / 2.0, 2)
        sgst = round(gst_total - cgst, 2)
        igst = 0.0
    else:
        cgst = 0.0
        sgst = 0.0
        igst = gst_total

    return {
        "taxable_amount": taxable,
        "gst_rate": rate,
        "cgst_amount": cgst,
        "sgst_amount": sgst,
        "igst_amount": igst,
        "total_with_tax": total,
    }


def compute_booking_financial_summary(booking_id: int):
    txns = (
        Transaction.query
        .filter(Transaction.booking_id == booking_id)
        .order_by(Transaction.id.asc())
        .all()
    )
    if not txns:
        return {
            "booking_id": booking_id,
            "total_charged": 0.0,
            "amount_paid": 0.0,
            "amount_due": 0.0,
            "line_items": [],
        }

    def _line_total(tx):
        twt = float(tx.total_with_tax or 0)
        return twt if twt > 0 else float(tx.amount or 0)

    total_charged = sum(_line_total(tx) for tx in txns)
    amount_paid = sum(
        _line_total(tx)
        for tx in txns
        if str(tx.settlement_status or "").lower() in {"completed", "done", "settled", "paid"}
    )

    return {
        "booking_id": booking_id,
        "total_charged": round(total_charged, 2),
        "amount_paid": round(amount_paid, 2),
        "amount_due": round(max(total_charged - amount_paid, 0.0), 2),
        "line_items": [
            {
                "transaction_id": tx.id,
                "booking_type": tx.booking_type,
                "payment_use_case": tx.payment_use_case,
                "mode_of_payment": tx.mode_of_payment,
                "settlement_status": tx.settlement_status,
                "line_total": round(_line_total(tx), 2),
                "components": {
                    "base_amount": float(tx.base_amount or 0),
                    "meals_amount": float(tx.meals_amount or 0),
                    "controller_amount": float(tx.controller_amount or 0),
                    "waive_off_amount": float(tx.waive_off_amount or 0),
                    "app_fee_amount": float(getattr(tx, "app_fee_amount", 0) or 0),
                    "taxable_amount": float(tx.taxable_amount or 0),
                    "gst_rate": float(tx.gst_rate or 0),
                    "cgst_amount": float(tx.cgst_amount or 0),
                    "sgst_amount": float(tx.sgst_amount or 0),
                    "igst_amount": float(tx.igst_amount or 0),
                    "total_with_tax": float(tx.total_with_tax or 0),
                },
                "created_at": tx.created_at.isoformat() if tx.created_at else None,
            } for tx in txns
        ],
        "total_app_fee": round(sum(float(getattr(tx, "app_fee_amount", 0) or 0) for tx in txns), 2),
        "net_total": round(
            max(
                sum(_line_total(tx) for tx in txns)
                - sum(float(getattr(tx, "app_fee_amount", 0) or 0) for tx in txns),
                0.0,
            ),
            2,
        ),
    }


def compute_credit_due_date(booked_date, billing_cycle_day: int):
    if not booked_date:
        return None
    day = max(1, min(int(billing_cycle_day or 1), 28))
    year = booked_date.year
    month = booked_date.month
    due_month = month + 1 if booked_date.day > day else month
    due_year = year + (1 if due_month > 12 else 0)
    due_month = 1 if due_month > 12 else due_month
    return datetime(due_year, due_month, day).date()


def _send_booking_mail_async(app, mail_jobs):
    def _runner():
        with app.app_context():
            for kwargs in mail_jobs:
                try:
                    booking_mail(**kwargs)
                except Exception as exc:
                    current_app.logger.exception("booking_mail failed: %s", exc)

    if mail_jobs:
        _ASYNC_EXECUTOR.submit(_runner)


def _send_vendor_booking_mail_async(app, mail_jobs):
    def _runner():
        with app.app_context():
            for kwargs in mail_jobs:
                try:
                    vendor_booking_notification_mail(**kwargs)
                except Exception as exc:
                    current_app.logger.exception("vendor_booking_notification_mail failed: %s", exc)

    if mail_jobs:
        _ASYNC_EXECUTOR.submit(_runner)


def _resolve_booking_public_base_url() -> str:
    configured = str(current_app.config.get("BOOKING_PUBLIC_BASE_URL") or "").strip()
    base = configured
    if not base:
        try:
            base = str(request.url_root or "").strip()
        except RuntimeError:
            base = "https://hfg-booking.onrender.com"
    base = base.rstrip("/")
    if base.endswith("/api"):
        base = base[:-4]
    return base or "https://hfg-booking.onrender.com"


def _resolve_dashboard_public_url() -> str:
    return str(
        current_app.config.get("DASHBOARD_PUBLIC_URL") or "https://dashboard.hashforgamers.com"
    ).strip()


def _pay_at_cafe_action_serializer() -> URLSafeTimedSerializer:
    secret = str(
        current_app.config.get("PAY_AT_CAFE_EMAIL_ACTION_SECRET")
        or current_app.config.get("SECRET_KEY")
        or "dev-secret-change-me"
    )
    return URLSafeTimedSerializer(secret_key=secret, salt="pay-at-cafe-email-action-v1")


def _build_pay_at_cafe_email_action_url(booking_id: int, vendor_id: int, action: str) -> str:
    serializer = _pay_at_cafe_action_serializer()
    token = serializer.dumps({
        "booking_id": int(booking_id),
        "vendor_id": int(vendor_id),
        "action": str(action or "").strip().lower(),
    })
    return f"{_resolve_booking_public_base_url()}/api/pay-at-cafe/email-action?token={token}"


def _decode_pay_at_cafe_email_action_token(token: str):
    token_value = str(token or "").strip()
    if not token_value:
        return None, "Missing action token"
    try:
        ttl_minutes = int(current_app.config.get("PAY_AT_CAFE_EMAIL_ACTION_TTL_MINUTES", 720) or 720)
    except Exception:
        ttl_minutes = 720
    serializer = _pay_at_cafe_action_serializer()
    try:
        payload = serializer.loads(token_value, max_age=max(ttl_minutes, 1) * 60)
    except SignatureExpired:
        return None, "This action link has expired. Please open dashboard and review pending requests."
    except BadSignature:
        return None, "Invalid action token."

    try:
        booking_id = int(payload.get("booking_id"))
        vendor_id = int(payload.get("vendor_id"))
    except Exception:
        return None, "Invalid action token payload."
    action = str(payload.get("action") or "").strip().lower()
    if action not in {"accept", "reject"}:
        return None, "Unsupported action in token."
    return {"booking_id": booking_id, "vendor_id": vendor_id, "action": action}, None


def _render_pay_at_cafe_email_action_page(success: bool, title: str, message: str, dashboard_url: str = ""):
    safe_title = html.escape(str(title or "Hash For Gamers"))
    safe_message = html.escape(str(message or ""))
    safe_dash = html.escape(str(dashboard_url or _resolve_dashboard_public_url()))
    badge_bg = "#16a34a" if success else "#dc2626"
    badge_text = "Success" if success else "Action Required"
    return f"""<!doctype html>
<html>
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{safe_title}</title>
  </head>
  <body style="margin:0;padding:24px;background:#050912;font-family:Arial,Helvetica,sans-serif;color:#e5e7eb;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
      <tr>
        <td align="center">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:620px;background:#0b1220;border:1px solid #1e2a44;border-radius:14px;overflow:hidden;">
            <tr>
              <td style="padding:20px 24px;background:linear-gradient(180deg,#040915,#0b1220);">
                <img src="https://res.cloudinary.com/dxjjigepf/image/upload/v1774472024/hash_for_gamer_logo_d1v4wc.png" alt="Hash For Gamers" style="display:block;height:52px;width:auto;margin:0 0 8px 0;border-radius:10px;" />
                <span style="display:inline-block;background:{badge_bg};color:#fff;padding:6px 10px;border-radius:999px;font-size:12px;font-weight:700;">{badge_text}</span>
                <h1 style="margin:12px 0 0 0;font-size:24px;line-height:1.3;color:#fff;">{safe_title}</h1>
              </td>
            </tr>
            <tr>
              <td style="padding:24px;">
                <p style="margin:0;color:#cbd5e1;font-size:15px;line-height:1.6;">{safe_message}</p>
                <div style="margin-top:20px;">
                  <a href="{safe_dash}" style="display:inline-block;padding:11px 18px;border-radius:8px;background:#2563eb;color:#fff;text-decoration:none;font-weight:700;">
                    Open Dashboard
                  </a>
                </div>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </body>
</html>"""


def _ensure_vendor_pay_at_cafe_settings_table():
    global _VENDOR_PAY_AT_CAFE_SETTINGS_READY
    if _VENDOR_PAY_AT_CAFE_SETTINGS_READY:
        return
    with _SCHEMA_INIT_LOCK:
        if _VENDOR_PAY_AT_CAFE_SETTINGS_READY:
            return
    db.session.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS vendor_pay_at_cafe_settings (
                vendor_id INTEGER PRIMARY KEY,
                auto_accept_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                auto_reject_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                auto_reject_after_minutes INTEGER NOT NULL DEFAULT 15,
                updated_at TIMESTAMP NOT NULL DEFAULT now()
            )
            """
        )
    )
    db.session.commit()
    _VENDOR_PAY_AT_CAFE_SETTINGS_READY = True


def _get_vendor_pay_at_cafe_settings(vendor_id: int) -> dict:
    _ensure_vendor_pay_at_cafe_settings_table()
    row = db.session.execute(
        text(
            """
            SELECT vendor_id,
                   auto_accept_enabled,
                   auto_reject_enabled,
                   auto_reject_after_minutes
            FROM vendor_pay_at_cafe_settings
            WHERE vendor_id = :vendor_id
            """
        ),
        {"vendor_id": int(vendor_id)},
    ).mappings().first()
    if row:
        return dict(row)

    defaults = {
        "vendor_id": int(vendor_id),
        "auto_accept_enabled": False,
        "auto_reject_enabled": False,
        "auto_reject_after_minutes": 15,
    }
    db.session.execute(
        text(
            """
            INSERT INTO vendor_pay_at_cafe_settings (
                vendor_id,
                auto_accept_enabled,
                auto_reject_enabled,
                auto_reject_after_minutes,
                updated_at
            ) VALUES (
                :vendor_id,
                :auto_accept_enabled,
                :auto_reject_enabled,
                :auto_reject_after_minutes,
                now()
            )
            ON CONFLICT (vendor_id) DO NOTHING
            """
        ),
        defaults,
    )
    db.session.commit()
    return defaults


def _save_vendor_pay_at_cafe_settings(vendor_id: int, payload: dict) -> dict:
    auto_accept = bool(payload.get("auto_accept_enabled", False))
    auto_reject = bool(payload.get("auto_reject_enabled", False))
    if auto_accept and auto_reject:
        # Keep behavior deterministic and low-noise.
        auto_reject = False
    try:
        auto_reject_after = int(payload.get("auto_reject_after_minutes", 15) or 15)
    except Exception:
        auto_reject_after = 15
    auto_reject_after = max(1, min(auto_reject_after, 240))

    _ensure_vendor_pay_at_cafe_settings_table()
    db.session.execute(
        text(
            """
            INSERT INTO vendor_pay_at_cafe_settings (
                vendor_id,
                auto_accept_enabled,
                auto_reject_enabled,
                auto_reject_after_minutes,
                updated_at
            ) VALUES (
                :vendor_id,
                :auto_accept_enabled,
                :auto_reject_enabled,
                :auto_reject_after_minutes,
                now()
            )
            ON CONFLICT (vendor_id) DO UPDATE SET
                auto_accept_enabled = EXCLUDED.auto_accept_enabled,
                auto_reject_enabled = EXCLUDED.auto_reject_enabled,
                auto_reject_after_minutes = EXCLUDED.auto_reject_after_minutes,
                updated_at = now()
            """
        ),
        {
            "vendor_id": int(vendor_id),
            "auto_accept_enabled": auto_accept,
            "auto_reject_enabled": auto_reject,
            "auto_reject_after_minutes": auto_reject_after,
        },
    )
    db.session.commit()
    _invalidate_pay_at_cafe_vendor_cache(int(vendor_id))
    return {
        "vendor_id": int(vendor_id),
        "auto_accept_enabled": auto_accept,
        "auto_reject_enabled": auto_reject,
        "auto_reject_after_minutes": auto_reject_after,
    }


def _ensure_pay_at_cafe_action_logs_table():
    global _PAY_AT_CAFE_ACTION_LOGS_READY
    if _PAY_AT_CAFE_ACTION_LOGS_READY:
        return
    with _SCHEMA_INIT_LOCK:
        if _PAY_AT_CAFE_ACTION_LOGS_READY:
            return
    db.session.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pay_at_cafe_action_logs (
                id SERIAL PRIMARY KEY,
                vendor_id INTEGER NOT NULL,
                booking_id INTEGER NOT NULL,
                action VARCHAR(16) NOT NULL,
                action_source VARCHAR(32) NOT NULL DEFAULT 'manual_dashboard',
                reason TEXT,
                created_at TIMESTAMP NOT NULL DEFAULT now()
            )
            """
        )
    )
    db.session.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS idx_pay_at_cafe_action_logs_vendor_created
            ON pay_at_cafe_action_logs (vendor_id, created_at DESC)
            """
        )
    )
    db.session.commit()
    _PAY_AT_CAFE_ACTION_LOGS_READY = True


def _log_pay_at_cafe_action(vendor_id: int, booking_ids, action: str, action_source: str, reason: str = ""):
    _ensure_pay_at_cafe_action_logs_table()
    ids = []
    for item in booking_ids or []:
        try:
            ids.append(int(item))
        except Exception:
            continue
    if not ids:
        return
    rows = [
        {
            "vendor_id": int(vendor_id),
            "booking_id": bid,
            "action": str(action or "").strip().lower(),
            "action_source": str(action_source or "manual_dashboard").strip().lower(),
            "reason": str(reason or "").strip()[:500],
        }
        for bid in ids
    ]
    db.session.execute(
        text(
            """
            INSERT INTO pay_at_cafe_action_logs (
                vendor_id,
                booking_id,
                action,
                action_source,
                reason,
                created_at
            ) VALUES (
                :vendor_id,
                :booking_id,
                :action,
                :action_source,
                :reason,
                now()
            )
            """
        ),
        rows,
    )
    db.session.commit()


def _trigger_pay_at_cafe_action_async(booking_id: int, vendor_id: int, action: str, action_source: str, reason: str = ""):
    action_norm = str(action or "").strip().lower()
    if action_norm not in {"accept", "reject"}:
        return
    target_url = (
        f"{_resolve_booking_public_base_url()}/api/pay-at-cafe/accept"
        if action_norm == "accept"
        else f"{_resolve_booking_public_base_url()}/api/pay-at-cafe/reject"
    )
    payload = {
        "booking_id": int(booking_id),
        "vendor_id": int(vendor_id),
        "action_source": str(action_source or "").strip().lower() or f"auto_{action_norm}",
    }
    if action_norm == "reject":
        payload["rejection_reason"] = reason or "Auto rejected by vendor settings"

    app = current_app._get_current_object()

    def _runner():
        with app.app_context():
            try:
                requests.post(target_url, json=payload, headers=internal_booking_headers(vendor_id, booking_id, action_norm), timeout=10)
            except Exception as exc:
                current_app.logger.warning(
                    "pay_at_cafe auto action trigger failed booking_id=%s vendor_id=%s action=%s err=%s",
                    booking_id,
                    vendor_id,
                    action_norm,
                    exc,
                )

    _ASYNC_EXECUTOR.submit(_runner)


@booking_blueprint.route('/create_order', methods=['POST'])
@pass_order_auth
def create_order():
    if getattr(g, 'token_expired', False):
        return jsonify(message='Token expired'), 401
    data = request.get_json(silent=True) or {}

    if not isinstance(data, dict):
        return jsonify(error='A JSON object is required'), 400
    pass_id = data.get('cafe_pass_id')
    if pass_id is not None:
        from models.passModels import CafePass
        catalog = db.session.get(CafePass, pass_id)
        if not catalog or not catalog.is_active:
            return jsonify(error='Pass not available'), 404
        if catalog.vendor_id is not None:
            from services.payment_methods import require_method
            try:
                require_method(catalog.vendor_id, 'cafe_specific_pass')
                require_method(catalog.vendor_id, 'payment_gateway')
            except ValueError as error:
                return jsonify(error=str(error)), 403
        price = Decimal(str(catalog.price))
        if not price.is_finite() or price <= 0 or price * 100 != (price * 100).to_integral_value():
            return jsonify(error='Invalid pass price'), 400
        amount = int(price * 100)
    else:
        amount = data.get('amount')  # in paise
    currency = data.get('currency', 'INR')
    try:
        if isinstance(amount, bool) or Decimal(str(amount)) != Decimal(str(amount)).to_integral_value():
            raise ValueError('Invalid amount')
        amount = int(amount)
    except (TypeError, ValueError, InvalidOperation, OverflowError):
        return jsonify({"error": "amount must be a positive integer in paise"}), 400
    if amount <= 0 or str(currency).upper() != "INR":
        return jsonify({"error": "only positive INR orders are supported"}), 400
    meal_booking_id = getattr(g, 'meal_booking_id', None)
    if meal_booking_id:
        refused = gamer_food_orders.refusal(g.auth_user_id, meal_booking_id)
        if refused:
            return jsonify(message=refused[0], code=refused[1]), refused[2]
    # Do not let client-controlled receipts/notes be used as booking evidence.
    legacy_pass = is_legacy_pass_request(data)
    receipt = f"pass_{uuid.uuid4().hex}" if legacy_pass else f"bk_{int(g.auth_user_id)}_{uuid.uuid4().hex[:24]}"

    RAZORPAY_KEY_ID = current_app.config.get("RAZORPAY_KEY_ID")
    RAZORPAY_KEY_SECRET = current_app.config.get("RAZORPAY_KEY_SECRET")

    headers = {
        "Content-Type": "application/json",
        "Authorization": "Basic " + base64.b64encode(f"{RAZORPAY_KEY_ID}:{RAZORPAY_KEY_SECRET}".encode()).decode()
    }

    payload = {
        "amount": amount,
        "currency": "INR",
        "receipt": receipt,
        "payment_capture": 1,
        "notes": {
            "source": "hfg_booking",
            "user_id": str(int(g.auth_user_id)) if getattr(g, "auth_user_id", None) is not None else "",
        },
    }

    if legacy_pass:
        payload['notes']['purpose'] = 'game_pass'
        payload['notes']['checkout_version'] = LEGACY_PASS_VERSION
    elif pass_id is not None:
        payload['notes']['cafe_pass_id'] = str(pass_id)
        payload['notes']['purpose'] = 'pass_purchase'
    elif getattr(g, 'platform_order_purpose', None):
        payload['notes']['purpose'] = g.platform_order_purpose
    elif meal_booking_id:
        payload['notes']['purpose'] = gamer_food_orders.MEAL_PURPOSE
        payload['notes']['booking_id'] = str(meal_booking_id)

    response = requests.post("https://api.razorpay.com/v1/orders", headers=headers, json=payload, timeout=10)

    if response.ok:
        if meal_booking_id:
            gamer_food_orders.remember_order(response.json()['id'], g.auth_user_id, meal_booking_id, amount)
            payment_alerts.watch_food_order(response.json()['id'])
        return jsonify(response.json()), 200

    # For production, just forward the error status and message from Razorpay without exposing internal details
    return jsonify({"error": "Order creation failed"}), response.status_code

@booking_blueprint.route('/capture_payment', methods=['POST'])
@auth_required_self(decrypt_user=True)
def capture_payment():
    data = request.get_json(silent=True) or {}
    payment_id = data.get('razorpay_payment_id')
    order_id = data.get('razorpay_order_id')
    signature = data.get('razorpay_signature')

    if not payment_id or not order_id or not signature:
        return jsonify({"message": "Missing payment details"}), 400

    RAZORPAY_KEY_ID = current_app.config.get("RAZORPAY_KEY_ID")
    RAZORPAY_KEY_SECRET = current_app.config.get("RAZORPAY_KEY_SECRET")

    # Validate signature
    msg = f"{order_id}|{payment_id}"
    generated_signature = hmac.new(
        RAZORPAY_KEY_SECRET.encode(),
        msg.encode(),
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(generated_signature, signature):
        return jsonify({"message": "Invalid payment signature"}), 400

    # Initialize Razorpay client
    razorpay_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))

    try:
        # Fetch payment to check status
        payment = razorpay_client.payment.fetch(payment_id)
        if str(payment.get("order_id") or "") != str(order_id):
            return jsonify({"message": "Payment does not belong to the supplied order"}), 400
        order = razorpay_client.order.fetch(order_id)
        if is_legacy_pass_order(order):
            owner = (order.get('notes') or {}).get('user_id')
            if owner and str(owner) != str(int(g.auth_user_id)):
                return jsonify(message='Payment order does not belong to this user'), 403
            if payment.get('status') == 'authorized':
                payment = razorpay_client.payment.capture(payment_id, payment['amount'])
            try:
                if payment.get('id') != payment_id or payment.get('order_id') != order_id:
                    raise ValueError('Gateway payment identifiers do not match checkout')
                claim_legacy_payment(int(g.auth_user_id), payment, order_id)
            except ValueError as error:
                db.session.rollback()
                return jsonify(message=str(error)), 409
            return jsonify(message='Pass payment verified successfully'), 200

        owner_note = (order.get("notes") or {}).get("user_id") or (payment.get("notes") or {}).get("user_id")
        if str(owner_note or "") != str(int(g.auth_user_id)):
            return jsonify({"message": "Payment order does not belong to this user"}), 403

        if (getattr(g, 'require_platform_order', False)
                and (order.get('notes') or {}).get('purpose') not in (*PLATFORM_PURPOSES, gamer_food_orders.MEAL_PURPOSE)
                and not ((order.get('notes') or {}).get('purpose') == 'pass_purchase'
                         and (order.get('notes') or {}).get('cafe_pass_id'))):
            return cafe_context_required()

        if not (order.get('notes') or {}).get('purpose'):
            payment_alerts.watch(payment_id, g.auth_user_id, data.get('booking_id'))

        if payment['status'] == 'authorized':
            # Capture payment manually if not auto-captured during order creation
            amount = payment['amount']  # amount in paisa
            razorpay_client.payment.capture(payment_id, amount)
            return jsonify({"message": "Payment captured successfully"}), 200

        elif payment["status"] == "captured":
            return jsonify({"message": "Payment already captured"}), 200

        else:
            return jsonify({"message": f"Payment status {payment['status']} - cannot capture."}), 400
    except razorpay.errors.RazorpayError as e:
        current_app.logger.error(f"Razorpay error during capture: {str(e)}")
        return jsonify({"message": "Error capturing payment", "error": str(e)}), 500

def _user_already_holds_slot(user_id, game_id, slot_id, book_date):
    """True when this gamer already has a live booking for this game, slot and day."""
    if not user_id:
        return False
    day = book_date.isoformat() if hasattr(book_date, "isoformat") else str(book_date)
    return db.session.execute(text("""
        SELECT 1 FROM bookings b
        WHERE b.user_id = :uid AND b.game_id = :gid AND b.slot_id = :sid
          AND lower(COALESCE(b.status, '')) IN ('pending_acceptance', 'confirmed', 'checked_in')
          AND (CAST(b.squad_details AS jsonb)->>'booked_date') = :day
        LIMIT 1
    """), {"uid": int(user_id), "gid": int(game_id), "sid": int(slot_id), "day": day[:10]}).first() is not None


@booking_blueprint.route('/bookings', methods=['POST'])
@auth_required_self(decrypt_user=True) 
def create_booking():
    # Correlation id for this request
    g.cid = getattr(g, "cid", None) or str(uuid.uuid4())
    cid = g.cid
    log = current_app.logger

    try:
        user_id = g.auth_user_id
    except Exception:
        user_id = None

    log.info("bookings.post.start cid=%s user_id=%s", cid, user_id)

    data = request.json or {}
    if not isinstance(data, dict) or type(data.get('is_pay_at_cafe', False)) is not bool:
        return jsonify(message='is_pay_at_cafe must be boolean in a JSON object'), 400

    slot_ids = data.get("slot_id")  # list expected
    game_id = data.get("game_id")
    book_date = data.get("book_date")
    is_pay_at_cafe = data.get("is_pay_at_cafe", False)
    squad_payload = data.get("squad_details") or data.get("squadDetails") or {}

    log.info("bookings.post.payload cid=%s slot_ids_len=%s game_id=%s book_date=%s",
             cid, (len(slot_ids) if isinstance(slot_ids, list) else None), game_id, book_date)

    if not slot_ids or not user_id or not game_id or not book_date:
        log.warning("bookings.post.validation_failed cid=%s", cid)
        return jsonify({"message": "slot_id, game_id, user_id, and book_date are required"}), 400

    book_date_obj = _coerce_date_value(book_date)
    if not book_date_obj:
        return jsonify({"message": "Invalid book_date format. Use YYYY-MM-DD or YYYYMMDD."}), 400

    try:
        socketio = current_app.extensions.get('socketio')
        scheduler = current_app.extensions.get('scheduler')
        log.info("bookings.post.extensions cid=%s has_socketio=%s has_scheduler=%s",
                 cid, bool(socketio), bool(scheduler))

        available_game = db.session.query(AvailableGame).filter(AvailableGame.id == game_id).first()
        if not available_game:
            log.warning("bookings.post.available_game_missing cid=%s game_id=%s", cid, game_id)
            return jsonify({"message": "Game not found"}), 404

        vendor_id = available_game.vendor_id
        vendor_squad_policy = _load_squad_pricing_policy(vendor_id)
        try:
            normalized_squad_details = _normalize_squad_booking_payload(
                squad_payload,
                available_game.game_name or "",
                vendor_id=vendor_id,
                vendor_policy=vendor_squad_policy,
            )
        except ValueError as squad_error:
            return jsonify({"message": str(squad_error)}), 400
        squad_enabled = bool(normalized_squad_details.get("enabled"))
        if is_pay_at_cafe and squad_enabled and not normalized_squad_details.get("batch_id"):
            normalized_squad_details["batch_id"] = str(uuid.uuid4())
        slot_units = (
            int(normalized_squad_details.get("player_count", 1))
            if squad_enabled and _requires_multi_console_units(available_game.game_name or "", vendor_id=vendor_id)
            else 1
        )
        log.info("bookings.post.vendor_resolved cid=%s vendor_id=%s", cid, vendor_id)

        if squad_enabled and isinstance(slot_ids, list):
            # The app repeats a slot once per PC. slot_units already books every PC
            # of the squad, so a repeat would hold and charge all of them again.
            slot_ids = list(dict.fromkeys(slot_ids))
        # Trying again (a lost reply, or back and pay once more) replaces this
        # gamer's own unpaid hold instead of taking a second console.
        app_checkout.release_replaced_holds(user_id, vendor_id, game_id, slot_ids, book_date_obj)
        # The price the gamer was shown is kept until the booking is paid or accepted.
        held_in_app = {app_offers.HELD_AT: app_offers.hold_stamp()} if app_offers.booked_with_hash() else {}
        offers_in_app = app_offers.booking_offers(vendor_id, held_in_app)

        booking_mappings = []
        repeated_requests = []
        duplicate_slots = []
        processed = 0
        skipped = 0

        for slot_id in slot_ids:
            processed += 1
            try:
                log.info("bookings.post.slot_check.start cid=%s slot_id=%s", cid, slot_id)

                slot_entry = db.session.execute(text(f"""
                    SELECT available_slot, is_available
                    FROM VENDOR_{vendor_id}_SLOT
                    WHERE slot_id = :slot_id AND date = :book_date
                """), {"slot_id": slot_id, "book_date": book_date_obj}).fetchone()

                log.info("bookings.post.slot_check.result cid=%s slot_id=%s has_entry=%s entry=%s",
                         cid, slot_id, bool(slot_entry), (tuple(slot_entry) if slot_entry else None))

                if slot_entry is None or int(slot_entry[0] or 0) < slot_units or not slot_entry:
                    skipped += 1
                    log.info("bookings.post.slot_skipped cid=%s slot_id=%s reason=%s",
                             cid, slot_id,
                             ("no_entry" if slot_entry is None else ("no_slots" if int(slot_entry[0] or 0) < slot_units else "not_available")))
                    continue

                # The same pay-at-cafe request sent again: answer with the one the cafe has.
                repeat = is_pay_at_cafe and app_checkout.recent_cafe_request(
                    user_id, game_id, slot_id, book_date_obj, slot_units)
                if repeat and repeat["booking_id"] not in {b["booking_id"] for b in booking_mappings + repeated_requests}:
                    repeated_requests.append(repeat)
                    continue
                # One gamer holding the same time twice is a mistaken re-booking,
                # billed twice and taking a PC from others. Squads book PCs explicitly.
                if not squad_enabled and _user_already_holds_slot(user_id, game_id, slot_id, book_date_obj):
                    duplicate_slots.append(slot_id)
                    skipped += 1
                    log.info("bookings.post.slot_skipped cid=%s slot_id=%s reason=already_booked", cid, slot_id)
                    continue

                booking = BookingService.create_booking(
                    slot_id=slot_id,
                    game_id=game_id,
                    user_id=user_id,
                    socketio=socketio,
                    book_date=book_date_obj,
                    is_pay_at_cafe=is_pay_at_cafe,
                    squad_details={**(normalized_squad_details if squad_enabled else {}), **held_in_app} or None,
                    slot_units=slot_units,
                )
                db.session.flush()

                log.info("bookings.post.slot_booked cid=%s slot_id=%s booking_id=%s",
                         cid, slot_id, booking.id)

                booking_mappings.append({
                    "slot_id": slot_id,
                    "booking_id": booking.id,
                    "slot_units": slot_units,
                    "squad_details": normalized_squad_details if squad_enabled else {},
                })

                if scheduler:
                    scheduler.enqueue_in(
                        timedelta(seconds=app_checkout.HOLD_SECONDS),
                        BookingService.release_slot,
                        slot_id,
                        booking.id,
                        book_date_obj
                    )
                    log.info("bookings.post.release_scheduled cid=%s slot_id=%s booking_id=%s delay_sec=%s",
                             cid, slot_id, booking.id, app_checkout.HOLD_SECONDS)

            except Exception as loop_err:
                # Do not abort the entire batch; record and continue
                log.exception("bookings.post.slot_error cid=%s slot_id=%s error=%s", cid, slot_id, loop_err)
                continue

        try:
            db.session.commit()
            log.info("bookings.post.db_committed cid=%s bookings_count=%s skipped=%s processed=%s",
                     cid, len(booking_mappings), skipped, processed)
            _invalidate_user_bookings_cache(user_id)
            if is_pay_at_cafe:
                _invalidate_pay_at_cafe_vendor_cache(int(vendor_id))
        except Exception as commit_err:
            db.session.rollback()
            log.exception("bookings.post.db_commit_failed cid=%s error=%s", cid, commit_err)
            return jsonify({"message": "Failed to freeze slot(s)", "error": "commit_failed"}), 500

        if repeated_requests and not booking_mappings:
            # The cafe already has this request: same answer, no second alert.
            return jsonify({"message": "Slots frozen", "bookings": repeated_requests,
                            "squad_details": normalized_squad_details if squad_enabled else {}}), 200
        if not booking_mappings:
            log.info("bookings.post.none_booked cid=%s", cid)
            if duplicate_slots and len(duplicate_slots) == processed:
                return jsonify({"message": "You already have a booking for this time.",
                                "error": "already_booked", "slot_ids": duplicate_slots}), 409
            return jsonify({"message": "No slots available for booking"}), 400

        # Notify cafe for app-created pay-at-cafe requests immediately.
        # Confirmed app bookings continue to notify from /bookings/confirm flow.
        if is_pay_at_cafe:
            try:
                vendor_contact = (
                    ContactInfo.query
                    .filter(
                        ContactInfo.parent_type == "vendor",
                        ContactInfo.parent_id == int(vendor_id),
                        ContactInfo.email.isnot(None),
                    )
                    .first()
                )
                if vendor_contact and vendor_contact.email:
                    vendor_obj = Vendor.query.get(int(vendor_id))
                    user_obj = User.query.get(int(user_id)) if user_id else None
                    booked_slot_ids = [
                        int(item.get("slot_id"))
                        for item in booking_mappings
                        if item.get("slot_id") is not None
                    ]
                    slot_rows = (
                        Slot.query.filter(Slot.id.in_(booked_slot_ids)).all()
                        if booked_slot_ids else []
                    )
                    slot_map = {int(s.id): s for s in slot_rows}
                    booking_details = []
                    total_estimated = 0.0
                    email_desk_rates = {}
                    if not any((item.get("squad_details") or {}).get("enabled") for item in booking_mappings
                               if isinstance(item.get("squad_details"), dict)):
                        email_desk_rates = _desk_rate_line_prices(
                            int(vendor_id), available_game,
                            [(int(item.get("booking_id")), slot_map.get(int(item.get("slot_id")))) for item in booking_mappings],
                            book_date_obj, offers_in_app,
                        )
                    for line_index, item in enumerate(booking_mappings):
                        slot_id_val = int(item.get("slot_id"))
                        slot_obj = slot_map.get(slot_id_val)
                        squad_details_for_line = item.get("squad_details") if isinstance(item.get("squad_details"), dict) else {}
                        line_pricing = _compute_pay_at_cafe_pricing(
                            int(vendor_id),
                            available_game,
                            squad_details_for_line,
                            booking_date=book_date_obj,
                            slot_obj=slot_obj,
                            include_controller=line_index == 0,
                            offers_in_app=offers_in_app,
                        )
                        if int(item.get("booking_id")) in email_desk_rates and line_pricing.get("pricing_mode") == "solo_only":
                            line_pricing = dict(line_pricing, final_amount=email_desk_rates[int(item.get("booking_id"))])
                        line_amount = float(calculate_gst_breakdown(
                            int(vendor_id), float(line_pricing.get("final_amount") or 0.0))["total_with_tax"])
                        total_estimated += line_amount
                        slot_label = "N/A"
                        if slot_obj and slot_obj.start_time and slot_obj.end_time:
                            slot_label = f"{slot_obj.start_time} - {slot_obj.end_time}"
                        booking_details.append({
                            "booking_id": int(item.get("booking_id")),
                            "gamer_name": (user_obj.name if user_obj else username) or "Guest",
                            "slot_time": slot_label,
                            "amount_paid": round(line_amount, 2),
                        })

                    primary_booking_id = int(booking_details[0]["booking_id"]) if booking_details else None
                    accept_action_url = None
                    reject_action_url = None
                    if primary_booking_id:
                        accept_action_url = _build_pay_at_cafe_email_action_url(
                            booking_id=primary_booking_id,
                            vendor_id=int(vendor_id),
                            action="accept",
                        )
                        reject_action_url = _build_pay_at_cafe_email_action_url(
                            booking_id=primary_booking_id,
                            vendor_id=int(vendor_id),
                            action="reject",
                        )

                    _send_vendor_booking_mail_async(
                        current_app._get_current_object(),
                        [{
                            "vendor_email": vendor_contact.email,
                            "cafe_name": (vendor_obj.cafe_name if vendor_obj else available_game.game_name) or "Gaming Cafe",
                            "booking_date": datetime.utcnow().strftime("%Y-%m-%d"),
                            "booked_for_date": book_date_obj.strftime("%Y-%m-%d"),
                            "payment_type": "Pay At Cafe",
                            "booking_details": booking_details,
                            "total_amount_paid": round(total_estimated, 2),
                            "total_app_fee": 0.0,
                            "net_total_paid": round(total_estimated, 2),
                            "notification_type": "booking_requested",
                            "gamer_name": (user_obj.name if user_obj else username) or None,
                            "accept_action_url": accept_action_url,
                            "reject_action_url": reject_action_url,
                            "dashboard_url": _resolve_dashboard_public_url(),
                        }]
                    )
            except Exception as vendor_mail_err:
                log.warning("bookings.post.vendor_mail_failed cid=%s err=%s", cid, vendor_mail_err)

            # Auto-accept (vendor setting): move pending request(s) to confirmed in background.
            try:
                pay_settings = _get_vendor_pay_at_cafe_settings(int(vendor_id))
                if bool(pay_settings.get("auto_accept_enabled")):
                    for item in booking_mappings:
                        booking_id_val = item.get("booking_id")
                        if booking_id_val is None:
                            continue
                        _trigger_pay_at_cafe_action_async(
                            booking_id=int(booking_id_val),
                            vendor_id=int(vendor_id),
                            action="accept",
                            action_source="auto_accept",
                            reason="Auto accepted by vendor setting",
                        )
                    log.info(
                        "bookings.post.auto_accept_triggered cid=%s vendor_id=%s bookings=%s",
                        cid,
                        vendor_id,
                        len(booking_mappings),
                    )
            except Exception as auto_accept_err:
                log.warning(
                    "bookings.post.auto_accept_trigger_failed cid=%s vendor_id=%s err=%s",
                    cid,
                    vendor_id,
                    auto_accept_err,
                )

        log.info("bookings.post.success cid=%s bookings=%s", cid, booking_mappings)
        return jsonify({
            "message": "Slots frozen",
            "bookings": repeated_requests + booking_mappings,
            "squad_details": normalized_squad_details if squad_enabled else {},
        }), 200

    except Exception as e:
        db.session.rollback()
        log.exception("bookings.post.failed cid=%s error=%s", cid, e)
        return jsonify({"message": "Failed to freeze slot(s)", "error": str(e)}), 500

@booking_blueprint.route('/release_slot', methods=['POST'])
def release_slot():
    try:
        data = request.json
        bookings = data.get("bookings")  # Expect a list of {slot_id, booking_id, book_date}

        if not bookings or not isinstance(bookings, list):
            return jsonify({"message": "A list of bookings is required under the 'bookings' key."}), 400

        errors = []
        success_count = 0

        for index, booking in enumerate(bookings):
            slot_id = booking.get("slot_id")
            booking_id = booking.get("booking_id")
            book_date = booking.get("book_date")

            if not slot_id or not booking_id or not book_date:
                errors.append({"index": index, "error": "slot_id, booking_id, and book_date are required"})
                continue

            # Validate date format (accept YYYY-MM-DD or YYYYMMDD)
            book_date_obj = _coerce_date_value(book_date)
            if not book_date_obj:
                errors.append({"index": index, "error": "book_date must be in YYYY-MM-DD or YYYYMMDD format"})
                continue

            try:
                BookingService.release_slot(
                    app_checkout.held_slot_id(booking_id, slot_id), booking_id, book_date_obj.strftime("%Y-%m-%d"))
                success_count += 1
            except Exception as e:
                errors.append({"index": index, "error": f"Failed to release slot: {str(e)}"})

        # Keep booking + transaction writes in one DB transaction for consistency.
        db.session.flush()

        response = {"message": f"Processed {success_count} bookings."}
        if errors:
            response["errors"] = errors
            return jsonify(response), 207  # 207 Multi-Status for partial success
        else:
            return jsonify(response), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({"message": "Failed to release slot(s)", "error": str(e)}), 500

@booking_blueprint.route('/generate_payment_link', methods=['POST'])
@auth_required_self(decrypt_user=True)
def generate_payment_link():
    """
    Creates a Razorpay Payment Link and returns the URL.
    Expects JSON: { "amount": 500, "customer_email": "user@example.com", "customer_contact": "9876543210" }
    Amount is expected in rupees.
    """
    data = request.get_json()
    amount_rupees = data.get('amount')
    customer_email = data.get('customer_email')
    customer_contact = data.get('customer_contact')

    if not (amount_rupees and customer_email and customer_contact):
        return jsonify({"message": "Missing required fields!"}), 400

    try:
        amount_decimal = Decimal(str(amount_rupees))
        if not amount_decimal.is_finite() or amount_decimal <= 0 or amount_decimal * 100 != (amount_decimal * 100).to_integral_value():
            raise ValueError('Amount must be positive with at most two decimal places')
        amount_paise = int(amount_decimal * 100)
    except Exception:
        return jsonify({"message": "Invalid amount format."}), 400

    RAZORPAY_KEY_ID = current_app.config.get('RAZORPAY_KEY_ID')
    RAZORPAY_KEY_SECRET = current_app.config.get('RAZORPAY_KEY_SECRET')
    if not (RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET):
        return jsonify({'message': 'Server config error.'}), 500

    client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))

    payment_link_data = {
        "amount": amount_paise,
        "currency": "INR",
        "accept_partial": False,
        "description": "Payment for your order",
        "notes": {"source": "hfg_booking", "user_id": str(int(g.auth_user_id))},
        "customer": {
            "name": "Customer Name",  # Optional, add if you have it
            "contact": customer_contact,
            "email": customer_email
        },
        "notify": {
            "sms": True,
            "email": True
        },
        "reminder_enable": True,
        "callback_method": "get"  # Or "post" if you handle a callback
    }

    try:
        payment_link = client.payment_link.create(payment_link_data)
        return jsonify({
            'payment_link': payment_link['short_url'],
            'id': payment_link['id'],
            'status': payment_link['status']
        })
    except Exception as e:
        return jsonify({'message': 'Error creating payment link', 'error': str(e)}), 500

"""@booking_blueprint.route('/bookings/confirm', methods=['POST'])
def confirm_booking():
    try:
        data = request.get_json(force=True)

        booking_ids         = data.get('booking_id')  # list[int]
        payment_id          = data.get('payment_id')  # Razorpay payment id
        book_date_str       = data.get('book_date')
        voucher_code        = data.get('voucher_code')
        payment_mode        = data.get('payment_mode', "payment_gateway")
        use_pass            = bool(data.get('use_pass', False))
        user_pass_id        = data.get('user_pass_id')  # <-- New param
        extra_services_list = data.get('extra_services', [])  # [{category_id, item_id, quantity}]

        current_app.logger.info(f"Confirm payload: {data}")

        # Basic validation
        if not booking_ids or not book_date_str:
            return jsonify({'message': 'booking_id and book_date are required'}), 400
        if use_pass and not user_pass_id:
            return jsonify({'message': 'user_pass_id is required when use_pass=true'}), 400

        # Parse book_date (accept YYYY-MM-DD, YYYYMMDD, or ISO)
        book_date = _coerce_date_value(book_date_str)
        if not book_date:
            return jsonify({"message": "Invalid book_date format. Use YYYY-MM-DD or YYYYMMDD."}), 400

        # Setup Razorpay client
        RAZORPAY_KEY_ID = current_app.config.get("RAZORPAY_KEY_ID")
        RAZORPAY_KEY_SECRET = current_app.config.get("RAZORPAY_KEY_SECRET")
        razorpay_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
        razorpay_payment_verified = True

        # Verify Razorpay payment if using gateway
        if payment_mode == "payment_gateway":
            if not payment_id:
                return jsonify({"message": "payment_id required for payment_gateway mode"}), 400
            try:
                payment = razorpay_client.payment.fetch(payment_id)
                current_app.logger.info(f"Razorpay payment fetched: {payment}")
                if payment['status'] == 'captured':
                    razorpay_payment_verified = True
                else:
                    return jsonify({"message": "Payment not successful or not captured"}), 400
            except razorpay.errors.RazorpayError as e:
                current_app.logger.error(f"Razorpay verification failed: {str(e)}")
                return jsonify({"message": "Payment verification failed", "error": str(e)}), 400

        # Create an access code for this batch
        code = generate_access_code()
        access_code_entry = AccessBookingCode(access_code=code)
        db.session.add(access_code_entry)
        db.session.flush()

        confirmed_ids  = []
        pass_type_name = None
        pass_used_id   = None
        user_id        = None

        def _payment_label(mode_value: str) -> str:
            if mode_value == "wallet":
                return "Hash Wallet"
            if mode_value == "payment_gateway":
                return "Online Payment"
            if mode_value == "hour_pass":
                return f"Hour Pass{f' ({pass_type_name})' if pass_type_name else ''}"
            if mode_value == "date_pass":
                return f"Pass{f' ({pass_type_name})' if pass_type_name else ''}"
            if mode_value == "free":
                return "Free"
            return str(mode_value or "unknown").replace("_", " ").title()

        for booking_id in booking_ids:
            booking = Booking.query.filter_by(id=booking_id).first()
            if not booking or booking.status == 'confirmed':
                continue

            if user_id is None:
                user_id = booking.user_id

            available_game = AvailableGame.query.filter_by(id=booking.game_id).first()
            vendor         = Vendor.query.filter_by(id=available_game.vendor_id).first() if available_game else None
            slot_obj       = Slot.query.filter_by(id=booking.slot_id).first()
            user           = User.query.filter_by(id=booking.user_id).first()

            if not all([available_game, vendor, slot_obj, user]):
                current_app.logger.warning(f"Booking {booking_id} missing related data")
                continue

            slot_unit_price = float(
                get_effective_price_for_schedule(vendor.id, available_game, book_date, slot_obj) or 0.0
            )

            # Pass logic
            active_pass = None
            if use_pass:
                active_pass = UserPass.query.filter_by(
                    id=user_pass_id,
                    user_id=user.id,
                    is_active=True
                ).first()
                if not active_pass or active_pass.valid_to < book_date:
                    return jsonify({"message": "Invalid or expired pass"}), 400
                pass_used_id   = active_pass.id
                pass_type_name = active_pass.cafe_pass.pass_type.name if active_pass.cafe_pass.pass_type else None

            # Calculate slot + extras
            slot_price   = available_game.single_slot_price
            extras_total = 0
            for extra in extra_services_list:
                menu_obj = ExtraServiceMenu.query.filter_by(id=extra.get('item_id'), is_active=True).first()
                if not menu_obj:
                    continue
                extras_total += menu_obj.price * extra.get('quantity', 1)

            # Voucher discount
            voucher             = None
            discount_percentage = 0
            if voucher_code:
                voucher = Voucher.query.filter_by(code=voucher_code, user_id=user.id, is_active=True).first()
                if voucher:
                    discount_percentage = voucher.discount_percentage
                else:
                    return jsonify({'message': 'Invalid or expired voucher'}), 400

            # Amount calculation
            if active_pass:
                discount_amount = slot_price
                amount_payable  = extras_total
            else:
                total_before_discount = slot_price + extras_total
                discount_amount       = int(total_before_discount * discount_percentage / 100)
                amount_payable        = total_before_discount - discount_amount
                pass_used_id          = None
                pass_type_name        = None

            # Payment processing
            if payment_mode == "wallet":
                BookingService.debit_wallet(user.id, booking.id, amount_payable)
                payment_mode_used         = "wallet"
                razorpay_payment_verified = True
            else:
                if amount_payable == 0:
                    razorpay_payment_verified = True
                elif not razorpay_payment_verified:
                    return jsonify({"message": "Payment not verified"}), 400
                payment_mode_used = "payment_gateway"

            # Confirm booking
            booking.status         = 'confirmed'
            booking.updated_at     = datetime.utcnow()
            booking.access_code_id = access_code_entry.id

            # Transaction record (consider adding a nullable pass_id to Transaction for traceability)
            transaction = Transaction(
                booking_id       = booking.id,
                vendor_id        = vendor.id,
                user_id          = user.id,
                user_name        = user.name,
                original_amount  = slot_price + extras_total,
                discounted_amount= discount_amount,
                amount           = amount_payable,
                mode_of_payment  = payment_mode_used,
                booking_date     = datetime.utcnow().date(),
                booked_date      = book_date,
                booking_time     = datetime.utcnow().time(),
                reference_id     = payment_id if payment_mode_used == "payment_gateway" else None
            )
            db.session.add(transaction)
            db.session.flush()

            if payment_id and payment_mode_used == "payment_gateway":
                BookingService.save_payment_transaction_mapping(booking.id, transaction.id, payment_id)

            # Clear and save extras
            BookingExtraService.query.filter_by(booking_id=booking.id).delete()
            for extra in extra_services_list:
                menu_obj = ExtraServiceMenu.query.filter_by(id=extra.get('item_id'), is_active=True).first()
                if not menu_obj:
                    continue

                quantity = extra.get('quantity', 1)
                unit_price = menu_obj.price
                total_price = unit_price * quantity

                booking_extra = BookingExtraService(
                    booking_id=booking.id,
                    menu_item_id=menu_obj.id,
                    quantity=quantity,
                    unit_price=unit_price,
                    total_price=total_price
                )
                db.session.add(booking_extra)

            # Mark voucher as used
            if voucher:
                voucher.is_active = False
                db.session.add(VoucherRedemptionLog(
                    user_id    = user.id,
                    voucher_id = voucher.id,
                    booking_id = booking.id
                ))

            # Reward Hash Coins
            user_hash_coin = UserHashCoin.query.filter_by(user_id=user.id).first()
            if not user_hash_coin:
                user_hash_coin = UserHashCoin(user_id=user.id, hash_coins=0)
                db.session.add(user_hash_coin)
            user_hash_coin.hash_coins += 1000

            # Vendor analytics
            BookingService.insert_into_vendor_dashboard_table(transaction.id, -1)
            BookingService.insert_into_vendor_promo_table(transaction.id, -1)

            # - - After booking.status = 'confirmed' and transaction creation --
            # Gather fields for event payload
            # vendor_id already available via vendor.id
            vendor_id = vendor.id
            booking_id_val = booking.id
            slot_id_val = booking.slot_id
            user_id_val = user.id
            username_val = user.name
            game_id_val = booking.game_id
            game_name_val = available_game.game_name         # from AvailableGame
            date_value = book_date                           # already a date
            slot_price_val = available_game.single_slot_price

            # Pull slot metadata (you already have slot_obj)
            start_time_val = slot_obj.start_time
            end_time_val = slot_obj.end_time
            console_id_val = getattr(slot_obj, "console_id", None)

            # Decide booking_status for confirmed
            # If your UI marks confirmed bookings still as 'upcoming' until start time, keep 'upcoming'.
            # If you prefer to mark as 'current' at confirmation, change accordingly.
            booking_status_dim = "upcoming"

            # Build the exact same message shape used in create flow
            event_payload = build_booking_event_payload(
                vendor_id=vendor_id,
                booking_id=booking_id_val,
                slot_id=slot_id_val,
                user_id=user_id_val,
                username=username_val,
                game_id=game_id_val,
                game_name=game_name_val,
                date_value=date_value,
                slot_price=slot_price_val,
                start_time=start_time_val,
                end_time=end_time_val,
                console_id=console_id_val,
                status="confirmed",
                booking_status=booking_status_dim,
                squad_details=booking.squad_details or {}
            )

            # Emit after DB state is consistent; you can emit pre-commit if you prefer,
            # but post-commit avoids clients seeing uncommitted state.
            # booking service: after emit_booking_event(...) to vendor room
            try:
                socketio = current_app.extensions.get('socketio')

                # 1) Existing vendor room emit
                emit_booking_event(socketio, event="booking", data=event_payload, vendor_id=vendor_id)

                # 2) Admin tap: emit every booking event to a dedicated admin room for the dashboard bridge
                # This lets the dashboard receive ALL events upstream without pre-joining every vendor room.
                socketio.emit("booking_admin", sanitize_realtime_payload(event_payload), to="dashboard_admin")

                current_app.logger.info(
                    "confirm_booking.emit_done booking_id=%s vendor_id=%s room=%s admin_room=%s",
                    booking_id_val, vendor_id, f"vendor_{vendor_id}", "dashboard_admin"
                )
            except Exception as e:
                current_app.logger.exception(
                    "confirm_booking.emit_failed booking_id=%s vendor_id=%s error=%s",
                    booking_id_val, vendor_id, e
                )

            # Send booking confirmation email
            booking_mail(
                gamer_name      = user.name,
                gamer_phone     = user.contact_info.phone,
                gamer_email     = user.contact_info.email,
                cafe_name       = vendor.cafe_name,
                booking_date    = datetime.utcnow().strftime("%Y-%m-%d"),
                booked_for_date = str(book_date),
                booking_details = [{
                    "booking_id": booking.id,
                    "slot_time": f"{slot_obj.start_time} - {slot_obj.end_time}"
                }],
                price_paid      = amount_payable
            )

            confirmed_ids.append(booking.id)

        db.session.commit()
        return jsonify({
            'message': 'Bookings confirmed successfully',
            'confirmed_ids': confirmed_ids,
            'pass_used_id': pass_used_id,
            'pass_type': pass_type_name,
            'amount_paid': amount_payable
        }), 200

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Error confirming booking")
        return jsonify({'error': str(e)}), 500 """

# controllers/booking_controller.py - UPDATED confirm_booking function

@booking_blueprint.route('/bookings/confirm', methods=['POST'])
@booking_blueprint.route('/confirm/bookings', methods=['POST'])
@auth_required_self(decrypt_user=True)
def confirm_booking():
    if getattr(g, 'token_expired', False):
        return jsonify(message='Token expired'), 401
    try:
        data = request.get_json(force=True)

        if not isinstance(data, dict):
            return jsonify(message='A JSON object is required'), 400
        booking_ids = data.get('booking_id')
        payment_id = data.get('payment_id')
        razorpay_order_id = data.get('razorpay_order_id') or data.get('order_id')
        book_date_str = data.get('book_date')
        voucher_code = data.get('voucher_code')
        payment_mode = data.get('payment_mode', "payment_gateway")
        squad_payload = data.get("squad_details") or data.get("squadDetails") or None
        
        # NEW: Hour-based pass parameters
        use_hour_pass = bool(data.get('use_hour_pass', False))
        hour_pass_uid = data.get('hour_pass_uid') or data.get('pass_uid')  # Optional: specific pass
        
        # Keep existing date-based pass logic
        use_pass = bool(data.get('use_pass', False))
        user_pass_id = data.get('user_pass_id')
        
        extra_services_list = data.get('extra_services', [])

        current_app.logger.info(f"Confirm payload: {data}")

        for flag in ('use_pass', 'use_hour_pass'):
            if flag in data and type(data[flag]) is not bool:
                return jsonify(message=f'{flag} must be boolean'), 400
        normalized_payment_mode = str(payment_mode or '').strip().lower()
        aliases = {'hash_wallet': 'wallet', 'wallet_credit': 'wallet', 'gateway': 'payment_gateway',
                   'pass_hour': 'hour_pass', 'pass': 'date_pass', 'cafe_pass': 'date_pass',
                   'global_pass': 'date_pass', 'hash_global_pass': 'date_pass', 'cafe_specific_pass': 'date_pass'}
        payment_mode = aliases.get(normalized_payment_mode, normalized_payment_mode)
        if use_hour_pass and use_pass:
            return jsonify(message='Select one pass type'), 400
        # The app sends payment_mode "none" with a pass, so the pass flag decides first.
        if use_hour_pass:
            payment_mode = 'hour_pass'
        elif use_pass:
            payment_mode = 'date_pass'
        # "voucher" is the app's checkout for a voucher that covers the whole bill.
        if payment_mode not in {'wallet', 'cafe_wallet', 'payment_gateway', 'date_pass', 'hour_pass', 'voucher'}:
            return jsonify(message='Unsupported confirmation method. Pay in cafe must use the acceptance flow.'), 400
        if payment_mode == 'date_pass' and user_pass_id:
            # The app lists both pass kinds and sends use_pass for either.
            owned_pass = app_checkout.owned_pass(g.auth_user_id, user_pass_id)
            if owned_pass and owned_pass.pass_mode == 'hour_based':
                payment_mode, hour_pass_uid = 'hour_pass', owned_pass.pass_uid
        use_hour_pass = payment_mode == 'hour_pass'
        use_pass = payment_mode == 'date_pass'
        if (use_pass or use_hour_pass) and extra_services_list:
            return jsonify(message='Passes cover gaming only. Order food separately.'), 400

        def _payment_label(mode_value: str) -> str:
            if mode_value == "wallet":
                return "Hash Wallet"
            if mode_value == "payment_gateway":
                return "Online Payment"
            if mode_value == "hour_pass":
                return f"Hour Pass{f' ({pass_type_name})' if pass_type_name else ''}"
            if mode_value == "date_pass":
                return f"Pass{f' ({pass_type_name})' if pass_type_name else ''}"
            if mode_value == "free":
                return "Free"
            return str(mode_value or "unknown").replace("_", " ").title()

        if not booking_ids or not book_date_str:
            return jsonify({'message': 'booking_id and book_date are required'}), 400
        
        # Validate mutual exclusivity
        if use_hour_pass and use_pass:
            return jsonify({'message': 'Cannot use both hour-based and date-based pass'}), 400
        
        if use_hour_pass and not hour_pass_uid:
            # Will auto-select best available pass
            pass

        # Parse book_date (accept YYYY-MM-DD, YYYYMMDD, or ISO)
        book_date = _coerce_date_value(book_date_str)
        if not book_date:
            return jsonify({"message": "Invalid book_date format. Use YYYY-MM-DD or YYYYMMDD."}), 400

        if isinstance(booking_ids, int):
            booking_ids = [booking_ids]
        elif not isinstance(booking_ids, list):
            return jsonify({'message': 'booking_id must be a list or integer'}), 400
        if any(isinstance(v, bool) or not str(v).isdigit() or int(v) <= 0 for v in booking_ids):
            return jsonify(message='booking_id must contain positive integer IDs'), 400
        try:
            booking_ids = [int(v) for v in booking_ids]
        except (TypeError, ValueError):
            return jsonify({'message': 'booking_id contains invalid values'}), 400
        if len(booking_ids) > 20:
            return jsonify({'message': 'Cannot confirm more than 20 bookings per request'}), 400
        if payment_mode == 'cafe_wallet':
            # Same vendor-before-booking order as QR/extension reservations.
            vendor_ids = db.session.query(AvailableGame.vendor_id).join(Booking,Booking.game_id==AvailableGame.id).filter(Booking.id.in_(booking_ids)).distinct().all()
            for (vid,) in sorted(vendor_ids):
                db.session.execute(text('SELECT pg_advisory_xact_lock(220926,:vid)'),{'vid':vid})

        # The app sends the same confirm again after a 5xx or a timeout. Wait for the
        # first one, then answer with its result instead of "already used".
        app_checkout.lock_bookings(booking_ids)
        earlier = app_checkout.finished_checkout(g.auth_user_id, booking_ids, book_date, payment_mode, payment_id)
        if earlier:
            db.session.rollback()
            return jsonify(earlier), 200

        # Setup Razorpay client
        RAZORPAY_KEY_ID = current_app.config.get("RAZORPAY_KEY_ID")
        RAZORPAY_KEY_SECRET = current_app.config.get("RAZORPAY_KEY_SECRET")
        razorpay_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
        razorpay_payment_verified = False
        razorpay_payment = None
        gateway_payment_ledger = None

        # Verify Razorpay payment if using gateway
        if payment_mode == "payment_gateway" and not use_hour_pass:
            if not payment_id:
                return jsonify({"message": "payment_id required for payment_gateway mode"}), 400
            try:
                payment = razorpay_client.payment.fetch(payment_id)
                if payment['status'] == 'captured':
                    if razorpay_order_id and str(payment.get("order_id") or "") != str(razorpay_order_id):
                        return jsonify({"message": "Payment does not belong to the supplied order"}), 400
                    order = razorpay_client.order.fetch(payment.get("order_id"))
                    if (order.get('notes') or {}).get('purpose') == 'pass_purchase':
                        return jsonify(message='Use this payment to complete its pass purchase'), 400
                    if (order.get('notes') or {}).get('purpose') == gamer_food_orders.MEAL_PURPOSE:
                        return jsonify(message='This payment was for food, not for a booking'), 400
                    if (order.get('notes') or {}).get('purpose') in PLATFORM_PURPOSES:
                        return jsonify(message='Platform payments cannot be used for a booking'), 400
                    owner_note = (order.get("notes") or {}).get("user_id") or (payment.get("notes") or {}).get("user_id")
                    if str(owner_note or "") != str(int(g.auth_user_id)):
                        return jsonify({"message": "Payment order does not belong to this user"}), 403
                    payment_alerts.watch(payment_id, g.auth_user_id, booking_ids)
                    existing_payment = BookingGatewayPayment.query.filter_by(payment_id=str(payment_id)).with_for_update().first()
                    if existing_payment:
                        return jsonify({"message": "Payment has already been used for another booking"}), 409
                    razorpay_payment = payment
                    gateway_payment_ledger = BookingGatewayPayment(
                        payment_id=str(payment_id),
                        order_id=str(payment.get("order_id") or ""),
                        user_id=int(g.auth_user_id),
                        amount=Decimal(str(payment.get("amount") or 0)) / Decimal("100"),
                        currency=str(payment.get("currency") or "").upper(),
                        status="processing",
                    )
                    db.session.add(gateway_payment_ledger)
                    db.session.flush()
                    razorpay_payment_verified = True
                else:
                    return jsonify({"message": "Payment not successful"}), 400
            except razorpay.errors.RazorpayError as e:
                return jsonify({"message": "Payment verification failed", "error": str(e)}), 400

        # Create access code
        code = generate_access_code()
        access_code_entry = AccessBookingCode(access_code=code)
        db.session.add(access_code_entry)
        db.session.flush()

        confirmed_ids = []
        pass_type_name = None
        pass_used_id = None
        hour_pass_used = None
        amount_payable = 0
        total_amount_paid = 0.0
        total_hours_deducted = Decimal('0')
        mail_jobs = []
        vendor_mail_jobs = {}
        voucher_used = False
        extras_saved = False

        booking_objects = (
            Booking.query
            .options(
                joinedload(Booking.game),
                joinedload(Booking.slot),
                joinedload(Booking.squad_members),
            )
            .filter(Booking.id.in_(booking_ids))
            .order_by(Booking.id)
            # Joined optional relations cannot be locked by PostgreSQL.
            .with_for_update(of=Booking)
            .all()
        )
        if len(set(booking_ids)) != len(booking_ids) or len(booking_objects) != len(booking_ids):
            return jsonify(message='Every booking ID must exist and occur only once'), 400
        if (razorpay_payment_verified and any(b.status == 'verification_failed' for b in booking_objects)
                and all(int(b.user_id or 0) == int(g.auth_user_id) for b in booking_objects)):
            # Paid, but the hold ran out while the gamer was in the UPI app.
            if not app_checkout.reopen_expired_holds(g.auth_user_id, booking_objects):
                db.session.rollback()
                current_app.logger.error(
                    "booking.paid_but_unavailable user_id=%s booking_ids=%s payment_id=%s: refund needed",
                    g.auth_user_id, booking_ids, payment_id)
                return jsonify(message='Your payment arrived after the hold ended and this time is now taken. '
                                       'Please contact support for a refund.', code='slot_taken_after_payment'), 409
        if any(booking.status != 'pending_verified' for booking in booking_objects):
            return jsonify(message='Only unpaid pending bookings can be confirmed here'), 409
        if not booking_objects:
            return jsonify({'message': 'No pending bookings found for confirmation'}), 404
        if any(int(booking.user_id or 0) != int(g.auth_user_id) for booking in booking_objects):
            return jsonify({'message': 'You can only confirm your own bookings'}), 403
        for booking in booking_objects:
            held_details = booking.squad_details if isinstance(booking.squad_details, dict) else {}
            held_date = _coerce_date_value(held_details.get('booked_date'))
            if held_date is None:
                return jsonify(message='This hold predates date validation. Create a new booking hold.'), 409
            if held_date != book_date:
                return jsonify(message='book_date must match the reserved booking date'), 400
        if any(not booking.game or not booking.slot for booking in booking_objects) or len({booking.game.vendor_id for booking in booking_objects}) != 1:
            return jsonify(message='Confirm valid bookings for one cafe at a time'), 400
        booking_map = {b.id: b for b in booking_objects}
        first_booking = booking_objects[0] if booking_objects else None
        first_game = first_booking.game if first_booking else None
        vendor_squad_policy = (
            _load_squad_pricing_policy(first_game.vendor_id)
            if first_game
            else {"pc": _default_squad_policy_for_max_players(10)}
        )

        persisted_squad_details = first_booking.squad_details if first_booking and isinstance(first_booking.squad_details, dict) else {}
        if squad_payload is not None and first_game:
            try:
                persisted_squad_details = _normalize_squad_booking_payload(
                    squad_payload,
                    first_game.game_name or "",
                    vendor_id=first_game.vendor_id,
                    vendor_policy=vendor_squad_policy,
                )
            except ValueError as squad_error:
                return jsonify({"message": str(squad_error)}), 400
            if (persisted_squad_details.get("enabled")
                    and _requires_multi_console_units(first_game.game_name or "", vendor_id=first_game.vendor_id)
                    and any(booking_units(b.squad_details) > persisted_squad_details["player_count"] for b in booking_objects)):
                return jsonify({"message": "Squad size is smaller than the PCs reserved. Create a new booking."}), 400
            for booking in booking_objects:
                # Keep what the hold recorded (slot_units): a cancel returns that many PCs.
                booking.squad_details = {**(booking.squad_details or {}), **persisted_squad_details,
                                         "booked_date": book_date.isoformat()}

        squad_enabled = bool(persisted_squad_details.get("enabled"))
        squad_console_group = str(persisted_squad_details.get("console_group") or "").strip().lower()
        squad_player_count = int(
            persisted_squad_details.get("player_count")
            or persisted_squad_details.get("playerCount")
            or 1
        )
        if squad_enabled and (use_hour_pass or use_pass):
            return jsonify({"message": "Pass-based confirmation is not supported for squad bookings."}), 400

        user_ids = {b.user_id for b in booking_objects}
        users = (
            User.query
            .options(joinedload(User.contact_info))
            .filter(User.id.in_(user_ids))
            .all()
            if user_ids else []
        )
        user_map = {u.id: u for u in users}

        vendor_ids = {b.game.vendor_id for b in booking_objects if b.game is not None}
        vendors = Vendor.query.filter(Vendor.id.in_(vendor_ids)).all() if vendor_ids else []
        vendor_map = {v.id: v for v in vendors}
        vendor_contacts = (
            ContactInfo.query
            .filter(ContactInfo.parent_type == "vendor")
            .filter(ContactInfo.parent_id.in_(vendor_ids))
            .all()
            if vendor_ids else []
        )
        vendor_contact_map = {vc.parent_id: vc for vc in vendor_contacts if vc and vc.email}

        game_ids = {b.game.id for b in booking_objects if b.game is not None}
        now_ist = datetime.now(IST)
        current_date = now_ist.date()
        current_time = now_ist.time().replace(tzinfo=None)
        offers = (
            ConsolePricingOffer.query
            .filter(
                ConsolePricingOffer.is_active == True,
                ConsolePricingOffer.available_game_id.in_(game_ids),
                ConsolePricingOffer.vendor_id.in_(vendor_ids),
                ConsolePricingOffer.start_date <= current_date,
                ConsolePricingOffer.end_date >= current_date,
                or_(
                    and_(
                        ConsolePricingOffer.start_date == ConsolePricingOffer.end_date,
                        ConsolePricingOffer.start_time <= current_time,
                        ConsolePricingOffer.end_time > current_time
                    ),
                    and_(
                        ConsolePricingOffer.start_date == current_date,
                        ConsolePricingOffer.end_date > current_date,
                        ConsolePricingOffer.start_time <= current_time
                    ),
                    and_(
                        ConsolePricingOffer.start_date < current_date,
                        ConsolePricingOffer.end_date == current_date,
                        ConsolePricingOffer.end_time > current_time
                    ),
                    and_(
                        ConsolePricingOffer.start_date < current_date,
                        ConsolePricingOffer.end_date > current_date
                    )
                )
            )
            .all()
            if game_ids else []
        )
        effective_price_by_game = {}
        for offer in offers:
            key = offer.available_game_id
            offered = float(offer.offered_price)
            if key not in effective_price_by_game or offered < effective_price_by_game[key]:
                effective_price_by_game[key] = offered

        menu_ids = {extra.get('item_id') for extra in extra_services_list if extra.get('item_id') is not None}
        menu_rows = (
            ExtraServiceMenu.query
            .filter(ExtraServiceMenu.id.in_(menu_ids), ExtraServiceMenu.is_active == True)
            .all()
            if menu_ids else []
        )
        menu_map = {m.id: m for m in menu_rows}
        total_extras_cost = 0.0
        for extra in extra_services_list:
            menu_obj = menu_map.get(extra.get('item_id'))
            quantity = int(extra.get('quantity', 1) or 1)
            if not menu_obj or not menu_obj.category or menu_obj.category.vendor_id != first_game.vendor_id or quantity <= 0:
                return jsonify({
                    "message": f"Invalid extra service item '{extra.get('item_id')}' in request"
                }), 400
            stock_ok, stock_error = _ensure_menu_stock_available(menu_obj, quantity)
            if not stock_ok:
                return jsonify({"message": stock_error}), 400
            total_extras_cost += float(menu_obj.price or 0) * float(quantity)
        extras_total_per_booking = (total_extras_cost / len(booking_ids)) if booking_ids else 0.0

        effective_price_by_game = effective_price_by_game or {}
        base_slot_price_for_squad_by_game = {}
        squad_discount_per_slot_by_game = {}
        required_extra_controller_qty = 0
        extra_controller_fare_total = 0.0

        if squad_enabled and str(persisted_squad_details.get("pricing_mode") or "").strip().lower() == "controller_pricing":
            required_extra_controller_qty = max(0, squad_player_count - 1)
            if required_extra_controller_qty > 0 and first_game:
                computed_controller_fare = calculate_extra_controller_fare(
                    vendor_id=first_game.vendor_id,
                    available_game_id=first_game.id,
                    quantity=required_extra_controller_qty,
                )
                if computed_controller_fare is None:
                    return jsonify({
                        "message": "Controller pricing is not configured for this console type."
                    }), 400
                extra_controller_fare_total = float(computed_controller_fare or 0.0)

        for booking in booking_objects:
            if not booking.game:
                continue
            game_effective_price = effective_price_by_game.get(
                booking.game.id,
                float(booking.game.single_slot_price or 0.0)
            )
            uses_multi_slot_units = bool(
                squad_enabled and _requires_multi_console_units(booking.game.game_name or "", vendor_id=booking.game.vendor_id)
            )
            base_slot_price_for_squad_by_game[booking.game.id] = (
                game_effective_price * squad_player_count
                if uses_multi_slot_units else game_effective_price
            )
            squad_discount_per_slot_by_game[booking.game.id] = (
                (base_slot_price_for_squad_by_game[booking.game.id] * float(persisted_squad_details.get("discount_percent") or 0.0) / 100.0)
                if str(persisted_squad_details.get("pricing_mode") or "").strip().lower() == "squad_discount"
                else 0.0
            )

        user_hash_coins = (
            UserHashCoin.query.filter(UserHashCoin.user_id.in_(user_ids)).all()
            if user_ids else []
        )
        hash_coin_map = {uhc.user_id: uhc for uhc in user_hash_coins}
        active_pass_cache = {}
        voucher_cache = {}

        # Desk rate card checkout (off unless DESK_RATE_CHECKOUT_VENDORS names this cafe):
        # solo bookings without a pass pay the rate-card total for their run of slots.
        desk_rate_price_by_booking = {}
        offers_in_app = app_offers.booking_offers(first_game.vendor_id, first_booking.squad_details)
        if not (use_pass or use_hour_pass or squad_enabled) and len(game_ids) == 1:
            desk_rate_price_by_booking = _desk_rate_line_prices(
                first_game.vendor_id, first_game,
                [(booking.id, booking.slot) for booking in booking_objects], book_date, offers_in_app,
            )
        if desk_rate_price_by_booking and razorpay_payment is not None:
            # Older app versions still pay the sum of slot prices: if the captured
            # amount is exactly that old total (and not the new one), charge it.
            checkout_voucher = (
                Voucher.query.filter_by(code=voucher_code, user_id=int(g.auth_user_id), is_active=True).first()
                if voucher_code else None
            )

            voucher_percent = checkout_voucher.discount_percentage if checkout_voucher else None
            slot_sum_prices = [
                float(get_effective_price_for_schedule(first_game.vendor_id, b.game, book_date, b.slot, offers_in_app) or 0.0)
                for b in booking_objects
            ]
            quoted_prices = [desk_rate_price_by_booking[b.id] for b in booking_objects]
            if not _gateway_pays_desk_rate(razorpay_payment.get("amount"), quoted_prices, slot_sum_prices,
                                           extras_total_per_booking, voucher_percent, extra_controller_fare_total):
                desk_rate_price_by_booking = {}

        if offers_in_app and razorpay_payment is not None and not desk_rate_price_by_booking:
            offers_in_app = _app_offers_paid_for(
                razorpay_payment.get("amount"), booking_objects, book_date, offers_in_app, persisted_squad_details,
                extras_total_per_booking, voucher_code, extra_controller_fare_total,
            )

        for booking_id in booking_ids:
            booking = booking_map.get(booking_id)
            if not booking or booking.status == 'confirmed':
                continue

            available_game = booking.game
            slot_obj = booking.slot
            user = user_map.get(booking.user_id)
            vendor = vendor_map.get(available_game.vendor_id) if available_game else None

            if not all([available_game, vendor, slot_obj, user]):
                current_app.logger.warning(f"Booking {booking_id} missing related data")
                continue
            uses_multi_slot_units = bool(
                squad_enabled and _requires_multi_console_units(available_game.game_name or "", vendor_id=available_game.vendor_id)
            )
            if booking.id in desk_rate_price_by_booking:
                slot_unit_price = desk_rate_price_by_booking[booking.id]
            else:
                slot_unit_price = float(get_effective_price_for_schedule(
                    vendor.id, available_game, book_date, slot_obj, offers_in_app) or 0.0)

            captain_phone = user.contact_info.phone if user and user.contact_info else ""
            if squad_enabled and not booking.squad_members:
                squad_member_bindings = _build_squad_member_bindings(
                    user,
                    user.name,
                    captain_phone,
                    persisted_squad_details,
                )
                for binding in squad_member_bindings:
                    db.session.add(
                        BookingSquadMember(
                            booking_id=int(booking.id),
                            member_user_id=binding.get("member_user_id"),
                            member_position=int(binding.get("member_position") or 0),
                            is_captain=bool(binding.get("is_captain", False)),
                            name_snapshot=str(binding.get("name_snapshot") or "")[:255],
                            phone_snapshot=str(binding.get("phone_snapshot") or "")[:50],
                        )
                    )

            # HOUR-BASED PASS LOGIC
            if use_hour_pass:
                try:
                    from services.pass_service import PassService
                    
                    # Get valid pass
                    user_hour_pass = PassService.get_valid_user_pass(
                        user_id=user.id,
                        vendor_id=vendor.id,
                        pass_uid=hour_pass_uid,
                        check_date=book_date
                    )
                    
                    if not user_hour_pass:
                        return jsonify({'message': 'No valid hour-based pass found'}), 404
                    
                    # Calculate hours for this slot
                    hours_needed = PassService.calculate_slot_hours(
                        slot_id=slot_obj.id,
                        cafe_pass=user_hour_pass.cafe_pass
                    )
                    
                    # Check sufficient balance
                    if user_hour_pass.remaining_hours < hours_needed:
                        return jsonify({
                            'message': f'Insufficient hours. Need: {hours_needed}, Available: {user_hour_pass.remaining_hours}'
                        }), 400
                    
                    # Redeem hours
                    redemption = PassService.redeem_pass_hours(
                        user_pass_id=user_hour_pass.id,
                        vendor_id=vendor.id,
                        hours_to_deduct=hours_needed,
                        redemption_method='app_booking',
                        booking_id=booking.id,
                        session_start=slot_obj.start_time,
                        session_end=slot_obj.end_time
                    )
                    
                    hour_pass_used = user_hour_pass
                    total_hours_deducted += hours_needed
                    pass_used_id = user_hour_pass.id
                    pass_type_name = user_hour_pass.cafe_pass.name
                    
                    # Slot is free with pass
                    slot_price = slot_unit_price
                    discount_amount = slot_price
                    amount_payable = 0  # Free slot
                    
                    current_app.logger.info(
                        f"Hour pass redeemed: booking_id={booking.id} hours={hours_needed} "
                        f"remaining={user_hour_pass.remaining_hours}"
                    )
                    
                except ValueError as e:
                    return jsonify({'message': str(e)}), 400
                except Exception as e:
                    current_app.logger.error(f"Hour pass redemption failed: {str(e)}")
                    return jsonify({'message': 'Pass redemption failed'}), 500

            # EXISTING DATE-BASED PASS LOGIC
            elif use_pass:
                pass_cache_key = (user.id, user_pass_id)
                if pass_cache_key not in active_pass_cache:
                    active_pass_cache[pass_cache_key] = UserPass.query.filter_by(
                        id=user_pass_id,
                        user_id=user.id,
                        is_active=True,
                        pass_mode='date_based'
                    ).first()
                active_pass = active_pass_cache[pass_cache_key]
                if (not active_pass or not active_pass.cafe_pass or not active_pass.cafe_pass.is_active
                    or active_pass.cafe_pass.vendor_id not in (None, vendor.id)
                    or (active_pass.valid_from and active_pass.valid_from > book_date)
                    or (active_pass.valid_to and active_pass.valid_to < book_date)):
                    return jsonify({"message": "Invalid or expired date-based pass"}), 400
                pass_used_id = active_pass.id
                pass_type_name = active_pass.cafe_pass.pass_type.name if active_pass.cafe_pass.pass_type else None
                slot_price = slot_unit_price
                discount_amount = slot_price
                amount_payable = 0

            # NO PASS - REGULAR PAYMENT
            else:
                slot_price = slot_unit_price * (squad_player_count if uses_multi_slot_units else 1)
                discount_amount = (
                    (slot_price * float(persisted_squad_details.get("discount_percent") or 0.0) / 100.0)
                    if str(persisted_squad_details.get("pricing_mode") or "").strip().lower() == "squad_discount"
                    else 0.0
                )
                amount_payable = max(slot_price - discount_amount, 0.0)

            # Add per-slot share of extras
            amount_payable += extras_total_per_booking

            # Apply the voucher to every booking in this checkout. The app
            # takes the percentage off the whole subtotal (all slots + food),
            # so discounting only the first booking (and truncating to whole
            # rupees) made the paid amount differ from the booking total.
            voucher = None
            if voucher_code and amount_payable > 0:
                if user.id not in voucher_cache:
                    voucher_cache[user.id] = Voucher.query.filter_by(
                        code=voucher_code,
                        user_id=user.id,
                        is_active=True
                    ).first()
                voucher = voucher_cache[user.id]
                if voucher:
                    # Off the price before the squad discount, as the app's summary shows it.
                    before_squad_discount = amount_payable + discount_amount
                    voucher_discount = min(
                        voucher_discount_amount(before_squad_discount, voucher.discount_percentage), amount_payable)
                    discount_amount += voucher_discount
                    amount_payable -= voucher_discount

            from services.payment_methods import require_method
            if use_hour_pass:
                accepted = 'hash_global_pass' if user_hour_pass.cafe_pass.vendor_id is None else 'cafe_specific_pass'
            elif use_pass:
                accepted = 'hash_global_pass' if active_pass.cafe_pass.vendor_id is None else 'cafe_specific_pass'
            else:
                accepted = 'hash_wallet' if payment_mode == 'wallet' else 'cafe_wallet' if payment_mode == 'cafe_wallet' else 'payment_gateway'
            if payment_mode == 'voucher':
                if amount_payable > 0 or extra_controller_fare_total > 0:
                    db.session.rollback()
                    return jsonify(message='This voucher does not cover the full amount. Choose a payment method.'), 400
            else:
                require_method(vendor.id, accepted)

            # Payment processing
            normalized_payment_mode = str(payment_mode or "").strip().lower()
            if normalized_payment_mode in {"wallet", "hash_wallet"} and amount_payable > 0:
                BookingService.debit_wallet(user.id, booking.id, amount_payable)
                payment_mode_used = "wallet"
            elif normalized_payment_mode == 'cafe_wallet':
                from services.cafe_booking_wallet import move
                move(vendor.id,user.id,booking.id,amount_payable)
                payment_mode_used = 'cafe_wallet'
            elif use_hour_pass:
                payment_mode_used = "hour_pass"
            elif use_pass:
                payment_mode_used = "date_pass"
            elif normalized_payment_mode in {"cash", "pay_at_cafe"}:
                payment_mode_used = "pay_at_cafe"
            else:
                if amount_payable == 0:
                    payment_mode_used = "free"
                elif not razorpay_payment_verified:
                    return jsonify({"message": "Payment not verified"}), 400
                else:
                    payment_mode_used = "payment_gateway"

            _log_pricing_event(
                "app_confirm_booking_line",
                vendor_id=vendor.id,
                booking_id=booking.id,
                slot_id=booking.slot_id,
                book_date=book_date,
                unit_price=slot_unit_price,
                pricing_source="rate_card" if booking.id in desk_rate_price_by_booking else "slot_price",
                discount_amount=discount_amount,
                extras_total=extras_total_per_booking,
                amount_payable=amount_payable,
                payment_mode=payment_mode_used,
            )

            # payment label available via _payment_label

            # Confirm booking
            booking.status = 'confirmed'
            booking.updated_at = datetime.utcnow()
            booking.access_code_id = access_code_entry.id

            app_fee_amount = resolve_app_fee_amount(amount_payable, data, source_channel="app")
            payment_use_case = accepted
            settlement_status = resolve_settlement_status(payment_use_case)

            # Create transaction
            transaction = Transaction(
                booking_id=booking.id,
                vendor_id=vendor.id,
                user_id=user.id,
                user_name=user.name,
                original_amount=slot_price + extras_total_per_booking,
                discounted_amount=discount_amount,
                amount=amount_payable,
                mode_of_payment=payment_mode_used,
                payment_use_case=payment_use_case,
                settlement_status=settlement_status,
                booking_date=datetime.utcnow().date(),
                booked_date=book_date,
                booking_time=datetime.utcnow().time(),
                reference_id=payment_id if payment_mode_used == "payment_gateway" else None,
                base_amount=float(slot_price or 0.0),
                meals_amount=float(extras_total_per_booking or 0.0),
                controller_amount=0.0,
                waive_off_amount=float(discount_amount or 0.0),
                app_fee_amount=float(app_fee_amount or 0.0),
            )
            db.session.add(transaction)
            db.session.flush()
            total_amount_paid += float(amount_payable or 0.0)

            # Save payment mapping if gateway used
            if payment_id and payment_mode_used == "payment_gateway":
                BookingService.save_payment_transaction_mapping(booking.id, transaction.id, payment_id)

            # Save extras once per checkout (they are charged once, split over
            # the bookings); repeating them per slot consumed stock N times.
            BookingExtraService.query.filter_by(booking_id=booking.id).delete()
            for extra in (extra_services_list if not extras_saved else []):
                menu_obj = menu_map.get(extra.get('item_id'))
                if not menu_obj:
                    continue

                quantity = int(extra.get('quantity', 1) or 1)
                stock_ok, stock_error = _ensure_menu_stock_available(menu_obj, quantity)
                if not stock_ok:
                    db.session.rollback()
                    return jsonify({"message": stock_error}), 400
                _consume_menu_stock(menu_obj, quantity)
                unit_price = menu_obj.price
                total_price = unit_price * quantity

                booking_extra = BookingExtraService(
                    booking_id=booking.id,
                    menu_item_id=menu_obj.id,
                    quantity=quantity,
                    unit_price=unit_price,
                    total_price=total_price
                )
                db.session.add(booking_extra)
            extras_saved = True

            # Mark voucher as used (once per checkout)
            if voucher and not voucher_used:
                voucher.is_active = False
                voucher_used = True
                db.session.add(VoucherRedemptionLog(
                    user_id=user.id,
                    voucher_id=voucher.id,
                    booking_id=booking.id
                ))

            # Reward Hash Coins (skip if hour pass used to avoid double reward)
            if not use_hour_pass:
                user_hash_coin = hash_coin_map.get(user.id)
                if not user_hash_coin:
                    user_hash_coin = UserHashCoin(user_id=user.id, hash_coins=0)
                    db.session.add(user_hash_coin)
                    hash_coin_map[user.id] = user_hash_coin
                user_hash_coin.hash_coins += 1000

            # Vendor analytics (batched in same DB transaction; no per-booking commit)
            dashboard_table = f"VENDOR_{vendor.id}_DASHBOARD"
            promo_table = f"VENDOR_{vendor.id}_PROMO_DETAIL"
            book_status = "extra" if booking.status == "extra" else "upcoming"
            try:
                db.session.execute(text(f"""
                    INSERT INTO {dashboard_table}
                    (username, user_id, start_time, end_time, date, book_id, game_id, game_name, console_id, book_status)
                    VALUES (:username, :user_id, :start_time, :end_time, :date, :book_id, :game_id, :game_name, :console_id, :book_status)
                """), {
                    "username": user.name,
                    "user_id": user.id,
                    "start_time": slot_obj.start_time,
                    "end_time": slot_obj.end_time,
                    "date": book_date,
                    "book_id": booking.id,
                    "game_id": booking.game_id,
                    "game_name": available_game.game_name,
                    "console_id": -1,
                    "book_status": book_status
                })
                db.session.execute(text(f"""
                    INSERT INTO {promo_table}
                    (booking_id, transaction_id, promo_code, discount_applied, actual_price)
                    VALUES (:booking_id, :transaction_id, :promo_code, :discount_applied, :actual_price)
                """), {
                    "booking_id": booking.id,
                    "transaction_id": transaction.id,
                    "promo_code": "NOPROMO",
                    "discount_applied": "0",
                    "actual_price": amount_payable if amount_payable else 0.0
                })
            except SQLAlchemyError as analytics_exc:
                current_app.logger.warning(
                    "Non-blocking analytics insert failed for booking_id=%s: %s",
                    booking.id,
                    analytics_exc
                )

            # Emit WebSocket event
            try:
                socketio = current_app.extensions.get('socketio')
                event_payload = build_booking_event_payload(
                    vendor_id=vendor.id,
                    booking_id=booking.id,
                    slot_id=booking.slot_id,
                    user_id=user.id,
                    username=user.name,
                    game_id=booking.game_id,
                    game_name=available_game.game_name,
                    date_value=book_date.isoformat() if hasattr(book_date, "isoformat") else str(book_date),
                    slot_price=slot_unit_price,
                    start_time=slot_obj.start_time,
                    end_time=slot_obj.end_time,
                    console_id=None,
                    status="confirmed",
                    booking_status="upcoming",
                    squad_details=booking.squad_details or {}
                )
                emit_booking_event(socketio, event="booking", data=event_payload, vendor_id=vendor.id)
                socketio.emit("booking_admin", sanitize_realtime_payload(event_payload), to="dashboard_admin")
            except Exception as e:
                current_app.logger.exception(f"WebSocket emit failed: {e}")

            # Send confirmation email asynchronously after commit
            if user.contact_info:
                mail_jobs.append({
                    "gamer_name": user.name,
                    "gamer_phone": user.contact_info.phone,
                    "gamer_email": user.contact_info.email,
                    "cafe_name": vendor.cafe_name,
                    "booking_date": datetime.utcnow().strftime("%Y-%m-%d"),
                    "booked_for_date": str(book_date),
                    "booking_details": [{
                        "booking_id": booking.id,
                        "slot_time": f"{slot_obj.start_time} - {slot_obj.end_time}"
                    }],
                    "price_paid": amount_payable,
                    "app_fee_amount": float(app_fee_amount or 0.0),
                    "net_total": max(float(amount_payable or 0.0) - float(app_fee_amount or 0.0), 0.0),
                })

            # Notify vendor for app-confirmed bookings
            vendor_contact = vendor_contact_map.get(vendor.id) if vendor else None
            if vendor_contact and vendor_contact.email:
                job = vendor_mail_jobs.get(vendor.id)
                if not job:
                    job = {
                        "vendor_email": vendor_contact.email,
                        "cafe_name": vendor.cafe_name if vendor else "Gaming Cafe",
                        "booking_date": datetime.utcnow().strftime("%Y-%m-%d"),
                        "booked_for_date": str(book_date),
                        "payment_type": _payment_label(payment_mode_used),
                        "booking_details": [],
                        "total_amount_paid": 0.0,
                        "total_app_fee": 0.0,
                        "net_total_paid": 0.0,
                    }
                if job["payment_type"] != _payment_label(payment_mode_used):
                    job["payment_type"] = "Mixed"
                job["booking_details"].append({
                    "booking_id": booking.id,
                    "slot_time": f"{slot_obj.start_time} - {slot_obj.end_time}",
                    "gamer_name": user.name,
                    "amount_paid": float(amount_payable or 0.0),
                    "app_fee_amount": float(app_fee_amount or 0.0),
                })
                job["total_amount_paid"] = float(job.get("total_amount_paid") or 0.0) + float(amount_payable or 0.0)
                job["total_app_fee"] = float(job.get("total_app_fee") or 0.0) + float(app_fee_amount or 0.0)
                job["net_total_paid"] = float(job.get("net_total_paid") or 0.0) + max(float(amount_payable or 0.0) - float(app_fee_amount or 0.0), 0.0)
                vendor_mail_jobs[vendor.id] = job

            confirmed_ids.append(booking.id)

        if (
            squad_enabled
            and str(persisted_squad_details.get("pricing_mode") or "").strip().lower() == "controller_pricing"
            and extra_controller_fare_total > 0
            and booking_objects
        ):
            controller_booking = booking_objects[0]
            controller_game = controller_booking.game
            controller_user = user_map.get(controller_booking.user_id)
            controller_vendor = vendor_map.get(controller_game.vendor_id) if controller_game else None
            if controller_game and controller_user and controller_vendor:
                if payment_mode == "wallet":
                    BookingService.debit_wallet(
                        controller_user.id,
                        controller_booking.id,
                        float(extra_controller_fare_total or 0.0)
                    )
                if payment_mode == 'cafe_wallet':
                    from services.cafe_booking_wallet import move
                    move(controller_vendor.id,controller_user.id,controller_booking.id,extra_controller_fare_total,component='controller')
                controller_payment_mode = payment_mode if payment_mode in ('wallet','cafe_wallet') else "payment_gateway"
                controller_app_fee = resolve_app_fee_amount(
                    float(extra_controller_fare_total or 0.0),
                    data,
                    source_channel="app",
                )
                controller_transaction = Transaction(
                    booking_id=controller_booking.id,
                    vendor_id=controller_vendor.id,
                    user_id=controller_user.id,
                    user_name=controller_user.name,
                    original_amount=extra_controller_fare_total,
                    discounted_amount=0.0,
                    amount=extra_controller_fare_total,
                    mode_of_payment=controller_payment_mode,
                    payment_use_case="app_booking",
                    booking_type="extra_controller",
                    settlement_status="paid",
                    source_channel="app",
                    base_amount=0.0,
                    meals_amount=0.0,
                    controller_amount=extra_controller_fare_total,
                    waive_off_amount=0.0,
                    app_fee_amount=float(controller_app_fee or 0.0),
                    booking_date=datetime.utcnow().date(),
                    booked_date=book_date,
                    booking_time=datetime.utcnow().time(),
                    reference_id=payment_id if payment_mode == "payment_gateway" else None,
                )
                db.session.add(controller_transaction)
                total_amount_paid += float(extra_controller_fare_total or 0.0)

                vendor_contact = vendor_contact_map.get(controller_vendor.id) if controller_vendor else None
                if vendor_contact and vendor_contact.email:
                    slot_obj = controller_booking.slot or Slot.query.filter_by(id=controller_booking.slot_id).first()
                    slot_time_label = (
                        f"{slot_obj.start_time} - {slot_obj.end_time}" if slot_obj else "N/A"
                    )
                    job = vendor_mail_jobs.get(controller_vendor.id)
                    if not job:
                        job = {
                            "vendor_email": vendor_contact.email,
                            "cafe_name": controller_vendor.cafe_name if controller_vendor else "Gaming Cafe",
                            "booking_date": datetime.utcnow().strftime("%Y-%m-%d"),
                            "booked_for_date": str(book_date),
                            "payment_type": _payment_label(controller_payment_mode),
                            "booking_details": [],
                            "total_amount_paid": 0.0,
                            "total_app_fee": 0.0,
                            "net_total_paid": 0.0,
                        }
                    if job["payment_type"] != _payment_label(controller_payment_mode):
                        job["payment_type"] = "Mixed"
                    job["booking_details"].append({
                        "booking_id": controller_booking.id,
                        "slot_time": slot_time_label,
                        "gamer_name": controller_user.name,
                        "amount_paid": float(extra_controller_fare_total or 0.0),
                        "app_fee_amount": float(controller_app_fee or 0.0),
                    })
                    job["total_amount_paid"] = float(job.get("total_amount_paid") or 0.0) + float(extra_controller_fare_total or 0.0)
                    job["total_app_fee"] = float(job.get("total_app_fee") or 0.0) + float(controller_app_fee or 0.0)
                    job["net_total_paid"] = float(job.get("net_total_paid") or 0.0) + max(float(extra_controller_fare_total or 0.0) - float(controller_app_fee or 0.0), 0.0)
                    vendor_mail_jobs[controller_vendor.id] = job

        if razorpay_payment is not None:
            expected_paise = int((Decimal(str(total_amount_paid)) * Decimal("100")).quantize(Decimal("1")))
            if (
                not gateway_amount_matches(razorpay_payment.get("amount"), expected_paise, lines=len(booking_objects))
                or str(razorpay_payment.get("currency") or "").upper() != "INR"
            ):
                db.session.rollback()
                return jsonify({"message": "Captured payment amount does not match the booking total"}), 400
            gateway_payment_ledger.status = "settled"
        db.session.commit()
        _invalidate_user_bookings_cache(g.auth_user_id)
        _send_booking_mail_async(current_app._get_current_object(), mail_jobs)
        if vendor_mail_jobs:
            _send_vendor_booking_mail_async(
                current_app._get_current_object(),
                list(vendor_mail_jobs.values()),
            )
        
        response = {
            'message': 'Bookings confirmed successfully',
            'confirmed_ids': confirmed_ids,
            'amount_paid': round(float(total_amount_paid or 0.0), 2),
            'squad_enabled': squad_enabled,
            'squad_details': persisted_squad_details if squad_enabled else {},
            'extra_controller_qty': required_extra_controller_qty,
            'extra_controller_fare': round(float(extra_controller_fare_total or 0.0), 2),
        }
        
        # Add pass info to response
        if use_hour_pass and hour_pass_used:
            response.update({
                'pass_used_type': 'hour_based',
                'pass_used_id': pass_used_id,
                'pass_uid': hour_pass_used.pass_uid,
                'pass_name': pass_type_name,
                'hours_deducted': float(total_hours_deducted),
                'remaining_hours': float(hour_pass_used.remaining_hours)
            })
        elif use_pass:
            response.update({
                'pass_used_type': 'date_based',
                'pass_used_id': pass_used_id,
                'pass_type': pass_type_name
            })
        
        return jsonify(response), 200

    except ValueError as e:
        db.session.rollback()
        if str(e)=='Insufficient cafe wallet balance':
            return jsonify(error='insufficient_cafe_wallet',message=str(e)),402
        return jsonify(error=str(e)), 400

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Error confirming booking")
        return jsonify({'error': str(e)}), 500


def voucher_discount_amount(amount, percent):
    """Voucher discount on one booking line, to the paisa (the app never truncates to rupees)."""
    if float(percent or 0) >= 100:
        return float(amount or 0)  # all of it, including any fraction of a paisa
    value = Decimal(str(amount or 0)) * Decimal(str(percent or 0)) / Decimal("100")
    value = min(max(value, Decimal("0")), Decimal(str(amount or 0)))
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def gateway_amount_matches(captured_paise, expected_paise, lines=1):
    """The app builds the order as int(total * 100), which truncates a float total
    such as 66.33 to 6632 paise. Accept that one-paisa shortfall, and never an
    overpayment on a single booking. Each further booking in the checkout is
    rounded to the paisa on its own here but once for the whole bill in the app,
    so it may add one paisa either way."""
    try:
        captured = int(captured_paise or 0)
    except (TypeError, ValueError):
        return False
    spread = max(int(lines or 1), 1) - 1
    return expected_paise - 1 - spread <= captured <= expected_paise + spread


def checkout_expected_paise(unit_prices, extras_per_line, voucher_percent=None, controller_fare=0.0):
    """What confirm_booking expects the gateway to have captured for solo lines
    (no pass): each slot price + its share of food, less the voucher on that line."""
    total = 0.0
    for unit in unit_prices:
        line = float(unit or 0.0) + float(extras_per_line or 0.0)
        if voucher_percent and line > 0:
            line -= voucher_discount_amount(line, voucher_percent)
        total += line
    total += float(controller_fare or 0.0)
    return int((Decimal(str(total)) * Decimal("100")).quantize(Decimal("1")))


def _gateway_pays_desk_rate(captured_paise, quoted_prices, slot_sum_prices, extras_per_line,
                            voucher_percent=None, controller_fare=0.0):
    """True to charge the rate-card prices. False only when the captured amount is
    exactly the old sum of slot prices and not the rate-card total (an app version
    from before the change); any other amount is judged against the rate card."""
    quoted = checkout_expected_paise(quoted_prices, extras_per_line, voucher_percent, controller_fare)
    old = checkout_expected_paise(slot_sum_prices, extras_per_line, voucher_percent, controller_fare)
    lines = len(quoted_prices)
    return gateway_amount_matches(captured_paise, quoted, lines) or not gateway_amount_matches(captured_paise, old, lines)


def _app_offers_paid_for(captured_paise, bookings, book_date, offers, squad, extras_per_line, voucher_code, controller_fare):
    """The app-only offers this payment was made with.

    Normally `offers`, slot by slot. Released app versions ask for a squad price
    without naming the slots, so they pay every slot at the price running at that
    moment; and a price listed just before the offer was created has no discount.
    Both were our quote, so the paid booking is honoured instead of refused.
    """
    game = bookings[0].game
    vendor_id, players, percent = game.vendor_id, 1, 0.0
    if squad.get("enabled"):
        if _requires_multi_console_units(game.game_name or "", vendor_id=vendor_id):
            players = int(squad.get("player_count") or 1)
        if str(squad.get("pricing_mode") or "").strip().lower() == "squad_discount":
            percent = float(squad.get("discount_percent") or 0.0)
    voucher = (
        Voucher.query.filter_by(code=voucher_code, user_id=bookings[0].user_id, is_active=True).first()
        if voucher_code else None
    )
    choices = [offers]
    if squad.get("enabled"):
        choices.append(app_offers.on_every_slot(offers, bookings[0].squad_details))
    choices.append([])
    for choice in choices:
        units = [
            get_effective_price_for_schedule(vendor_id, b.game, book_date, b.slot, choice) * players * (1 - percent / 100.0)
            for b in bookings
        ]
        expected = checkout_expected_paise(
            units, extras_per_line, voucher.discount_percentage if voucher else None, controller_fare)
        if gateway_amount_matches(captured_paise, expected, len(bookings)):
            return choice
    return offers


@booking_blueprint.route('/redeem-voucher', methods=['POST'])
@auth_required_self(decrypt_user=True) 
def redeem_voucher():
    user_id = g.auth_user_id 
    data = request.json
    discount = data.get('discount_percentage')  # expected: 10, 20, 30

    if discount not in [10, 20, 30]:
        return jsonify({"message": "Invalid discount value"}), 400

    required_coins = discount * 1000  # 10% = 10k coins, 20% = 20k, etc.

    user_hash_coin = db.session.query(UserHashCoin).filter_by(user_id=user_id).first()
    if not user_hash_coin or user_hash_coin.hash_coins < required_coins:
        return jsonify({"message": "Not enough Hash Coins"}), 400

    # Deduct coins
    user_hash_coin.hash_coins -= required_coins

    # Generate unique voucher code
    import string
    code = ''.join(random.choices(string.ascii_uppercase + string.digits, k=10))

    voucher = Voucher(
        code=code,
        user_id=user_id,
        discount_percentage=discount,
        is_active=True
    )
    db.session.add(voucher)
    db.session.commit()

    return jsonify({
        "message": f"{discount}% voucher created successfully",
        "voucher_code": code,
        "hash_coins_remaining": user_hash_coin.hash_coins
    }), 200

@booking_blueprint.route('/users/bookings', methods=['GET'])
@auth_required_self(decrypt_user=True) 
def get_user_bookings():
    user_id = g.auth_user_id 
    limit = request.args.get("limit", type=int) or int(current_app.config.get("USER_BOOKINGS_MAX_ITEMS", 120))
    compact_raw = request.args.get("compact")
    compact_requested = (
        str(compact_raw).strip().lower() in {"1", "true", "yes", "y", "on"}
        if compact_raw is not None else None
    )
    source_hint = str(request.headers.get("X-Client-Source") or "").strip().lower()
    # Default to compact payload for latency-sensitive app flows.
    # Full payload is still available with ?compact=false.
    if compact_requested is None:
        use_compact = True
    else:
        use_compact = bool(compact_requested)
    if source_hint in {"app", "flutter", "mobile"}:
        use_compact = True
    cache_key = (
        f"user-bookings|u:{int(user_id)}|q:{request.query_string.decode('utf-8')}"
        f"|compact:{int(use_compact)}"
    )
    cached = _read_cache_get(cache_key)
    if cached is not None:
        return jsonify(cached), 200
    if use_compact:
        payload = BookingService.get_user_bookings_compact(user_id, limit=limit)
    else:
        bookings = BookingService.get_user_bookings(user_id, limit=limit)
        payload = [booking.to_dict() for booking in bookings]
    _read_cache_set(
        cache_key,
        payload,
        int(current_app.config.get("USER_BOOKINGS_CACHE_TTL_SEC", 20)),
    )
    return jsonify(payload), 200

@booking_blueprint.route('/bookings/<int:booking_id>', methods=['DELETE'])
@auth_required_self(decrypt_user=True)
def cancel_booking(booking_id):
    try:
        result = cancel_bookings_with_refund(
            booking_ids=[booking_id],
            repayment_type="none",
            reason="Cancelled by client",
            actor_scope="app",
            actor_user_id=g.auth_user_id,
            enforce_user_ownership=True,
        )
        if result.get("unauthorized_ids"):
            return jsonify({"message": "You can only cancel your own bookings"}), 403
        return jsonify(result)
    except ValueError:
        return jsonify({"message": "Booking not found"}), 404

@booking_blueprint.route('/bookings/direct', methods=['POST'])
@require_vendor_permission("booking.manage")
def direct_booking():
    current_app.logger.info("Direct Booking Triggered")
    data = request.json

    user_id = data.get("user_id")
    game_id = data.get("game_id")
    booked_date = data.get("booked_date")
    selected_slots = data.get("selected_slots", [])
    console_type = data.get("console_type")
    system_number = data.get("system_number")
    payment_method = data.get("payment_method")
    if str(payment_method or '').lower() not in {'cash', 'card', 'upi', 'pay_at_cafe'}:
        return jsonify(message='Use the verified checkout for wallet, pass or gateway payments'), 400
    from services.payment_methods import require_method
    try:
        require_method(g.vendor_id, 'pay_at_cafe')
    except ValueError as error:
        return jsonify(message=str(error)), 403
    from services.cash_shift_guard import cash_shift_block
    blocked = cash_shift_block(g.vendor_id, payment_method)
    if blocked:
        return blocked

    payment_status = data.get("payment_status")
    total_amount = data.get("total_amount")
    additional_request = data.get("additional_request")
    user = db.session.query(User).filter(User.id == user_id).first()
    user_name = user.name

    if not user_id or not game_id or not booked_date or not selected_slots:
        return jsonify({"message": "user_id, game_id, booked_date, and selected_slots are required"}), 400

    booked_date_obj = _coerce_date_value(booked_date)
    if not booked_date_obj:
        return jsonify({"message": "Invalid booked_date format. Use YYYY-MM-DD or YYYYMMDD."}), 400

    try:
        socketio = current_app.extensions['socketio']
        available_game = db.session.query(AvailableGame).filter(AvailableGame.id == game_id).first()

        if not available_game:
            return jsonify({"message": "Game not found"}), 404

        vendor_id = available_game.vendor_id
        if int(vendor_id) != int(g.vendor_id):
            return jsonify(message="Game does not belong to this cafe"), 403

        # ✅ Fetch all required slots
        slot_entries = db.session.execute(
            text(f"""
                SELECT slot_id, available_slot, is_available
                FROM VENDOR_{vendor_id}_SLOT
                WHERE slot_id IN (SELECT id FROM slots WHERE gaming_type_id=:game_id AND start_time IN :selected_slots)
                AND date = :booked_date AND vendor_id=:vendor_id
                ORDER BY date,slot_id FOR UPDATE
            """),
            {"selected_slots": tuple(selected_slots), "booked_date": booked_date_obj, "game_id":game_id, "vendor_id":vendor_id}
        ).fetchall()

        # ✅ Check if all slots are available
        if len(slot_entries) != len(selected_slots):
            return jsonify({"message": "One or more slots are invalid or unavailable"}), 400

        for slot in slot_entries:
            if slot[1] <= 0 or not slot[2]:
                return jsonify({"message": f"Slot {slot[0]} is fully booked"}), 400

        # ✅ Begin transaction to book all slots
        bookings = []
        for slot in slot_entries:
            slot_id = slot[0]

            booking = Booking(
                slot_id=slot_id,
                game_id=game_id,
                user_id=user_id,
                status="confirmed"
            )
            db.session.add(booking)
            bookings.append(booking)

            from services.slot_capacity import reserve_slot
            reserve_slot(db.session, vendor_id, slot_id, booked_date_obj)
            booking.squad_details = {'slot_units':1, 'booked_date':booked_date_obj.isoformat()}

        db.session.flush()  # IDs are needed; commit only with financial/dashboard rows.

        # ✅ Store individual transaction details for each booking
        slot_lookup = {
            int(slot.id): slot
            for slot in db.session.query(Slot).filter(Slot.id.in_([b.slot_id for b in bookings])).all()
        }
        event_payloads = []
        inserted_rows = 0
        total_amount_paid = 0.0
        for booking in bookings:
            slot_obj = slot_lookup.get(int(booking.slot_id))
            unit_price = float(get_effective_price_for_schedule(vendor_id, available_game, booked_date_obj, slot_obj) or 0.0)
            app_fee_amount = resolve_app_fee_amount(unit_price, data, source_channel="dashboard")
            transaction = Transaction(
                booking_id=booking.id,  # Linking each booking
                vendor_id=vendor_id,
                user_id=user_id,
                booked_date=booked_date_obj,
                booking_time=datetime.utcnow().time(),
                user_name=user_name,
                original_amount=unit_price,
                amount=unit_price,
                discounted_amount=0,
                mode_of_payment=payment_method,
                payment_use_case=normalize_payment_use_case(payment_method, "dashboard"),
                booking_type="direct",
                settlement_status="pending" if payment_status != "paid" else "completed",
                base_amount=unit_price,
                meals_amount=0.0,
                controller_amount=0.0,
                waive_off_amount=0.0,
                app_fee_amount=float(app_fee_amount or 0.0),
            )
            db.session.add(transaction)
            db.session.flush()
            total_amount_paid += float(unit_price or 0.0)

            # Insert into vendor dashboard table so it appears in Upcoming
            try:
                slot_obj = slot_lookup.get(int(booking.slot_id))
                dashboard_table = f"VENDOR_{vendor_id}_DASHBOARD"
                book_status = "upcoming"
                db.session.execute(text(f"""
                    INSERT INTO {dashboard_table}
                    (username, user_id, start_time, end_time, date, book_id, game_id, game_name, console_id, book_status)
                    VALUES (:username, :user_id, :start_time, :end_time, :date, :book_id, :game_id, :game_name, :console_id, :book_status)
                """), {
                    "username": user_name,
                    "user_id": user_id,
                    "start_time": slot_obj.start_time if slot_obj else None,
                    "end_time": slot_obj.end_time if slot_obj else None,
                    "date": booked_date_obj,
                    "book_id": booking.id,
                    "game_id": booking.game_id,
                    "game_name": available_game.game_name,
                    "console_id": -1,
                    "book_status": book_status
                })
                inserted_rows += 1
            except Exception:
                raise  # Capacity, payment and dashboard assignment roll back together.

            # Prepare websocket payload (emit after commit)
            try:
                slot_obj = slot_lookup.get(int(booking.slot_id))
                event_payloads.append(
                    build_booking_event_payload(
                        vendor_id=vendor_id,
                        booking_id=booking.id,
                        slot_id=booking.slot_id,
                        user_id=user_id,
                        username=user_name,
                        game_id=booking.game_id,
                        game_name=available_game.game_name,
                        date_value=booked_date_obj,
                        slot_price=unit_price,
                        start_time=slot_obj.start_time if slot_obj else None,
                        end_time=slot_obj.end_time if slot_obj else None,
                        console_id=None,
                        status="confirmed",
                        booking_status="upcoming",
                        squad_details=booking.squad_details or {}
                    )
                )
            except Exception as payload_err:
                current_app.logger.warning(
                    "Direct booking event payload failed booking_id=%s err=%s",
                    booking.id,
                    payload_err
                )

        db.session.commit()  # ✅ Commit transactions + dashboard inserts
        current_app.logger.info(
            "Direct booking committed vendor_id=%s bookings=%s dashboard_inserts=%s",
            vendor_id,
            [b.id for b in bookings],
            inserted_rows
        )
        _log_pricing_event(
            "direct_booking_totals",
            vendor_id=vendor_id,
            booked_date=booked_date_obj,
            booking_count=len(bookings),
            total_paid=round(float(total_amount_paid or 0.0), 2),
            payment_method=payment_method,
        )

        # ✅ Emit socket event
        from utils.realtime import emit_vendor_event
        for booking in bookings:
            emit_vendor_event(socketio, 'slot_booked', {
                'slot_id': booking.slot_id,
                'booking_id': booking.id,
                'status': 'booked'
            }, vendor_id)
        # ✅ Emit booking events for dashboard upcoming updates
        for payload in event_payloads:
            try:
                emit_booking_event(socketio, event="booking", data=payload, vendor_id=vendor_id)
                socketio.emit("booking_admin", sanitize_realtime_payload(payload), to="dashboard_admin")
            except Exception as emit_err:
                current_app.logger.warning(
                    "Direct booking emit failed booking_id=%s err=%s",
                    payload.get("booking_id") if isinstance(payload, dict) else None,
                    emit_err
                )

        return jsonify({
            "message": "Direct booking confirmed successfully",
            "bookings": [{"booking_id": b.id, "slot_id": b.slot_id} for b in bookings],
            "transaction_id": transaction.id
        }), 200

    except ValueError as error:
        db.session.rollback()
        return jsonify(message=str(error)), 409

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Failed to process direct booking: {str(e)}")
        return jsonify({"message": "Failed to process direct booking", "error": str(e)}), 500

@booking_blueprint.route('/bookings/reject', methods=['POST'])
@require_vendor_permission("booking.manage")
def reject_booking():
    """Use the same locked refund and slot-release path as cancellation."""
    body = request.get_json(silent=True) or {}
    try:
        result = cancel_bookings_with_refund([body.get('booking_id')],
            repayment_type=body.get('repayment_type'), reason=body.get('rejection_reason'),
            actor_scope='dashboard', apply_cancellation_fee=False)
        return jsonify(result), 200
    except ValueError as error:
        if getattr(error, "code", None) == "shift_required":  # cash refund with no open shift
            db.session.rollback()
            return jsonify(success=False, code="shift_required", error=str(error), message=str(error)), 409
        db.session.rollback()
        return jsonify(message=str(error)), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Failed to reject booking')
        return jsonify(message='Unable to reject booking'), 500


@booking_blueprint.route('/vendor/<int:vendor_id>/upcoming/<int:booking_id>/slot', methods=['GET', 'PUT'])
@require_vendor_permission("booking.manage")
def manage_upcoming_slot(vendor_id, booking_id):
    try:
        if request.method == 'PUT':
            from services.upcoming_slots import move_slot
            data = request.get_json(silent=True) or {}
            target_date = datetime.strptime(str(data.get('date') or ''), '%Y-%m-%d').date()
            move_slot(db.session, vendor_id, booking_id, int(data.get('slot_id')), target_date,
                      datetime.now(IST).replace(tzinfo=None))
            db.session.commit()
        row = db.session.execute(text("""
            SELECT b.id AS booking_id, b.slot_id, b.game_id, b.status,
                   s.start_time, s.end_time, MIN(t.booked_date) AS date
            FROM bookings b JOIN available_games g ON g.id=b.game_id
            JOIN slots s ON s.id=b.slot_id JOIN transactions t ON t.booking_id=b.id
            WHERE b.id=:id AND g.vendor_id=:vendor
            GROUP BY b.id, s.start_time, s.end_time
        """), {'id': booking_id, 'vendor': vendor_id}).mappings().first()
        if not row:
            return jsonify(message='Booking not found'), 404
        result = dict(row)
        for key in ('date', 'start_time', 'end_time'):
            result[key] = result[key].isoformat() if result[key] else None
        return jsonify(success=True, slot=result)
    except (ValueError, TypeError) as exc:
        db.session.rollback()
        return jsonify(message=str(exc)), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Upcoming slot edit failed')
        return jsonify(message='Could not update this slot. Refresh booking details before retrying.'), 500


@booking_blueprint.route('/update_booking/<int:booking_id>', methods=['PUT'])
@require_vendor_permission("booking.manage")
def update_booking(booking_id):
    """Legacy editor uses the same atomic move as the upcoming-slot editor."""
    try:
        data = request.get_json(silent=True) or {}
        booking = Booking.query.filter_by(id=booking_id).with_for_update().first()
        game = AvailableGame.query.filter_by(id=booking.game_id).first() if booking else None
        if not game or int(game.vendor_id) != int(g.vendor_id):
            return jsonify(message='Booking not found'), 404
        user = User.query.filter_by(id=booking.user_id).first()
        if not user:
            return jsonify(message='User not found'), 404
        if 'selected_slots' in data:
            selected = data['selected_slots']
            if not isinstance(selected, list) or len(selected) != 1:
                raise ValueError('Edit one booking slot at a time. Add bookings to reserve additional slots.')
            start_time = datetime.strptime(str(selected[0]), '%H:%M').time()
            target = Slot.query.filter(Slot.gaming_type_id == game.id, Slot.start_time == start_time).all()
            if len(target) != 1:
                raise ValueError('Choose an unambiguous slot using the upcoming slot editor.')
            booked_date = resolve_booking_booked_date(booking)
            if not booked_date:
                raise ValueError('Booking date is missing.')
            from services.upcoming_slots import move_slot
            move_slot(db.session,game.vendor_id,booking.id,target[0].id,booked_date,
                      datetime.now(IST).replace(tzinfo=None))
        if 'customer' in data:
            customer = data['customer']
            if not isinstance(customer, dict):
                raise ValueError('customer must be an object')
            user.name = customer.get('name',user.name)
            contact = ContactInfo.query.filter_by(parent_id=user.id,parent_type='user').order_by(ContactInfo.id.desc()).first()
            if contact:
                contact.email = customer.get('email',contact.email)
                contact.phone = customer.get('phone',contact.phone)
        db.session.commit()
        return jsonify(message='Booking updated successfully'), 200
    except (ValueError, TypeError) as error:
        db.session.rollback()
        return jsonify(message=str(error)), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Booking update failed')
        return jsonify(message='Could not update booking. Refresh and retry.'), 500

@booking_blueprint.route('/vendor/<int:vendor_id>/bookings', methods=['GET'])
def get_vendor_bookings(vendor_id):
    try:
        # Query bookings for the given vendor
        bookings = (db.session.query(Booking)
                    .join(Slot, Slot.id == Booking.slot_id)
                    .join(AvailableGame, AvailableGame.id == Booking.game_id)
                    .join(Console, Console.id == AvailableGame.console_id)  # assuming AvailableGame has console_id
                    .join(User, User.id == Booking.user_id)
                    .join(ContactInfo, ContactInfo.parent_id == User.id)
                    .filter(AvailableGame.vendor_id == vendor_id)
                    .all())
        
        # Prepare response data
        booking_list = []
        for booking in bookings:
            slot_time = f"{booking.slot.start_time.strftime('%H:%M')} - {booking.slot.end_time.strftime('%H:%M')}"
            system_model_number = booking.game.console.model_number if booking.game.console else None
            user_contact = booking.user.contact_info.phone if booking.user.contact_info else None
            user_email = booking.user.contact_info.email if booking.user.contact_info else None
            booking_list.append({
                "booking_id": booking.id,
                "slot_date": booking.slot.start_time.strftime('%Y-%m-%d'),
                "slot_time": slot_time,
                "system_model_number": system_model_number,
                "user_name": booking.user.name,
                "user_email": user_email,
                "user_contact": user_contact,
                "status": booking.status,
                "booking_type": "hash"  # Assuming a static value for booking type
            })
        
        # Return response as JSON
        return jsonify({"bookings": booking_list}), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@booking_blueprint.route('/newBooking/vendor/<int:vendor_id>', methods=['POST'])
@require_vendor_permission("booking.manage")
def new_booking(vendor_id, payload=None):
    """
    Creates a new booking for the given vendor with optional extra services/meals
    Supports both regular and private booking modes via toggle.
    payload: server-built body (the extend endpoint); otherwise the request JSON.
    """
    started_at = time.perf_counter()
    try:
        current_app.logger.info("New Booking Triggered")
        data = payload if isinstance(payload, dict) else (request.get_json(silent=True) or {})

        console_type = data.get("consoleType")
        name = str(data.get("name") or "").strip()
        email = str(data.get("email") or "").strip().lower()
        phone = str(data.get("phone") or "").strip()
        booked_date = data.get("bookedDate")
        slot_ids, invalid_slot_ids = _normalize_slot_ids(data.get("slotId"))
        slot_ids = sorted(slot_ids)  # Shared lock order for multi-slot desk requests.
        payment_type = str(data.get("paymentType") or "").strip()
        desk_mode = payment_type.lower().replace(' ', '_')
        collect_after_session = desk_mode in {"pay_at_cafe", "pay_in_cafe"}
        if collect_after_session:
            payment_type = "pay_at_cafe"
        if desk_mode not in {'cash', 'card', 'upi', 'pay_at_cafe', 'pay_in_cafe', 'pass', 'monthly_credit', 'cafe_wallet'}:
            return jsonify(message='Unsupported desk payment method. Use verified app checkout for wallets or gateway.'), 400
        from services.cash_shift_guard import cash_shift_block
        # Paid now in more than one way: [{mode, amount}] with a desk paymentType. A squad
        # may add who paid each amount: {player: position, name}.
        from services import desk_payments, player_payments
        try:
            payment_parts = desk_payments.parse_parts(data.get("payments"))
            player_shares = player_payments.parse(data.get("payments"))
        except desk_payments.PaymentError as exc:
            return jsonify(success=False, message=exc.message), exc.status
        if payment_parts and desk_mode not in payment_parts:
            return jsonify(success=False, message="Enter how much was paid each way."), 400
        blocked = cash_shift_block(vendor_id, "cash" if payment_parts and "cash" in payment_parts else desk_mode)
        if blocked:
            return blocked
        from services.payment_methods import require_method
        if desk_mode in {'cash', 'card', 'upi', 'pay_at_cafe', 'pay_in_cafe'}:
            require_method(vendor_id, 'pay_at_cafe')
        elif desk_mode == 'cafe_wallet':
            # Gamer credit kept at this cafe (e.g. unused time returned on early release).
            require_method(vendor_id, 'cafe_wallet')
        elif desk_mode in {'wallet', 'hash_wallet'}:
            require_method(vendor_id, 'hash_wallet')

        console_id = data.get("consoleId")
        is_rapid_booking = data.get("isRapidBooking")
        booking_type = data.get("bookingType") or "direct"
        user_id = data.get("userId")
        # Family of the owner or staff: they play, that employee pays. An extension stays theirs.
        from services import staff_family as staff_family_service
        staff_family = None
        try:
            if data.get("staffFamilyMemberId") is not None:
                staff_family = staff_family_service.for_member(vendor_id, data["staffFamilyMemberId"])
            elif data.get("extendsBookingId"):
                previous = staff_family_service.for_booking(vendor_id, data["extendsBookingId"])
                # Only when the same person keeps playing, not a new customer on that station.
                if previous and (int(user_id) == previous["user_id"] if user_id else name == previous["member_name"]):
                    staff_family = previous
        except staff_family_service.StaffFamilyError as error:
            db.session.rollback()
            return jsonify(success=False, message=str(error)), error.status
        if staff_family:
            user_id, name, phone, email = staff_family["user_id"], staff_family["member_name"], "", ""
        # Only a discount staff typed. The server never adds a time-based waive-off
        # (a session's price covers exactly its own minutes), and it cannot be negative.
        waive_off_total = max(0.0, float(data.get("waiveOffAmount", 0.0) or 0.0))
        # Station now or at start: assignLater books the device type (slot units)
        # without a station; staff pick a free one when the session starts.
        assign_later = data.get("assignLater") is True
        extra_controller_fare = 0.0  # Always calculated from server pricing.
        try:
            raw_controller_qty = data.get("extraControllerQty", 0)
            extra_controller_qty = int(raw_controller_qty)
            if isinstance(raw_controller_qty, bool) or str(raw_controller_qty) != str(extra_controller_qty):
                raise ValueError("Controller quantity must be a whole number")
        except (TypeError, ValueError):
            return jsonify({"message": "extraControllerQty must be a valid integer"}), 400
        selected_meals = data.get("selectedMeals", [])
        squad_payload = data.get("squadDetails") or {}

        # Flex start ("any minute"): opt-in via timingMode. The server derives the
        # overlapped slots; the base slot keeps slot_id/bookedDate for old readers.
        flex_plan = None
        flex_settings = None
        flex_occurrences = []
        flex_previous = None
        flex_starts_now = False  # Live at once, though its window may open on the next full minute.
        if str(data.get("timingMode") or "").strip().lower() == "flex":
            from controllers.flex_booking_controller import parse_request as flex_parse, previous_flex_booking, extension_grace, starts_now
            from services import flex_booking
            flex_settings, flex_game, flex_start, flex_minutes = flex_parse(vendor_id, data)
            flex_starts_now = starts_now(data)
            if desk_mode == 'pass':
                raise FlexError("Pass checkout uses slot times. Choose slot times for pass customers.", 400, "pass_not_supported")
            if data.get("extendsBookingId"):
                flex_previous = previous_flex_booking(vendor_id, data["extendsBookingId"], flex_start)
            flex_plan, flex_occurrences = flex_booking.plan_window(
                vendor_id, flex_game.id, flex_start, flex_minutes, flex_settings,
                past_grace=extension_grace(flex_previous))
            booked_date = flex_plan.base.day.isoformat()
            slot_ids, invalid_slot_ids = [flex_plan.base.slot_id], []
            console_type = console_type or flex_game.game_name

        booked_date_obj = _coerce_date_value(booked_date)
        if not booked_date_obj:
            return jsonify({"message": "Invalid bookedDate format. Use YYYY-MM-DD or YYYYMMDD."}), 400
        booked_date_str = booked_date_obj.strftime("%Y-%m-%d")

        if invalid_slot_ids:
            return jsonify({
                "success": False,
                "message": "slotId contains invalid values",
                "invalid_slot_ids": invalid_slot_ids,
            }), 400
        if not slot_ids:
            return jsonify({"success": False, "message": "At least one valid slotId is required"}), 400

        field_config = _load_vendor_booking_field_config(vendor_id)
        phone_visible = bool(field_config.get("phone", {}).get("visible", True))
        email_visible = bool(field_config.get("email", {}).get("visible", True))
        phone_required = bool(field_config.get("phone", {}).get("required", True))
        email_required = bool(field_config.get("email", {}).get("required", False))
        if staff_family:
            phone_required = email_required = False  # the employee is the contact

        if not phone_visible:
            phone = ""
        if not email_visible:
            email = ""
        
        # ✅ NEW: Get booking mode from frontend
        booking_mode = data.get("bookingMode", "regular")

        # ✅ Validate booking mode
        if booking_mode not in ['regular', 'private']:
            current_app.logger.warning(f"Invalid booking_mode '{booking_mode}', defaulting to 'regular'")
            booking_mode = 'regular'

        # Normalize squad payload (frontend sends this for squad bookings).
        if not isinstance(squad_payload, dict):
            return jsonify({"message": "squadDetails must be an object"}), 400

        squad_enabled = bool(squad_payload.get("enabled", False))
        try:
            squad_player_count = int(squad_payload.get("playerCount", 1) or 1)
        except (TypeError, ValueError):
            return jsonify({"message": "squadDetails.playerCount must be a valid integer"}), 400
        try:
            suggested_extra_controller_qty = int(
                squad_payload.get("suggestedExtraControllerQty", 0) or 0
            )
        except (TypeError, ValueError):
            return jsonify({"message": "squadDetails.suggestedExtraControllerQty must be a valid integer"}), 400

        raw_members = squad_payload.get("members", [])
        if raw_members is None:
            raw_members = []
        if not isinstance(raw_members, list):
            return jsonify({"message": "squadDetails.members must be an array"}), 400

        normalized_squad_members = []
        for member in raw_members[:20]:
            if not isinstance(member, dict):
                continue
            member_name = str(member.get("name", "")).strip()
            member_phone = str(member.get("phone", "")).strip()
            if not member_name and not member_phone:
                continue
            if not member_name:
                return jsonify({
                    "message": "Each squad member must include a name"
                }), 400
            normalized_squad_members.append({
                "name": member_name[:120],
                "phone": member_phone[:32],
            })

        normalized_squad_details = {
            "enabled": squad_enabled,
            "player_count": max(squad_player_count, 1),
            "suggested_extra_controller_qty": max(suggested_extra_controller_qty, 0),
            "members": normalized_squad_members,
        }
        is_pay_at_cafe = str(payment_type or "").strip().lower() == "cash"
        if is_pay_at_cafe and squad_enabled and not normalized_squad_details.get("batch_id"):
            normalized_squad_details["batch_id"] = str(uuid.uuid4())

        # ✅ Log received data with booking mode
        current_app.logger.info(
            f"📋 Booking Request: vendor={vendor_id}, mode={booking_mode}, "
            f"console={console_type}, slots={len(slot_ids) if slot_ids else 0}, payment={payment_type}"
        )

        # Validate required fields
        if not all([name, booked_date_obj, slot_ids, payment_type]):
            return jsonify({"message": "Missing required fields"}), 400
        if phone_required and not phone:
            return jsonify({"message": "Phone number is required"}), 400
        if email_required and not email:
            return jsonify({"message": "Email is required"}), 400

        # ✅ Validate console type
        if not console_type:
            return jsonify({"message": "Console type is required"}), 400

        # Resolve game with compatibility mapping (legacy types + new catalog slugs).
        available_game = _resolve_available_game_for_vendor(
            vendor_id=vendor_id,
            console_type=console_type,
            console_id=console_id,
        )
        if available_game:
            current_app.logger.info(
                "✅ Matched game via catalog resolver: game_id=%s game_name=%s",
                available_game.id,
                available_game.game_name,
            )

        if not available_game:
            current_app.logger.error(f"❌ No games found for vendor {vendor_id}")
            return jsonify({"message": "Game not found for this vendor"}), 404

        # Slot IDs are source-of-truth for selected console/game in booking grid.
        # Validate that all requested slots belong to this vendor and one game type.
        requested_slot_rows = (
            db.session.query(Slot.id, Slot.gaming_type_id)
            .join(AvailableGame, AvailableGame.id == Slot.gaming_type_id)
            .filter(
                Slot.id.in_(slot_ids),
                AvailableGame.vendor_id == int(vendor_id),
            )
            .all()
        )
        slot_game_by_id = {int(row[0]): int(row[1]) for row in requested_slot_rows}
        missing_slot_ids = [sid for sid in slot_ids if sid not in slot_game_by_id]
        if missing_slot_ids:
            return jsonify({
                "success": False,
                "message": "One or more selected slots are invalid for this vendor",
                "invalid_slot_ids": missing_slot_ids,
            }), 400

        unique_game_ids = sorted({gid for gid in slot_game_by_id.values()})
        if len(unique_game_ids) > 1:
            return jsonify({
                "success": False,
                "message": "Selected slots must belong to the same console/game type",
                "slot_game_ids": unique_game_ids,
            }), 400

        slot_scoped_game_id = int(unique_game_ids[0])
        if int(available_game.id) != slot_scoped_game_id:
            scoped_game = (
                db.session.query(AvailableGame)
                .filter_by(id=slot_scoped_game_id, vendor_id=int(vendor_id))
                .first()
            )
            if scoped_game:
                current_app.logger.info(
                    "Overriding matched game from %s to %s based on selected slot_ids=%s",
                    available_game.id,
                    scoped_game.id,
                    slot_ids,
                )
                available_game = scoped_game

        extra_controller_fare = 0.0
        if not 0 <= extra_controller_qty <= 64:
            return jsonify({"message": "extraControllerQty must be between 0 and 64"}), 400
        # Session length for "per hour" controller charging (flex window, else the booked slots).
        if flex_plan:
            session_minutes = int((flex_plan.end - flex_plan.start).total_seconds() // 60)
        else:
            session_minutes = sum(calculate_slot_minutes(s) for s in Slot.query.filter(Slot.id.in_(slot_ids)).all()) or None

        controllers_included = False
        selected_desk_card = None
        if data.get("deskProfile"):
            from controllers.desk_operations import get_desk_card
            selected_desk_card = get_desk_card(vendor_id, available_game.id, data["deskProfile"])
            if data.get("deskRevision") is not None and data["deskRevision"] != selected_desk_card["revision"]:
                raise ValueError("The rate changed. Refresh and review the new price.")
            controllers_included = selected_desk_card["definition"]["controllers_included"]
        if controllers_included or not is_controller_pricing_supported(available_game.game_name, vendor_id=vendor_id):
            # PC/VR and other unsupported console types should never carry controller surcharge.
            extra_controller_qty = 0
            extra_controller_fare = 0.0
        elif extra_controller_qty > 0:
            computed_controller_fare = calculate_extra_controller_fare(
                vendor_id=vendor_id,
                available_game_id=available_game.id,
                quantity=extra_controller_qty,
                minutes=session_minutes,
            )

            if computed_controller_fare is not None:
                extra_controller_fare = computed_controller_fare
            else:
                return jsonify({
                    "message": "Controller pricing is not configured for this console type. "
                               "Configure it in Console Pricing before booking."
                }), 400

        # ✅ LOG the final selected game with booking mode
        current_app.logger.info(
            f"🎮 FINAL SELECTED GAME: ID={available_game.id}, Name='{available_game.game_name}', "
            f"Price={available_game.single_slot_price}, Requested_Type={console_type}, Mode={booking_mode}"
        )

        vendor_squad_policy = _load_squad_pricing_policy(vendor_id) if squad_enabled else {}

        # Validate squad size against console policy:
        # - PC: squad discount rule-engine
        # - PS/Xbox: squad supported via controller-pricing only
        # - VR: squad not supported
        if squad_enabled:
            console_name = available_game.game_name or ""
            console_group = _resolve_console_group(console_name, vendor_id=vendor_id)
            max_players = _max_players_for_console(console_name, policy=vendor_squad_policy, vendor_id=vendor_id)
            pricing_mode = _resolve_squad_pricing_mode(console_name, vendor_id=vendor_id)
            capabilities = _resolve_console_capabilities(console_name, vendor_id=vendor_id)

            if not bool(capabilities.get("supports_multiplayer")):
                return jsonify({
                    "message": f"Squad booking is not supported for {console_name}"
                }), 400
            if normalized_squad_details["player_count"] < 2:
                return jsonify({"message": "Squad booking requires at least 2 players"}), 400
            if normalized_squad_details["player_count"] > max_players:
                return jsonify({
                    "message": f"Squad player count cannot exceed {max_players} for this console type"
                }), 400

            discount_pct = _resolve_squad_discount_percent(
                console_name,
                normalized_squad_details["player_count"],
                policy=vendor_squad_policy,
                vendor_id=vendor_id,
            )
            normalized_squad_details["console_group"] = console_group
            normalized_squad_details["max_players_for_console"] = max_players
            normalized_squad_details["pricing_mode"] = pricing_mode
            normalized_squad_details["discount_percent"] = discount_pct

            # For PS/Xbox squad sessions, pricing is controller-driven; ensure controller qty matches players.
            if pricing_mode == "controller_pricing" and not controllers_included:
                required_extra_controller_qty = max(0, int(normalized_squad_details["player_count"]) - 1)
                if required_extra_controller_qty > extra_controller_qty:
                    extra_controller_qty = required_extra_controller_qty

        # Recompute controller surcharge after squad normalization.
        if payload is not None and payload.get("carriedControllerFare") is not None:
            # Server-built extension: the group's controllers are already paid for the time booked
            # so far, so only what the added time costs is charged.
            extra_controller_fare = float(payload["carriedControllerFare"])
        elif is_controller_pricing_supported(available_game.game_name, vendor_id=vendor_id) and extra_controller_qty > 0:
            computed_controller_fare = calculate_extra_controller_fare(
                vendor_id=vendor_id,
                available_game_id=available_game.id,
                quantity=extra_controller_qty,
                minutes=session_minutes,
            )
            if computed_controller_fare is not None:
                extra_controller_fare = computed_controller_fare
            else:
                raise ValueError("Configure controller pricing before booking this squad")

        slot_units_required = (
            int(normalized_squad_details.get("player_count", 1))
            if squad_enabled and _requires_multi_console_units(available_game.game_name or "", vendor_id=vendor_id)
            else 1
        )
        slot_units_required = max(slot_units_required, 1)

        # Self-heal missing per-date rows before booking attempts.
        try:
            _ensure_vendor_slot_rows_for_date(
                vendor_id=vendor_id,
                game_id=available_game.id,
                booked_date_obj=booked_date_obj,
                slot_ids=slot_ids,
            )
        except Exception as ensure_err:
            current_app.logger.warning(
                "Failed to self-heal vendor slot rows vendor_id=%s game_id=%s date=%s err=%s",
                vendor_id,
                available_game.id,
                booked_date_obj,
                ensure_err,
            )

        # Validate and calculate extra services cost
        total_meals_cost = 0
        meal_details = []
        
        if selected_meals:
            current_app.logger.info(f"Processing {len(selected_meals)} selected meals")
            
            for meal in selected_meals:
                menu_item_id = meal.get('menu_item_id')
                try:
                    quantity = int(meal.get('quantity', 1) or 1)
                except (TypeError, ValueError):
                    return jsonify({"success": False, "message": "Invalid meal quantity"}), 400
                
                if not menu_item_id or quantity <= 0:
                    return jsonify({"message": "Invalid meal data provided"}), 400
                
                # Validate menu item
                menu_item = db.session.query(ExtraServiceMenu).join(
                    ExtraServiceCategory
                ).filter(
                    ExtraServiceMenu.id == menu_item_id,
                    ExtraServiceCategory.vendor_id == vendor_id,
                    ExtraServiceMenu.is_active == True,
                    ExtraServiceCategory.is_active == True
                ).first()
                
                if not menu_item:
                    return jsonify({
                        "message": f"Invalid or inactive menu item {menu_item_id} for this vendor"
                    }), 400

                stock_ok, stock_error = _ensure_menu_stock_available(menu_item, quantity)
                if not stock_ok:
                    return jsonify({"message": stock_error}), 400
                
                item_total = menu_item.price * quantity
                total_meals_cost += item_total
                
                meal_details.append({
                    'menu_item': menu_item,
                    'quantity': quantity,
                    'unit_price': menu_item.price,
                    'total_price': item_total
                })
                
                current_app.logger.info(f"Added meal: {menu_item.name} x {quantity} = ₹{item_total}")

        # Find or create user
        user = None
        if user_id:
            user = User.query.filter_by(id=user_id).first()
        else:
            contact_filters = []
            if email:
                contact_filters.append(func.lower(ContactInfo.email) == email.lower())
            if phone:
                contact_filters.append(ContactInfo.phone == phone)
            if contact_filters:
                existing_contact = (
                    ContactInfo.query
                    .filter(ContactInfo.parent_type == "user")
                    .filter(or_(*contact_filters))
                    .order_by(ContactInfo.id.desc())
                    .first()
                )
                if existing_contact and existing_contact.parent_id:
                    user = User.query.filter_by(id=existing_contact.parent_id).first()
            else:
                # Only a name: the same walk-in as last time, not a new gamer per booking.
                from services.walkin_gamers import find_walkin
                walkin_id = find_walkin(db.session, vendor_id, name)
                user = db.session.get(User, walkin_id) if walkin_id else None

        if not user:
            # Name-only walk-ins get NULL phone/email (never a made-up number).
            stored_phone, stored_email = storable_contact(phone, email)

            user = User(
                fid=generate_fid(),
                avatar_path="Not defined",
                name=name,
                game_username=name.lower().replace(" ", "_") + str(random.randint(1000, 9999)),
                parent_type="user"

            )
            contact_info = ContactInfo(
                phone=stored_phone,
                email=stored_email,
                parent_type="user"
            )
            user.contact_info = contact_info
            db.session.add(user)
            db.session.flush()
            current_app.logger.info(f"Created new user: {name}")
        elif not getattr(user, "contact_info", None):
            stored_phone, stored_email = storable_contact(phone, email)
            user.contact_info = ContactInfo(
                phone=stored_phone,
                email=stored_email,
                parent_type="user"
            )
            db.session.add(user.contact_info)

        squad_member_bindings = []
        if squad_enabled:
            squad_member_bindings.append({
                "member_user_id": int(user.id),
                "member_position": 1,
                "is_captain": True,
                "name_snapshot": str(name or "").strip()[:255] or "Captain",
                "phone_snapshot": str(phone or "").strip()[:50],
            })

            phone_binding_cache = {}
            for idx, member in enumerate(normalized_squad_members, start=2):
                member_phone = str(member.get("phone", "")).strip()[:50]
                member_name = str(member.get("name", "")).strip()[:255]
                resolved_user_id = None
                if member_phone:
                    if member_phone in phone_binding_cache:
                        resolved_user_id = phone_binding_cache[member_phone]
                    else:
                        resolved_user_id = _resolve_or_create_squad_member_user(member_name, member_phone)
                        phone_binding_cache[member_phone] = resolved_user_id

                squad_member_bindings.append({
                    "member_user_id": resolved_user_id,
                    "member_position": idx,
                    "is_captain": False,
                    "name_snapshot": member_name,
                    "phone_snapshot": member_phone,
                })
            normalized_squad_details["member_user_ids"] = [
                int(b["member_user_id"])
                for b in squad_member_bindings
                if b.get("member_user_id")
            ]

        # Get socketio instance
        from services.booking_realtime import DeferredBookingRealtime
        realtime = current_app.extensions.get('socketio')
        socketio = DeferredBookingRealtime(realtime) if realtime else None

        flex_console_ids = []
        if flex_plan:
            # Lock every overlapped dated slot (date, slot_id order), then the stations.
            flex_booking.lock_consumed(vendor_id, flex_plan.consumed, slot_units_required)
            if not data.get("deskProfile"):
                requested_consoles = data.get("flexConsoleIds")
                if not requested_consoles and flex_previous and int(flex_previous.get("console_id") or -1) > 0:
                    requested_consoles = [int(flex_previous["console_id"])]
                if not requested_consoles and is_rapid_booking and console_id not in (None, ""):
                    requested_consoles = [int(console_id)]
                flex_now = datetime.now(IST).replace(tzinfo=None)
                if assign_later and not requested_consoles and not flex_previous and not flex_starts_now and flex_plan.start > flex_now:
                    flex_booking.check_capacity(vendor_id, available_game.id, flex_plan, slot_units_required)
                else:
                    flex_console_ids, _ = flex_booking.pick_consoles(
                        vendor_id, available_game.id, flex_plan, slot_units_required, requested_consoles,
                        exclude_booking_ids=(flex_previous.get("chain") or [flex_previous["book_id"]]) if flex_previous else ())

        # ✅ MODIFIED: Use BookingService.create_booking with booking_mode
        bookings = []
        failed_slots = []
        failed_slot_details = []
        
        for slot_id in slot_ids:
            try:
                with db.session.begin_nested():
                    precheck_error = None if flex_plan else _precheck_slot_booking_eligibility(
                        vendor_id=vendor_id,
                        slot_id=slot_id,
                        booked_date_obj=booked_date_obj,
                        required_units=slot_units_required,
                    )
                    if precheck_error:
                        failed_slots.append(int(slot_id))
                        failed_slot_details.append({
                            "slot_id": int(slot_id),
                            "reason": precheck_error,
                        })
                        continue

                    # ✅ Use the service method instead of direct creation
                    booking = BookingService.create_booking(
                        slot_id=slot_id,
                        game_id=available_game.id,
                        user_id=user.id,
                        socketio=socketio,
                        book_date=booked_date_obj,
                        is_pay_at_cafe=is_pay_at_cafe,
                        booking_mode=booking_mode,  # ✅ PASS BOOKING MODE HERE
                        squad_details=normalized_squad_details if squad_enabled else None,
                        slot_units=slot_units_required,
                        emit_events=False,
                        commit=False,
                    )
                
                    bookings.append(booking)
                
                    current_app.logger.info(
                        f"📝 CREATED BOOKING: id={booking.id}, mode={booking_mode}, "
                        f"slot_id={slot_id}, game='{available_game.game_name}', status={booking.status}"
                    )
                
            except ValueError as e:
                reason = str(e) or "Slot booking failed"
                current_app.logger.error(f"Failed to book slot {slot_id}: {reason}")
                failed_slots.append(int(slot_id))
                failed_slot_details.append({
                    "slot_id": int(slot_id),
                    "reason": reason,
                })
                continue
            except Exception as e:
                current_app.logger.exception("Unexpected booking error for slot %s: %s", slot_id, e)
                failed_slots.append(int(slot_id))
                failed_slot_details.append({
                    "slot_id": int(slot_id),
                    "reason": "Unexpected backend error while creating booking",
                })
                continue

        if failed_slots and data.get("requireFullRange"):
            db.session.rollback()
            return jsonify(success=False, message="Availability changed. Choose a new session time.",
                           failed_slots=failed_slots, failed_slot_details=failed_slot_details), 409

        # Check if any bookings were created
        if not bookings:
            return jsonify({
                "success": False,
                "message": "Failed to create any bookings",
                "failed_slots": failed_slots,
                "failed_slot_details": failed_slot_details,
            }), 400

        if flex_plan:
            flex_booking.hold_extra(vendor_id, bookings[0].id, flex_plan.extra, slot_units_required)
            flex_booking.write_timing(bookings[0].id, flex_plan.start, flex_plan.end)

        # ✅ Since BookingService.create_booking already handles slot decrement,
        # we don't need to manually update VENDOR_X_SLOT table here

        if bookings and meal_details:
            required_qty_by_menu = defaultdict(int)
            menu_ref = {}
            for meal_detail in meal_details:
                menu_obj = meal_detail.get("menu_item")
                if not menu_obj:
                    continue
                menu_id = int(menu_obj.id)
                # Food is ordered once for the whole visit (charged once, split
                # over the slot transactions), not once per booked slot.
                required_qty_by_menu[menu_id] += int(meal_detail.get("quantity") or 0)
                menu_ref[menu_id] = menu_obj

            for menu_id, required_qty in required_qty_by_menu.items():
                menu_obj = menu_ref.get(menu_id)
                stock_ok, stock_error = _ensure_menu_stock_available(menu_obj, required_qty)
                if not stock_ok:
                    db.session.rollback()
                    return jsonify({
                        "success": False,
                        "message": stock_error,
                    }), 400

        # Add extra services once, on the first booking. Repeating them on every
        # slot booking used up stock N times and showed N times the food on the
        # bill while the transactions charged it once.
        for booking in bookings[:1]:
            for meal_detail in meal_details:
                _consume_menu_stock(meal_detail['menu_item'], int(meal_detail['quantity'] or 0))
                booking_extra_service = BookingExtraService(
                    booking_id=booking.id,
                    menu_item_id=meal_detail['menu_item'].id,
                    quantity=meal_detail['quantity'],
                    unit_price=meal_detail['unit_price'],
                    total_price=meal_detail['total_price']
                )
                db.session.add(booking_extra_service)
                current_app.logger.info(f"Added extra service to booking {booking.id}: {meal_detail['menu_item'].name}")

        # Persist relational squad-member bindings per booking (captain + squad members).
        if squad_enabled and squad_member_bindings:
            for booking in bookings:
                for binding in squad_member_bindings:
                    db.session.add(
                        BookingSquadMember(
                            booking_id=int(booking.id),
                            member_user_id=binding.get("member_user_id"),
                            member_position=int(binding.get("member_position") or 0),
                            is_captain=bool(binding.get("is_captain", False)),
                            name_snapshot=str(binding.get("name_snapshot") or "")[:255],
                            phone_snapshot=str(binding.get("phone_snapshot") or "")[:50],
                        )
                    )

        # Generate access code
        code = generate_access_code()
        access_code_entry = AccessBookingCode(access_code=code)
        db.session.add(access_code_entry)
        db.session.flush()

        # Update bookings with access code and confirmed status
        for booking in bookings:
            booking.access_code_id = access_code_entry.id
            booking.status = "confirmed"
            booking.updated_at = datetime.utcnow()

        db.session.flush()
        if staff_family:
            staff_family_service.tag_bookings(vendor_id, [b.id for b in bookings], staff_family)

        # Create transaction entries
        transactions = []
        waive_off_per_slot = waive_off_total / len(bookings) if bookings else 0.0
        meals_cost_per_slot = total_meals_cost / len(bookings) if bookings and total_meals_cost > 0 else 0.0
        console_group_for_pricing = str(
            normalized_squad_details.get("console_group", _resolve_console_group(available_game.game_name or "", vendor_id=vendor_id))
        )
        uses_multi_slot_units = bool(
            squad_enabled and _requires_multi_console_units(available_game.game_name or "", vendor_id=vendor_id)
        )
        squad_player_multiplier = int(normalized_squad_details.get("player_count", 1)) if uses_multi_slot_units else 1
        squad_pricing_mode = str(
            normalized_squad_details.get("pricing_mode", _resolve_squad_pricing_mode(available_game.game_name or "", vendor_id=vendor_id))
        )
        squad_discount_applicable = bool(squad_pricing_mode == "squad_discount")
        squad_discount_percent = (
            _resolve_squad_discount_percent(
                available_game.game_name or "",
                int(normalized_squad_details.get("player_count", 1)),
                policy=vendor_squad_policy,
                vendor_id=vendor_id,
            )
            if squad_discount_applicable else 0.0
        )

        runtime_slot_map = {
            int(s.id): s
            for s in Slot.query.filter(Slot.id.in_([b.slot_id for b in bookings])).all()
        }
        desk_console_ids = []
        desk_prices = {}
        active_desk_rates = db.session.execute(text("SELECT 1 FROM desk_pricing_settings WHERE vendor_id=:vendor AND game_id=:game AND mode='variants'"), dict(vendor=vendor_id, game=available_game.id)).first()
        if active_desk_rates and not data.get("deskProfile"):
            raise ValueError("This device uses variant pricing. Open New Gaming Session and choose its session rate.")
        if data.get("pricingGame") and not data.get("deskProfile"):
            raise ValueError("Choose a rate for the selected special game.")
        if (not active_desk_rates and data.get("deskProfile")
                and not (selected_desk_card and selected_desk_card["definition"].get("game_variant"))):
            raise ValueError("This device now uses slot pricing. Refresh and review the price.")
        flex_price = None
        if flex_plan:
            from controllers.flex_booking_controller import window_price as flex_window_price
            flex_squad = {
                "players": int(normalized_squad_details.get("player_count", 1)),
                "multiplier": int(normalized_squad_details.get("player_count", 1))
                if squad_enabled and _requires_multi_console_units(available_game.game_name or "", vendor_id=vendor_id) else 1,
                "discount_percent": float(_resolve_squad_discount_percent(
                    available_game.game_name or "", int(normalized_squad_details.get("player_count", 1)),
                    policy=vendor_squad_policy, vendor_id=vendor_id) or 0.0)
                if squad_enabled and _resolve_squad_pricing_mode(available_game.game_name or "", vendor_id=vendor_id) == "squad_discount" else 0.0,
            }
            flex_price = flex_window_price(
                vendor_id, available_game, flex_plan, flex_occurrences, flex_settings, flex_squad["players"], flex_squad,
                data.get("deskProfile"), selected_desk_card["revision"] if selected_desk_card else None,
                data.get("pricingGame", "") if data.get("deskProfile") else None,
                flex_previous["minutes"] if flex_previous else 0)
        if data.get("deskProfile"):
            from controllers.desk_operations import desk_slot_prices
            if flex_plan:
                desk_prices = {int(bookings[0].slot_id): float(flex_price["base_amount"])}
            else:
                desk_prices = desk_slot_prices(vendor_id, available_game.id, data["deskProfile"],
                                              int(normalized_squad_details.get("player_count", 1)),
                                              runtime_slot_map.values(), revision=selected_desk_card["revision"],
                                              pricing_game=data.get("pricingGame", ""))
            expected = sum(round(amount * 100) for amount in desk_prices.values())
            if round(float(data.get("deskSubtotal", -1)) * 100) != expected:
                raise ValueError("The desk rate changed. Refresh and review the new price.")
        if selected_desk_card:
            from services.desk_consoles import reserve as reserve_desk_consoles, windows as desk_windows, available as desk_available
            quantity = int(normalized_squad_details.get("player_count",1)) if squad_enabled and uses_multi_slot_units else 1
            desk_spans = [(flex_plan.start, flex_plan.end)] if flex_plan else desk_windows(booked_date_obj,runtime_slot_map.values())
            desk_now = datetime.now(IST).replace(tzinfo=None)
            requested_desk = data.get("deskConsoleIds") or data.get("flexConsoleIds")
            desk_skip = ()
            if flex_previous:
                # An extension continues on the player's own console; its own chain is not a conflict.
                from services.desk_consoles import chain_ids as desk_chain_ids
                desk_skip = desk_chain_ids(vendor_id, flex_previous["book_id"])
                if not requested_desk and int(flex_previous.get("console_id") or -1) > 0:
                    requested_desk = [int(flex_previous["console_id"])]
            if assign_later and not requested_desk and min(start for start, _ in desk_spans) > desk_now:
                # Hold the device type only; the start dialog offers this rate card's free consoles.
                if len(desk_available(vendor_id,available_game.id,selected_desk_card["definition"],desk_spans,lock=True,exclude_booking_ids=desk_skip)) < quantity:
                    raise ValueError('The selected consoles are unavailable or incompatible. Refresh and choose available consoles.')
                pool = [int(c) for c in selected_desk_card["definition"].get("console_ids", [])]
                if squad_enabled:
                    normalized_squad_details["desk_console_pool"] = pool
                for booking in bookings:
                    details = dict(booking.squad_details or {})
                    details["desk_console_pool"] = pool
                    booking.squad_details = details
            else:
                desk_console_ids = reserve_desk_consoles(vendor_id,available_game.id,selected_desk_card["definition"],
                    desk_spans,quantity,requested_desk,exclude_booking_ids=desk_skip)
                for booking in bookings:
                    details = dict(booking.squad_details or {})
                    details["desk_console_ids"] = desk_console_ids
                    details["assigned_console_ids"] = desk_console_ids
                    booking.squad_details = details
        if flex_previous:
            # Additive marker: the kiosk joins an explicit extension onto the running PC session.
            for booking in bookings:
                details = dict(booking.squad_details or {})
                details["extends_booking_id"] = int(flex_previous["book_id"])
                booking.squad_details = details
        if assign_later:
            if squad_enabled:
                normalized_squad_details["assign_later"] = True
            for booking in bookings:
                details = dict(booking.squad_details or {})
                details["assign_later"] = True
                booking.squad_details = details
        if flex_plan and not selected_desk_card:
            # A flex window holds its stations from creation, like a linked desk rate
            # (none yet when staff chose to assign the station at start).
            desk_console_ids = list(flex_console_ids)
            if squad_enabled:
                normalized_squad_details["assigned_console_ids"] = desk_console_ids
            for booking in bookings:
                details = dict(booking.squad_details or {})
                details["assigned_console_ids"] = desk_console_ids
                booking.squad_details = details
        if data.get("deskPricingMode") is not None:
            for booking in bookings:
                pricing_details = dict(booking.squad_details or {})
                pricing_details.setdefault("enabled", False)
                pricing_details["desk_pricing"] = {
                    "mode": "variants" if desk_prices else "slot",
                    "profile": data.get("deskProfile"),
                    "revision": selected_desk_card["revision"] if selected_desk_card else None,
                    "rate_name": selected_desk_card["definition"]["name"] if selected_desk_card else None,
                    "model_name": selected_desk_card["definition"]["model_name"] if selected_desk_card else None,
                    "screen_size_inches": selected_desk_card["definition"]["screen_size_inches"] if selected_desk_card else None,
                    "game_variant": selected_desk_card["definition"]["game_variant"] if selected_desk_card else None,
                    "selected_game": data.get("pricingGame", ""),
                    "slot_base_amount": desk_prices.get(int(booking.slot_id)),
                }
                booking.squad_details = pricing_details
        slot_pricing = {}
        total_unit_price = 0.0
        total_base_before_discount = 0.0
        total_discount = 0.0
        for booking in bookings:
            slot_obj = runtime_slot_map.get(int(booking.slot_id))
            unit_price = float(get_effective_price_for_schedule(vendor_id, available_game, booked_date_obj, slot_obj) or 0.0)
            total_unit_price += unit_price
            base_slot_price = unit_price * (squad_player_multiplier if uses_multi_slot_units else 1)
            slot_discount = (
                (base_slot_price * squad_discount_percent / 100.0)
                if squad_discount_applicable else 0.0
            )
            if flex_price and not desk_prices:
                unit_price = float(flex_price["unit_price"])
                base_slot_price = float(flex_price["base_amount"])
                slot_discount = float(flex_price["squad_discount_amount"])
            if desk_prices:
                unit_price = base_slot_price = desk_prices[booking.slot_id]
                slot_discount = 0.0
            total_base_before_discount += base_slot_price
            total_discount += slot_discount
            slot_pricing[int(booking.id)] = {
                "unit_price": unit_price,
                "base_slot_price": base_slot_price,
                "slot_discount": slot_discount,
            }

        squad_discount_total = total_discount

        if squad_enabled and bookings:
            avg_unit_price = total_unit_price / len(bookings)
            avg_base_price = total_base_before_discount / len(bookings)
            normalized_squad_details["discount_per_slot"] = round(
                (total_discount / len(bookings)) if squad_discount_applicable else 0.0, 2
            )
            normalized_squad_details["total_discount"] = round(total_discount, 2)
            normalized_squad_details["slot_base_multiplier"] = int(squad_player_multiplier)
            normalized_squad_details["applied_extra_controller_qty"] = int(extra_controller_qty)
            normalized_squad_details["slot_unit_price"] = round(avg_unit_price, 2)
            normalized_squad_details["slot_price_for_squad"] = round(avg_base_price, 2)
            normalized_squad_details["slot_base_total_before_discount"] = round(total_base_before_discount, 2)
            normalized_squad_details["slot_base_total_after_discount"] = round(
                max(total_base_before_discount - total_discount, 0.0), 2
            )

        desk_pass = None
        if desk_mode == 'pass':
            if total_meals_cost or extra_controller_fare or squad_player_multiplier > 1:
                raise ValueError('Pass checkout supports one player and gaming only; collect extras separately')
            from services.pass_service import PassService
            from controllers.pass_controller import _consume_pass_verification_token
            desk_pass = PassService.get_valid_user_pass(user_id=user.id, vendor_id=vendor_id,
                pass_uid=data.get('pass_uid'), check_date=booked_date_obj)
            if not desk_pass:
                raise ValueError('A valid pass belonging to this customer is required')
            ok, error = _consume_pass_verification_token(data.get('pass_verification_token'), vendor_id, user.id, desk_pass.pass_uid)
            if not ok:
                raise ValueError(error)
            for booking in bookings:
                PassService.redeem_pass_hours(desk_pass.id, vendor_id,
                    PassService.calculate_slot_hours(booking.slot_id, desk_pass.cafe_pass),
                    'dashboard_booking', booking_id=booking.id)

        # Cafe membership: % off gaming and food plus free off-peak PC minutes. Applied only
        # when the desk asks for it, and checked against the discount the desk showed.
        membership_applied = None
        membership_discount_total = 0.0
        if data.get("applyMembership") is True and not desk_pass and bookings:
            from services.memberships import active_membership
            from controllers.memberships import quote_for
            member = active_membership(vendor_id, user.id, booked_date_obj, lock=True)
            if member:
                if flex_plan:
                    member_spans = {(flex_plan.start, flex_plan.end)}
                else:
                    member_spans = set()
                    for booking in bookings:
                        slot_obj = runtime_slot_map.get(int(booking.slot_id))
                        if not slot_obj:
                            continue
                        span_start = datetime.combine(booked_date_obj, slot_obj.start_time)
                        span_end = datetime.combine(booked_date_obj, slot_obj.end_time)
                        if span_end <= span_start:
                            span_end += timedelta(days=1)
                        member_spans.add((span_start, span_end))
                if member_spans:
                    _, member_quote = quote_for(
                        vendor_id, user.id, console_group_for_pricing, sorted(member_spans),
                        max(total_base_before_discount - squad_discount_total, 0.0), total_meals_cost,
                        membership=member,
                    )
                    shown = data.get("membershipDiscount")
                    if shown is not None and round(float(shown)) != member_quote["total"]:
                        raise FlexError(
                            f"The member discount is now ₹{member_quote['total']}. Check the bill and confirm again.",
                            409, "membership_discount_changed", membership_discount=member_quote["total"],
                        )
                    membership_discount_total = float(member_quote["total"])
                    membership_applied = {
                        "membership_id": member["id"],
                        "plan_name": member["plan"].get("name"),
                        "ends_on": member["ends_on"],
                        **member_quote,
                    }
        membership_discount_per_slot = membership_discount_total / len(bookings) if bookings else 0.0
        if membership_applied:
            if squad_enabled:
                normalized_squad_details["membership"] = membership_applied
            for booking in bookings:
                member_details = dict(booking.squad_details or {})
                member_details.setdefault("enabled", False)
                member_details["membership"] = membership_applied
                booking.squad_details = member_details
            from services.memberships import record_free_minutes
            record_free_minutes(member, bookings[0].id, membership_applied["free_minutes"],
                                membership_applied["free_minutes_value"])

        actor = resolve_transaction_actor(request, default_source="dashboard")
        payment_use_case = normalize_payment_use_case(payment_type, actor["source_channel"])
        settlement_status = resolve_settlement_status(payment_use_case)
        if desk_mode == 'cafe_wallet':
            settlement_status = "completed"  # debited from the gamer's cafe wallet below
        credit_account = None
        if payment_use_case == "monthly_credit":
            credit_account = MonthlyCreditAccount.query.filter_by(
                vendor_id=vendor_id,
                user_id=staff_family["credit_user_id"] if staff_family else user.id,
                is_active=True
            ).with_for_update().first()
            if not credit_account:
                return jsonify({
                    "success": False,
                    "message": f"{staff_family['staff_name']} has no active credit account. Open one first, or collect the payment now."
                    if staff_family else "Monthly credit account not configured for this customer."
                }), 400
            projected_credit_charge = 0.0
            for booking in bookings:
                pricing = slot_pricing.get(int(booking.id)) or {}
                base_slot_price = float(pricing.get("base_slot_price") or 0.0)
                slot_discount = float(pricing.get("slot_discount") or 0.0)
                projected_credit_charge += max(
                    (base_slot_price + meals_cost_per_slot) - (waive_off_per_slot + slot_discount + membership_discount_per_slot),
                    0.0,
                )
            projected_credit_charge += max(float(extra_controller_fare or 0.0), 0.0)
            credit_limit_error = validate_monthly_credit_capacity(credit_account, projected_credit_charge)
            if credit_limit_error:
                return jsonify(credit_limit_error), 400

        # False: staff switched WhatsApp off. "default": staff left the switch alone, so the cafe's setting decides.
        whatsapp_choice = data.get("whatsappConfirmation")
        whatsapp_off = whatsapp_choice is False
        if whatsapp_choice == "default":
            from services.whatsapp_automation import preferences as whatsapp_preferences
            whatsapp_off = not whatsapp_preferences(vendor_id)["desk_confirmation_default"]

        for booking in bookings:
            if squad_enabled:
                # Keep the rate the group was priced on and the extension link set above:
                # overtime, extensions and friends who join later are priced from them.
                kept = booking.squad_details if isinstance(booking.squad_details, dict) else {}
                booking.squad_details = {**{k: kept[k] for k in ("desk_pricing", "extends_booking_id") if k in kept},
                                         **normalized_squad_details}
            if whatsapp_off:
                # No WhatsApp for this booking; services.whatsapp_automation reads it.
                quiet_details = dict(booking.squad_details or {})
                quiet_details.setdefault("enabled", False)
                quiet_details["whatsapp_off"] = True
                booking.squad_details = quiet_details
            pricing = slot_pricing.get(int(booking.id)) or {}
            base_slot_price = float(pricing.get("base_slot_price") or 0.0)
            slot_discount = float(pricing.get("slot_discount") or 0.0)
            slot_meal_cost = meals_cost_per_slot
            
            original_amount = base_slot_price + slot_meal_cost
            discounted_amount = waive_off_per_slot + slot_discount + membership_discount_per_slot
            final_amount = max(original_amount - discounted_amount, 0.0)
            if desk_pass:
                discounted_amount = original_amount
                final_amount = 0.0
                payment_use_case = 'hash_global_pass' if desk_pass.cafe_pass.vendor_id is None else 'cafe_specific_pass'
            elif desk_mode in {'wallet', 'hash_wallet'} and final_amount > 0:
                BookingService.debit_wallet(user.id, booking.id, final_amount)
            elif desk_mode == 'cafe_wallet' and final_amount > 0:
                from services.cafe_booking_wallet import move as cafe_wallet_move
                cafe_wallet_move(vendor_id, user.id, booking.id, final_amount)

            gst = calculate_gst_breakdown(vendor_id, final_amount)
            app_fee_amount = resolve_app_fee_amount(
                final_amount,
                data,
                source_channel=actor["source_channel"],
            )

            transaction = Transaction(
                booking_id=booking.id,
                vendor_id=vendor_id,
                user_id=user.id,
                booked_date=booked_date_obj,
                booking_date=datetime.utcnow().date(),
                booking_time=datetime.utcnow().time(),
                user_name=user.name,
                original_amount=original_amount,
                discounted_amount=discounted_amount,
                amount=final_amount,
                mode_of_payment=payment_type,
                payment_use_case=payment_use_case,
                booking_type="pay_at_cafe" if collect_after_session else booking_type,
                settlement_status=settlement_status,
                source_channel=actor["source_channel"],
                initiated_by_staff_id=actor["staff_id"],
                initiated_by_staff_name=actor["staff_name"],
                initiated_by_staff_role=actor["staff_role"],
                base_amount=base_slot_price,
                meals_amount=slot_meal_cost,
                controller_amount=0.0,
                waive_off_amount=discounted_amount,
                app_fee_amount=float(app_fee_amount or 0.0),
                taxable_amount=gst["taxable_amount"],
                gst_rate=gst["gst_rate"],
                cgst_amount=gst["cgst_amount"],
                sgst_amount=gst["sgst_amount"],
                igst_amount=gst["igst_amount"],
                total_with_tax=gst["total_with_tax"]
            )
            db.session.add(transaction)
            db.session.flush()
            transactions.append(transaction)

            if credit_account and final_amount > 0:
                due_date = compute_credit_due_date(
                    booked_date_obj,
                    credit_account.billing_cycle_day
                )
                db.session.add(
                    MonthlyCreditLedger(
                        account_id=credit_account.id,
                        transaction_id=transaction.id,
                        entry_type="charge",
                        amount=final_amount,
                        description=f"Booking charge #{booking.id}{staff_family_service.credit_note(staff_family)}",
                        booked_date=booked_date_obj,
                        due_date=due_date,
                        source_channel=actor["source_channel"],
                        staff_id=actor["staff_id"],
                        staff_name=actor["staff_name"],
                    )
                )
                credit_account.outstanding_amount = float(credit_account.outstanding_amount or 0) + final_amount

        # Handle extra controller fare
        if extra_controller_fare > 0:
            if desk_mode == 'cafe_wallet':
                from services.cafe_booking_wallet import move as cafe_wallet_move
                cafe_wallet_move(vendor_id, user.id, bookings[0].id, extra_controller_fare, component='controller')
            gst = calculate_gst_breakdown(vendor_id, extra_controller_fare)
            app_fee_amount = resolve_app_fee_amount(
                extra_controller_fare,
                data,
                source_channel=actor["source_channel"],
            )
            controller_transaction = Transaction(
                booking_id=bookings[0].id,
                vendor_id=vendor_id,
                user_id=user.id,
                booked_date=booked_date_obj,
                booking_date=datetime.utcnow().date(),
                booking_time=datetime.utcnow().time(),
                user_name=user.name,
                original_amount=extra_controller_fare,
                discounted_amount=0,
                amount=extra_controller_fare,
                mode_of_payment=payment_type,
                payment_use_case=payment_use_case,
                booking_type="extra_controller",
                settlement_status=settlement_status,
                source_channel=actor["source_channel"],
                initiated_by_staff_id=actor["staff_id"],
                initiated_by_staff_name=actor["staff_name"],
                initiated_by_staff_role=actor["staff_role"],
                base_amount=0.0,
                meals_amount=0.0,
                controller_amount=extra_controller_fare,
                waive_off_amount=0.0,
                app_fee_amount=float(app_fee_amount or 0.0),
                taxable_amount=gst["taxable_amount"],
                gst_rate=gst["gst_rate"],
                cgst_amount=gst["cgst_amount"],
                sgst_amount=gst["sgst_amount"],
                igst_amount=gst["igst_amount"],
                total_with_tax=gst["total_with_tax"]
            )
            db.session.add(controller_transaction)
            db.session.flush()
            transactions.append(controller_transaction)

            if credit_account:
                due_date = compute_credit_due_date(
                    booked_date_obj,
                    credit_account.billing_cycle_day
                )
                db.session.add(
                    MonthlyCreditLedger(
                        account_id=credit_account.id,
                        transaction_id=controller_transaction.id,
                        entry_type="charge",
                        amount=extra_controller_fare,
                        description=f"Extra controller charge #{bookings[0].id}{staff_family_service.credit_note(staff_family)}",
                        booked_date=booked_date_obj,
                        due_date=due_date,
                        source_channel=actor["source_channel"],
                        staff_id=actor["staff_id"],
                        staff_name=actor["staff_name"],
                    )
                )
                credit_account.outstanding_amount = float(credit_account.outstanding_amount or 0) + extra_controller_fare

        # Resolve runtime lifecycle and console assignment.
        # Start contiguous slots from this checkout on the same reserved consoles.
        booked_for_date_obj = booked_date_obj
        slot_map = runtime_slot_map
        booking_runtime = {}
        reserved_console_ids = []
        previous_live_end = None
        now_ist = datetime.now(IST).replace(tzinfo=None)
        ordered_bookings = sorted(bookings, key=lambda booking: slot_map[int(booking.slot_id)].start_time)
        for booking in ordered_bookings:
            slot_obj = slot_map[int(booking.slot_id)]
            runtime_status = "upcoming"
            runtime_console_id = desk_console_ids[0] if desk_console_ids else (int(console_id) if console_id is not None else -1)

            slot_start, slot_end = _slot_window_for_date(booked_for_date_obj, slot_obj.start_time, slot_obj.end_time)
            if flex_plan:
                slot_start, slot_end = flex_plan.start, flex_plan.end
            if slot_start != previous_live_end:
                reserved_console_ids = []
            is_continuation = bool(reserved_console_ids)
            if is_continuation or flex_starts_now or slot_start <= now_ist < slot_end:
                is_pc_squad = bool(
                    squad_enabled and _requires_multi_console_units(available_game.game_name or "", vendor_id=vendor_id)
                )
                required_console_count = (
                    int(normalized_squad_details.get("player_count", 1))
                    if is_pc_squad
                    else 1
                )
                required_console_count = max(required_console_count, 1)

                if not is_continuation:
                    if desk_console_ids:
                        for cid in desk_console_ids:
                            reserved = _reserve_specific_console(vendor_id,available_game.id,cid)
                            if (reserved is None and flex_previous and flex_previous["book_status"] == "current"
                                    and int(flex_previous["console_id"] or -1) == int(cid)):
                                # Extended after its booked end: the station is busy with this same session.
                                reserved = int(cid)
                            if reserved is None:
                                raise ValueError("The reserved console is busy. Refresh before starting this session.")
                            reserved_console_ids.append(reserved)
                    if not desk_console_ids and is_rapid_booking and console_id is not None:
                        reserved_specific = _reserve_specific_console(
                            vendor_id=vendor_id,
                            game_id=available_game.id,
                            console_id=int(console_id),
                        )
                        if reserved_specific is not None:
                            reserved_console_ids.append(int(reserved_specific))

                    remaining_needed = required_console_count - len(reserved_console_ids)
                    if remaining_needed > 0:
                        reserved_console_ids.extend(
                            _reserve_multiple_consoles(
                                vendor_id=vendor_id,
                                game_id=available_game.id,
                                quantity=remaining_needed,
                            )
                        )

                if len(reserved_console_ids) >= required_console_count:
                    reserved_console_ids = reserved_console_ids[:required_console_count]
                    previous_live_end = slot_end
                    runtime_status = "current"
                    runtime_console_id = int(reserved_console_ids[0])
                    booking.status = "checked_in"
                    if squad_enabled and isinstance(booking.squad_details, dict):
                        updated_squad = dict(booking.squad_details)
                        updated_squad["assigned_console_ids"] = [int(cid) for cid in reserved_console_ids]
                        console_rows = (
                            Console.query
                            .filter(Console.id.in_([int(cid) for cid in reserved_console_ids]))
                            .all()
                        )
                        label_by_console = {
                            int(c.id): str(c.model_number or f"Console {c.id}")
                            for c in console_rows
                        }
                        updated_squad["assigned_console_labels"] = {
                            str(cid): label_by_console.get(int(cid), f"Console {cid}")
                            for cid in reserved_console_ids
                        }

                        if is_pc_squad:
                            squad_members = (
                                BookingSquadMember.query
                                .filter(BookingSquadMember.booking_id == int(booking.id))
                                .order_by(BookingSquadMember.member_position.asc())
                                .all()
                            )
                            member_console_map = []
                            for idx, member in enumerate(squad_members):
                                if idx >= len(reserved_console_ids):
                                    break
                                mapped_console_id = int(reserved_console_ids[idx])
                                member_console_map.append({
                                    "member_position": int(member.member_position or idx + 1),
                                    "member_user_id": int(member.member_user_id) if member.member_user_id else None,
                                    "member_name": str(member.name_snapshot or f"Player {idx + 1}"),
                                    "console_id": mapped_console_id,
                                    "console_label": label_by_console.get(mapped_console_id, f"Console {mapped_console_id}"),
                                })
                            if member_console_map:
                                updated_squad["member_console_map"] = member_console_map

                        booking.squad_details = updated_squad
                else:
                    if reserved_console_ids:
                        _release_reserved_consoles(vendor_id=vendor_id, console_ids=reserved_console_ids)
                        reserved_console_ids = []
                    current_app.logger.warning(
                        "Insufficient consoles for live booking_id=%s vendor_id=%s game_id=%s required=%s reserved=%s",
                        booking.id, vendor_id, available_game.id, required_console_count, len(reserved_console_ids)
                    )

            booking_runtime[int(booking.id)] = {
                "dashboard_status": runtime_status,
                "console_id": runtime_console_id,
            }
            if flex_plan:
                booking_runtime[int(booking.id)].update(
                    date=flex_plan.start.date(), start_time=flex_plan.start.time(), end_time=flex_plan.end.time())

        # Persist transaction and dashboard records together. Reuse the loaded
        # objects instead of re-querying and committing each record separately.
        db.session.flush()  # Persist console reservation metadata before assignment guards run.
        BookingService.insert_vendor_booking_rows(
            vendor_id, transactions, bookings, user, available_game, slot_map, booking_runtime
        )
        if payment_parts:
            charged = Transaction.query.filter(Transaction.booking_id.in_([b.id for b in bookings]))
            payment_parts = desk_payments.allocate_ids([tx.id for tx in charged], payment_parts, before_tax=True)
            if player_shares:
                player_payments.spread(desk_payments._load("booking_id = ANY(:b)", b=[b.id for b in bookings]), player_shares, payment_parts)
        db.session.commit()
        current_app.logger.info(
            "new_booking.persisted vendor_id=%s bookings=%s elapsed_ms=%.1f",
            vendor_id, len(bookings), (time.perf_counter() - started_at) * 1000,
        )

        flex_event_fields = {}
        if flex_plan:
            from services import flex_timing as flex_rules
            flex_event_fields = {
                "timing_mode": "flex",
                "start_at": flex_rules.iso(flex_plan.start),
                "end_at": flex_rules.iso(flex_plan.end),
                "duration_minutes": flex_plan.minutes,
            }

        # Emit real-time booking lifecycle after confirmation so dashboard cards update immediately.
        if socketio:
            console_rows = (
                Console.query
                .filter(Console.id.in_([
                    int(meta.get("console_id"))
                    for meta in booking_runtime.values()
                    if int(meta.get("console_id") or -1) > 0
                ]))
                .all()
            )
            console_name_by_id = {int(c.id): str(c.model_number or f"HASH{c.id}") for c in console_rows}
            for booking in bookings:
                slot_obj = slot_map.get(int(booking.slot_id))
                runtime_meta = booking_runtime.get(int(booking.id), {})
                runtime_status = str(runtime_meta.get("dashboard_status") or "upcoming").strip().lower()
                runtime_console_id = int(runtime_meta.get("console_id") or -1)
                event_status = "checked_in" if runtime_status == "current" else "confirmed"
                price_meta = slot_pricing.get(int(booking.id)) or {}
                event_slot_price = float(price_meta.get("unit_price") or 0.0)

                try:
                    event_payload = build_booking_event_payload(
                        vendor_id=vendor_id,
                        booking_id=int(booking.id),
                        slot_id=int(booking.slot_id),
                        user_id=int(user.id),
                        username=user.name,
                        game_id=int(booking.game_id),
                        game_name=available_game.game_name,
                        date_value=booked_date_obj.isoformat(),
                        slot_price=event_slot_price,
                        start_time=(runtime_meta.get("start_time") or (slot_obj.start_time if slot_obj else None)),
                        end_time=(runtime_meta.get("end_time") or (slot_obj.end_time if slot_obj else None)),
                        console_id=(runtime_console_id if runtime_console_id > 0 else None),
                        status=event_status,
                        booking_status=runtime_status,
                        squad_details=booking.squad_details or {},
                    )
                    event_payload.update(settlement_status=settlement_status, payment_use_case=payment_use_case)
                    if flex_plan:
                        event_payload.update(flex_event_fields)
                    emit_booking_event(socketio, event="booking", data=event_payload, vendor_id=vendor_id)
                    socketio.emit("booking_admin", sanitize_realtime_payload(event_payload), to="dashboard_admin")
                except Exception as emit_err:
                    current_app.logger.warning(
                        "new_booking booking emit failed booking_id=%s vendor_id=%s err=%s",
                        booking.id,
                        vendor_id,
                        emit_err,
                    )

                if runtime_status == "current" and slot_obj:
                    shown_start = runtime_meta.get("start_time") or slot_obj.start_time
                    shown_end = runtime_meta.get("end_time") or slot_obj.end_time
                    current_slot_payload = {
                        "vendorId": int(vendor_id),
                        "slotId": int(booking.slot_id),
                        "slot_id": int(booking.slot_id),
                        "bookId": int(booking.id),
                        "bookingId": int(booking.id),
                        "book_id": int(booking.id),
                        "booking_id": int(booking.id),
                        "startTime": shown_start.strftime("%I:%M %p"),
                        "endTime": shown_end.strftime("%I:%M %p"),
                        "start_time": shown_start.isoformat(),
                        "end_time": shown_end.isoformat(),
                        "status": "Booked",
                        "consoleId": (runtime_console_id if runtime_console_id > 0 else None),
                        "console_id": (runtime_console_id if runtime_console_id > 0 else None),
                        "consoleType": (
                            console_name_by_id.get(runtime_console_id)
                            if runtime_console_id > 0 else None
                        ),
                        "consoleNumber": (
                            str(runtime_console_id) if runtime_console_id > 0 else None
                        ),
                        "username": user.name,
                        "userId": int(user.id),
                        "user_id": int(user.id),
                        "customer_phone": (
                            user.contact_info.phone
                            if getattr(user, "contact_info", None) and user.contact_info.phone
                            else ""
                        ),
                        "customer_email": (
                            user.contact_info.email
                            if getattr(user, "contact_info", None) and user.contact_info.email
                            else ""
                        ),
                        "game_id": int(booking.game_id),
                        "date": booked_date_obj.isoformat(),
                        "slot_price": event_slot_price,
                        "single_slot_price": event_slot_price,
                    }
                    if flex_plan:
                        current_slot_payload.update(flex_event_fields)
                    try:
                        socketio.emit("current_slot", current_slot_payload, room=f"vendor_{int(vendor_id)}")
                        if runtime_console_id > 0:
                            socketio.emit(
                                "console_availability",
                                {
                                    "vendorId": int(vendor_id),
                                    "game_id": int(booking.game_id),
                                    "console_id": int(runtime_console_id),
                                    "is_available": False,
                                },
                                room=f"vendor_{int(vendor_id)}",
                            )
                    except Exception as current_emit_err:
                        current_app.logger.warning(
                            "new_booking current_slot emit failed booking_id=%s vendor_id=%s err=%s",
                            booking.id,
                            vendor_id,
                            current_emit_err,
                        )

        # Prepare booking details for email
        booking_details = []
        for booking in bookings:
            slot_obj = slot_map.get(int(booking.slot_id))
            slot_time = f"{str(slot_obj.start_time)} - {str(slot_obj.end_time)}" if slot_obj else "N/A"
            if flex_plan:
                slot_time = f"{flex_plan.start.strftime('%H:%M:%S')} - {flex_plan.end.strftime('%H:%M:%S')}"
            booking_details.append({
                "booking_id": booking.id,
                "slot_time": slot_time
            })

        # Calculate total amount paid
        total_base_cost = total_base_before_discount
        total_paid = max(
            total_base_cost + total_meals_cost + extra_controller_fare - waive_off_total - squad_discount_total
            - membership_discount_total,
            0.0
        )

        _log_pricing_event(
            "dashboard_new_booking_totals",
            vendor_id=vendor_id,
            booking_date=booked_date_obj,
            booking_count=len(bookings),
            total_base=total_base_cost,
            total_discount=squad_discount_total,
            total_meals=total_meals_cost,
            extra_controller=extra_controller_fare,
            waive_off=waive_off_total,
            total_paid=total_paid,
            payment_type=payment_type,
            booking_mode=booking_mode,
        )

        # Prepare email data; delivery is queued after the committed booking.
        cafe_name = db.session.query(Vendor).filter_by(id=vendor_id).first().cafe_name
        
        email_meal_details = []
        if meal_details:
            for detail in meal_details:
                email_meal_details.append({
                    "name": detail['menu_item'].name,
                    "quantity": detail['quantity'],
                    "unit_price": detail['unit_price'],
                    "total_price": detail['total_price']
                })

        app_fee_total = resolve_app_fee_amount(
            total_paid,
            data,
            source_channel=actor["source_channel"],
        )
        try:
            _send_booking_mail_async(current_app._get_current_object(), [dict(
                gamer_name=name,
                gamer_phone=phone,
                gamer_email=email,
                cafe_name=cafe_name,
                booking_date=datetime.utcnow().strftime("%Y-%m-%d"),
                booked_for_date=booked_date_str,
                booking_details=booking_details,
                price_paid=0.0 if collect_after_session else total_paid,
                extra_meals=email_meal_details,
                extra_controller_fare=extra_controller_fare,
                waive_off_amount=waive_off_total,
                app_fee_amount=float(app_fee_total or 0.0),
                net_total=0.0 if collect_after_session else max(float(total_paid or 0.0) - float(app_fee_total or 0.0), 0.0),
            )])
        except Exception as mail_error:
            current_app.logger.exception("booking_mail failed for vendor=%s booking_ids=%s err=%s",
                                         vendor_id, [b.id for b in bookings], mail_error)

        # ✅ ENHANCED SUCCESS LOG with booking mode
        current_app.logger.info(
            f"✅ BOOKING SUCCESS: mode={booking_mode}, console_type={console_type}, "
            f"game_id={available_game.id}, game_name='{available_game.game_name}', "
            f"bookings_created={len(bookings)}, failed_slots={len(failed_slots)}, total_cost=₹{total_paid}"
        )

        # ✅ Build response with booking mode
        response = {
            "success": True,
            "message": f"{'Private' if booking_mode == 'private' else 'Regular'} booking confirmed successfully",
            "booking_ids": [b.id for b in bookings],
            "transaction_ids": [t.id for t in transactions],
            "access_code": code,
            "booking_mode": booking_mode,  # ✅ Return booking mode
            "squad_details": normalized_squad_details if squad_enabled else {
                "enabled": False,
                "player_count": 1,
                "suggested_extra_controller_qty": 0,
                "members": []
            },
            "squad_member_bindings": squad_member_bindings if squad_enabled else [],
            "requested_console_type": console_type,
            "matched_game_id": available_game.id,
            "matched_game_name": available_game.game_name,
            "total_base_cost": total_base_cost,
            "total_meals_cost": total_meals_cost,
            "squad_discount_percent": squad_discount_percent,
            "squad_discount_amount": squad_discount_total,
            "extra_controller_fare": extra_controller_fare,
            "extra_controller_qty": extra_controller_qty,
            "waive_off_amount": waive_off_total,
            "membership_discount_amount": membership_discount_total,
            "membership": membership_applied,
            "final_amount": total_paid,
            "pricing_engine": {
                "slot_base_total": round(total_base_cost, 2),
                "squad_discount_amount": round(squad_discount_total, 2),
                "manual_waive_off_amount": round(waive_off_total, 2),
                "membership_discount_amount": round(membership_discount_total, 2),
                "meals_total": round(total_meals_cost, 2),
                "extra_controller_total": round(extra_controller_fare, 2),
                "final_amount": round(total_paid, 2),
            },
            "source_channel": actor["source_channel"],
            "staff": {
                "id": actor["staff_id"],
                "name": actor["staff_name"],
                "role": actor["staff_role"]
            },
            "payment_use_case": payment_use_case,
            "settlement_status": settlement_status,
            "selected_meals": [
                {
                    "name": detail['menu_item'].name,
                    "category": detail['menu_item'].category.name,
                    "quantity": detail['quantity'],
                    "unit_price": detail['unit_price'],
                    "total_price": detail['total_price']
                }
                for detail in meal_details
            ]
        }

        if flex_plan:
            response.update(flex_event_fields)
            response["blocked_slots"] = flex_plan.slot_payload()
            response["console_ids"] = [int(c) for c in desk_console_ids]
            response["flex_price"] = flex_price
            if flex_previous:
                response["extends_booking_id"] = int(flex_previous["book_id"])

        # ✅ Add failed slots info if any
        if failed_slots:
            response['partial_success'] = True
            response['failed_slots'] = failed_slots
            response['failed_slot_details'] = failed_slot_details
            response['message'] = f"Created {len(bookings)} bookings ({booking_mode} mode), {len(failed_slots)} slots failed"

        current_app.logger.info(
            "new_booking.completed vendor_id=%s bookings=%s elapsed_ms=%.1f",
            vendor_id, len(bookings), (time.perf_counter() - started_at) * 1000,
        )
        if socketio:
            socketio.dispatch()
        return jsonify(response), 200

    except FlexError as e:
        db.session.rollback()
        body = {"success": False, "code": e.code, "message": str(e)}
        body.update(e.details)
        return jsonify(body), e.status
    except ValueError as e:
        db.session.rollback()
        return jsonify(success=False, message=str(e)), 400
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"❌ Failed to process booking: {str(e)}")
        current_app.logger.error(f"❌ Exception details: {e.__class__.__name__}: {str(e)}")
        import traceback
        current_app.logger.error(f"❌ Traceback: {traceback.format_exc()}")
        return jsonify({
            "success": False,
            "message": "Failed to process booking", 
            "error": str(e)
        }), 500


def cancel_bookings_with_refund(
    booking_ids,
    repayment_type=None,
    reason=None,
    actor_scope="dashboard",
    actor_user_id=None,
    enforce_user_ownership=False,
    apply_cancellation_fee=False,
    actor=None,
):
    if not booking_ids:
        raise ValueError("booking_id or booking_ids required")

    parsed_ids = []
    for booking_id in booking_ids:
        try:
            parsed_ids.append(int(booking_id))
        except (TypeError, ValueError):
            continue
    parsed_ids = list(dict.fromkeys(parsed_ids))
    if not parsed_ids:
        raise ValueError("booking_id or booking_ids required")

    actor = actor or resolve_transaction_actor(request)
    normalized_scope = str(actor_scope or "").strip().lower()
    actor_source = normalized_scope if normalized_scope in {"app", "dashboard"} else actor["source_channel"]
    now_utc = datetime.utcnow()

    # Refunds can move cafe funds; serialize before taking booking row locks.
    cancel_vendors = db.session.query(AvailableGame.vendor_id).join(Booking,Booking.game_id==AvailableGame.id).filter(Booking.id.in_(parsed_ids)).distinct().all()
    for (vid,) in sorted(cancel_vendors):
        db.session.execute(text('SELECT pg_advisory_xact_lock(220926,:vid)'),{'vid':vid})
    booking_rows = (
        Booking.query
        .options(joinedload(Booking.slot), joinedload(Booking.game))
        .filter(Booking.id.in_(parsed_ids))
        .populate_existing()
        .with_for_update(of=Booking)
        .all()
    )
    if not booking_rows:
        raise ValueError("Booking not found")

    booking_map = {int(b.id): b for b in booking_rows}
    ordered_bookings = [booking_map[booking_id] for booking_id in parsed_ids if booking_id in booking_map]

    tx_rows = (
        db.session.query(Transaction)
        .filter(Transaction.booking_id.in_(parsed_ids))
        .order_by(Transaction.id.asc())
        .all()
    )
    tx_by_booking = defaultdict(list)
    for tx in tx_rows:
        tx_by_booking[int(tx.booking_id)].append(tx)

    redemption_rows = (
        PassRedemptionLog.query
        .filter(
            PassRedemptionLog.booking_id.in_(parsed_ids),
            PassRedemptionLog.is_cancelled == False,  # noqa: E712
        )
        .all()
    )
    redemptions_by_booking = defaultdict(list)
    for redemption in redemption_rows:
        if redemption.booking_id is not None:
            redemptions_by_booking[int(redemption.booking_id)].append(redemption)

    cancelled_ids = []
    skipped_ids = []
    unauthorized_ids = []
    booking_summaries = []
    refund_total = 0.0
    cancellation_fee_total = 0.0
    pass_hours_restored_total = 0.0

    terminal_statuses = {"cancelled", "canceled", "rejected", "completed", "discarded", "no_show"}
    non_cancellable_statuses = {"checked_in", "current", "started", "running", "in_progress"}
    user_pass_cache = {}
    booking_event_meta = {}

    for booking in ordered_bookings:
        booking_id = int(booking.id)

        if enforce_user_ownership and actor_user_id is not None and int(booking.user_id or 0) != int(actor_user_id):
            unauthorized_ids.append(booking_id)
            continue

        status = str(booking.status or "").strip().lower()
        if status in terminal_statuses or status in non_cancellable_statuses:
            skipped_ids.append(booking_id)
            continue

        booking_txs = tx_by_booking.get(booking_id, [])
        tx = None
        if booking_txs:
            preferred = [
                t for t in booking_txs
                if str(t.booking_type or "").strip().lower() in {"booking", "regular", "pay_at_cafe", "direct", ""}
            ]
            tx = preferred[0] if preferred else booking_txs[0]

        booked_date = resolve_booking_booked_date(booking)
        vendor_id = int(getattr(booking.game, "vendor_id", 0) or getattr(tx, "vendor_id", 0) or 0) or None
        _release_slot_for_booking(booking, vendor_id, booked_date)
        if vendor_id:
            try:
                db.session.execute(
                    text(f"""
                        UPDATE VENDOR_{int(vendor_id)}_DASHBOARD
                        SET book_status = 'cancelled'
                        WHERE book_id = :book_id
                    """),
                    {"book_id": booking_id},
                )
            except Exception as dashboard_update_err:
                current_app.logger.warning(
                    "Dashboard table cancel sync failed vendor=%s booking_id=%s err=%s",
                    vendor_id,
                    booking_id,
                    dashboard_update_err,
                )

        payment_use_case = str(getattr(tx, "payment_use_case", "") or getattr(tx, "mode_of_payment", "")).strip().lower()
        settlement_status = str(getattr(tx, "settlement_status", "")).strip().lower()
        payment_mode = str(getattr(tx, "mode_of_payment", "")).strip().lower()
        # A payment split between cash, UPI and card is one row per method.
        paid_rows = split_rows(booking_txs, tx)
        paid_amount = sum(max(_safe_float(t.amount, 0.0), 0.0) for t in paid_rows)
        if payment_mode == 'cafe_wallet':
            paid_amount = sum(max(_safe_float(t.amount,0.0),0.0) for t in booking_txs
                if t.mode_of_payment=='cafe_wallet' and t.settlement_status=='paid')

        has_pass_redemption = bool(redemptions_by_booking.get(booking_id))
        is_pass_payment = (
            payment_use_case in {"pass", "cafe_pass", "global_pass"}
            or payment_mode in {"date_pass", "hour_pass", "pass"}
            or has_pass_redemption
        )
        is_pay_at_cafe = (
            payment_use_case == "pay_at_cafe"
            or payment_mode == "pay_at_cafe"
            or settlement_status in {"pending", "unpaid", "due"}
        )

        chosen_repayment = (str(repayment_type or "").strip().lower() or None)
        if chosen_repayment not in {None, "refund", "credit", "none", "no_refund", "no-refund"}:
            raise ValueError("Unsupported repayment type")
        if chosen_repayment in {"no_refund", "no-refund"}:
            chosen_repayment = "none"
        if not chosen_repayment:
            chosen_repayment = _default_repayment_type(payment_use_case) if paid_amount > 0 else "none"
        if payment_mode == 'cafe_wallet' and chosen_repayment != 'none':
            # Return to the original cafe balance; never silently transfer to global wallet.
            chosen_repayment = 'refund'
        if paid_amount <= 0:
            chosen_repayment = "none"
        if is_pay_at_cafe and settlement_status in {"pending", "unpaid", "due"}:
            chosen_repayment = "none"

        cancellation_fee = (
            _resolve_cancellation_fee(
                booking=booking,
                paid_amount=paid_amount,
                is_pay_at_cafe=is_pay_at_cafe,
                is_pass_payment=is_pass_payment,
            )
            if apply_cancellation_fee and chosen_repayment != "none"
            else 0.0
        )
        refundable_amount = paid_amount if chosen_repayment != "none" else 0.0
        refund_amount = round(max(refundable_amount - cancellation_fee, 0.0), 2)
        if chosen_repayment == "credit" and refund_amount > 0:
            # Wallet schema is integer-based; normalize refund to wallet units.
            if Decimal(str(refund_amount)) != Decimal(str(refund_amount)).to_integral_value():
                raise ValueError("Hash Wallet supports whole rupees; use original-payment refund for fractional amounts")
        wallet_credit_amount = 0.0

        if tx and refund_amount > 0 and chosen_repayment != "none":
            if actor_scope == "dashboard" and chosen_repayment != "credit":
                from services.cash_shift_guard import require_cash_shift
                for paid, _ in refund_shares(paid_rows, refund_amount):
                    require_cash_shift(tx.vendor_id, paid.mode_of_payment)  # cash handed back from the drawer
            for paid, share in refund_shares(paid_rows, refund_amount):
                refund_tx = Transaction(
                    booking_id=booking.id,
                    vendor_id=tx.vendor_id,
                    user_id=booking.user_id,
                    booked_date=booked_date,
                    booking_date=now_utc.date(),
                    booking_time=now_utc.time(),
                    user_name=f"{tx.user_name} {chosen_repayment.upper()}-{paid.id}",
                    original_amount=-share,
                    discounted_amount=0,
                    amount=-share,
                    mode_of_payment=paid.mode_of_payment,
                    payment_use_case=paid.payment_use_case,
                    booking_type=chosen_repayment,
                    settlement_status="processed" if chosen_repayment == "credit" else "pending",
                    source_channel=actor_source,
                    initiated_by_staff_id=actor["staff_id"],
                    initiated_by_staff_name=actor["staff_name"],
                    initiated_by_staff_role=actor["staff_role"],
                    app_fee_amount=0.0,
                )
                db.session.add(refund_tx)
            refund_total += refund_amount

            if payment_mode == 'cafe_wallet':
                from services.cafe_booking_wallet import move
                move(tx.vendor_id,booking.user_id,booking_id,refund_amount,refund=True)
                refund_tx.settlement_status = 'processed'

            if chosen_repayment == "credit":
                wallet_credit_amount = float(
                    _credit_wallet_for_cancellation(
                        user_id=int(booking.user_id),
                        booking_id=booking_id,
                        amount=refund_amount,
                    )
                )

        if tx and cancellation_fee > 0:
            fee_tx = Transaction(
                booking_id=booking.id,
                vendor_id=tx.vendor_id,
                user_id=booking.user_id,
                booked_date=booked_date,
                booking_date=now_utc.date(),
                booking_time=now_utc.time(),
                user_name=f"{tx.user_name} CANCELLATION_FEE-{tx.id}",
                original_amount=cancellation_fee,
                discounted_amount=0,
                amount=cancellation_fee,
                mode_of_payment=tx.mode_of_payment,
                payment_use_case="cancellation_fee",
                booking_type="cancellation_fee",
                settlement_status="processed",
                source_channel=actor_source,
                initiated_by_staff_id=actor["staff_id"],
                initiated_by_staff_name=actor["staff_name"],
                initiated_by_staff_role=actor["staff_role"],
                app_fee_amount=0.0,
            )
            db.session.add(fee_tx)
            cancellation_fee_total += cancellation_fee

        restored_hours = 0.0
        for redemption in redemptions_by_booking.get(booking_id, []):
            if redemption.is_cancelled:
                continue
            user_pass = user_pass_cache.get(int(redemption.user_pass_id))
            if user_pass is None:
                user_pass = (
                    db.session.query(UserPass)
                    .filter(UserPass.id == int(redemption.user_pass_id))
                    .with_for_update()
                    .first()
                )
                user_pass_cache[int(redemption.user_pass_id)] = user_pass
            if user_pass:
                user_pass.remaining_hours = Decimal(str(_safe_float(user_pass.remaining_hours, 0.0) + _safe_float(redemption.hours_deducted, 0.0)))
                if not user_pass.is_active and _safe_float(user_pass.remaining_hours, 0.0) > 0:
                    if not user_pass.valid_to or user_pass.valid_to >= datetime.now(IST).date():
                        user_pass.is_active = True
            redemption.is_cancelled = True
            redemption.cancelled_at = datetime.now(IST)
            redemption.notes = _append_cancellation_note(redemption.notes, reason or "Booking cancelled")
            restored_hours += _safe_float(redemption.hours_deducted, 0.0)

        pass_hours_restored_total += restored_hours

        booking.status = "cancelled"
        booking.updated_at = now_utc
        cancelled_ids.append(booking_id)

        summary = {
            "booking_id": booking_id,
            "repayment_type": chosen_repayment,
            "refund_amount": round(refund_amount, 2),
            "refund_status": "processed" if payment_mode=='cafe_wallet' and refund_amount>0 else "pending" if chosen_repayment == "refund" and refund_amount > 0 else "processed" if wallet_credit_amount > 0 else "not_required",
            "cancellation_fee": round(cancellation_fee, 2),
            "wallet_credit_amount": round(wallet_credit_amount, 2),
            "payment_use_case": payment_use_case or None,
            "is_pay_at_cafe": is_pay_at_cafe,
            "pass_hours_restored": round(restored_hours, 2),
            "status": "cancelled",
        }
        booking_summaries.append(summary)
        booking_event_meta[booking_id] = summary

    db.session.commit()
    for booking in ordered_bookings:
        _invalidate_user_bookings_cache(booking.user_id)

    socketio = current_app.extensions.get('socketio')
    for booking in ordered_bookings:
        booking_id = int(booking.id)
        if booking_id not in cancelled_ids:
            continue

        vendor_id = int(getattr(booking.game, "vendor_id", 0) or 0) or None
        booking_summary = booking_event_meta.get(booking_id, {})
        try:
            payload = {
                "booking_id": booking_id,
                "slot_id": booking.slot_id,
                "vendor_id": vendor_id,
                "user_id": booking.user_id,
                "game_id": booking.game_id,
                "status": "cancelled",
                "booking_status": "cancelled",
                "date": resolve_booking_booked_date(booking).isoformat(),
            }
            emit_booking_event(socketio, event="booking", data=payload, vendor_id=vendor_id)
        except Exception:
            current_app.logger.warning("Failed emitting booking cancel event booking_id=%s", booking.id)

        if socketio:
            update_payload = {
                "vendorId": vendor_id,
                "bookingId": booking_id,
                "event": "booking_cancelled",
                "repayment_type": booking_summary.get("repayment_type") or "none",
                "refund_total": float(booking_summary.get("refund_amount") or 0.0),
                "cancellation_fee": float(booking_summary.get("cancellation_fee") or 0.0),
                "wallet_credit_amount": float(booking_summary.get("wallet_credit_amount") or 0.0),
                "payment_use_case": booking_summary.get("payment_use_case"),
                "pass_hours_restored": float(booking_summary.get("pass_hours_restored") or 0.0),
                "reason": reason,
                "status": "cancelled",
            }
            try:
                socketio.emit(
                    "booking_payment_update",
                    update_payload,
                    to=f"vendor_{int(vendor_id)}" if vendor_id else None,
                )
            except TypeError:
                socketio.emit(
                    "booking_payment_update",
                    update_payload,
                    room=f"vendor_{int(vendor_id)}" if vendor_id else None,
                )

    return {
        "success": len(cancelled_ids) > 0,
        "message": "Booking cancelled" if cancelled_ids else "No eligible booking cancelled",
        "cancelled_ids": cancelled_ids,
        "skipped_ids": skipped_ids,
        "unauthorized_ids": unauthorized_ids,
        "refund_total": round(float(refund_total or 0.0), 2),
        "cancellation_fee_total": round(float(cancellation_fee_total or 0.0), 2),
        "pass_hours_restored_total": round(float(pass_hours_restored_total or 0.0), 2),
        "repayment_type": repayment_type or "auto",
        "reason": reason,
        "bookings": booking_summaries,
    }


@booking_blueprint.route('/bookings/cancel', methods=['POST'])
@require_vendor_permission("booking.manage")
def cancel_bookings_route():
    try:
        data = request.get_json(silent=True) or {}
        booking_ids = data.get("booking_ids") or []
        booking_id = data.get("booking_id")
        if booking_id:
            booking_ids = booking_ids or [booking_id]
        repayment_type = data.get("repayment_type")
        reason = data.get("reason")
        result = cancel_bookings_with_refund(
            booking_ids,
            repayment_type=repayment_type,
            reason=reason,
            actor_scope="dashboard",
            apply_cancellation_fee=False,
        )
        return jsonify(result), 200
    except ValueError as e:
        if getattr(e, "code", None) == "shift_required":  # cash refund with no open shift
            db.session.rollback()
            return jsonify(success=False, code="shift_required", error=str(e), message=str(e)), 409
        return jsonify({"success": False, "message": str(e)}), 404
    except Exception as e:
        current_app.logger.exception("Failed to cancel booking")
        db.session.rollback()
        return jsonify({"success": False, "message": "Failed to cancel booking", "error": str(e)}), 500


@booking_blueprint.route('/bookings/cancel/app', methods=['POST'])
@auth_required_self(decrypt_user=True)
def cancel_bookings_app_route():
    try:
        data = request.get_json(silent=True) or {}
        booking_ids = data.get("booking_ids") or []
        booking_id = data.get("booking_id")
        if booking_id:
            booking_ids = booking_ids or [booking_id]
        if not booking_ids:
            return jsonify({"success": False, "message": "booking_id or booking_ids required"}), 400

        user_id = int(g.auth_user_id)
        repayment_type = data.get("repayment_type")
        reason = data.get("reason") or "Cancelled from app"

        result = cancel_bookings_with_refund(
            booking_ids=booking_ids,
            repayment_type=repayment_type,
            reason=reason,
            actor_scope="app",
            actor_user_id=user_id,
            enforce_user_ownership=True,
            apply_cancellation_fee=True,
        )

        if not result.get("cancelled_ids"):
            if result.get("unauthorized_ids"):
                return jsonify({
                    "success": False,
                    "message": "You can cancel only your own bookings.",
                    "details": result,
                }), 403
            return jsonify({
                "success": False,
                "message": "No eligible booking cancelled.",
                "details": result,
            }), 400

        return jsonify(result), 200
    except ValueError as e:
        return jsonify({"success": False, "message": str(e)}), 404
    except Exception as e:
        current_app.logger.exception("Failed to cancel booking from app")
        db.session.rollback()
        return jsonify({"success": False, "message": "Failed to cancel booking", "error": str(e)}), 500


def mark_bookings_no_show(
    booking_ids,
    reason=None,
    actor_scope="dashboard",
    actor_user_id=None,
    enforce_user_ownership=False,
    apply_no_show_fee=True,
):
    if not booking_ids:
        raise ValueError("booking_id or booking_ids required")

    parsed_ids = []
    for booking_id in booking_ids:
        try:
            parsed_ids.append(int(booking_id))
        except (TypeError, ValueError):
            continue
    parsed_ids = list(dict.fromkeys(parsed_ids))
    if not parsed_ids:
        raise ValueError("booking_id or booking_ids required")

    actor = resolve_transaction_actor(request)
    normalized_scope = str(actor_scope or "").strip().lower()
    actor_source = normalized_scope if normalized_scope in {"app", "dashboard", "kiosk"} else actor["source_channel"]
    now_utc = datetime.utcnow()

    booking_rows = (
        Booking.query
        .options(joinedload(Booking.slot), joinedload(Booking.game))
        .filter(Booking.id.in_(parsed_ids))
        .all()
    )
    if not booking_rows:
        raise ValueError("Booking not found")

    booking_map = {int(b.id): b for b in booking_rows}
    ordered_bookings = [booking_map[booking_id] for booking_id in parsed_ids if booking_id in booking_map]

    tx_rows = (
        db.session.query(Transaction)
        .filter(Transaction.booking_id.in_(parsed_ids))
        .order_by(Transaction.id.asc())
        .all()
    )
    tx_by_booking = defaultdict(list)
    for tx in tx_rows:
        tx_by_booking[int(tx.booking_id)].append(tx)

    no_show_ids = []
    skipped_ids = []
    skipped_details = []
    unauthorized_ids = []
    booking_summaries = []
    refund_total = 0.0
    no_show_fee_total = 0.0
    writeoff_total = 0.0
    wallet_credit_total = 0.0
    booking_event_meta = {}

    terminal_statuses = {"cancelled", "canceled", "rejected", "completed", "discarded", "no_show"}
    non_no_show_statuses = {"checked_in", "current", "started", "running", "in_progress"}

    for booking in ordered_bookings:
        booking_id = int(booking.id)

        if enforce_user_ownership and actor_user_id is not None and int(booking.user_id or 0) != int(actor_user_id):
            unauthorized_ids.append(booking_id)
            continue

        status = str(booking.status or "").strip().lower()
        if status in terminal_statuses or status in non_no_show_statuses:
            skipped_ids.append(booking_id)
            skipped_details.append({
                "booking_id": booking_id,
                "reason": f"Booking status '{status or 'unknown'}' is not eligible for no-show.",
            })
            continue

        booking_txs = tx_by_booking.get(booking_id, [])
        tx = None
        if booking_txs:
            preferred = [
                t for t in booking_txs
                if str(t.booking_type or "").strip().lower() in {
                    "booking", "regular", "pay_at_cafe", "direct", "date_pass", "hour_pass", ""
                }
            ]
            tx = preferred[0] if preferred else booking_txs[0]

        booked_date = resolve_booking_booked_date(booking)
        vendor_id = int(getattr(booking.game, "vendor_id", 0) or getattr(tx, "vendor_id", 0) or 0) or None
        eligible, eligibility_reason = _is_no_show_eligible(booking, booked_date)
        if not eligible:
            skipped_ids.append(booking_id)
            skipped_details.append({
                "booking_id": booking_id,
                "reason": eligibility_reason or "Booking is not eligible for no-show.",
            })
            continue

        _release_slot_for_booking(booking, vendor_id, booked_date)
        if vendor_id:
            try:
                db.session.execute(
                    text(f"""
                        UPDATE VENDOR_{int(vendor_id)}_DASHBOARD
                        SET book_status = 'discarded'
                        WHERE book_id = :book_id
                    """),
                    {"book_id": booking_id},
                )
            except Exception as dashboard_update_err:
                current_app.logger.warning(
                    "Dashboard table no-show sync failed vendor=%s booking_id=%s err=%s",
                    vendor_id,
                    booking_id,
                    dashboard_update_err,
                )

        payment_use_case = str(getattr(tx, "payment_use_case", "") or getattr(tx, "mode_of_payment", "")).strip().lower()
        settlement_status = str(getattr(tx, "settlement_status", "")).strip().lower()
        payment_mode = str(getattr(tx, "mode_of_payment", "")).strip().lower()
        paid_rows = split_rows(booking_txs, tx)
        paid_amount = sum(max(_safe_float(t.amount, 0.0), 0.0) for t in paid_rows)

        is_pass_payment = (
            payment_use_case in {"pass", "cafe_pass", "global_pass"}
            or payment_mode in {"date_pass", "hour_pass", "pass"}
        )
        is_pay_at_cafe = (
            payment_use_case == "pay_at_cafe"
            or payment_mode == "pay_at_cafe"
            or settlement_status in {"pending", "unpaid", "due"}
        )

        no_show_fee = (
            _resolve_no_show_fee(
                paid_amount=paid_amount,
                is_pay_at_cafe=is_pay_at_cafe,
                is_pass_payment=is_pass_payment,
            )
            if apply_no_show_fee
            else 0.0
        )
        no_show_fee = min(no_show_fee, paid_amount)
        refund_amount = round(max(paid_amount - no_show_fee, 0.0), 2)
        wallet_credit_amount = 0.0
        writeoff_amount = 0.0
        repayment_type = "none"

        # Pay-at-cafe pending amount should not remain in pending pipeline when marked no-show.
        if tx and is_pay_at_cafe and settlement_status in {"pending", "unpaid", "due"}:
            writeoff_amount = round(max(paid_amount - no_show_fee, 0.0), 2)
            tx.settlement_status = "pending" if no_show_fee > 0 else "no_show_waived"
            tx.amount = round(no_show_fee, 2) if no_show_fee > 0 else 0.0
            if no_show_fee <= 0:
                tx.app_fee_amount = 0.0

            if writeoff_amount > 0:
                writeoff_tx = Transaction(
                    booking_id=booking.id,
                    vendor_id=tx.vendor_id,
                    user_id=booking.user_id,
                    booked_date=booked_date,
                    booking_date=now_utc.date(),
                    booking_time=now_utc.time(),
                    user_name=f"{tx.user_name} NO_SHOW_WRITEOFF-{tx.id}",
                    original_amount=-writeoff_amount,
                    discounted_amount=0,
                    amount=-writeoff_amount,
                    mode_of_payment=tx.mode_of_payment,
                    payment_use_case="no_show",
                    booking_type="no_show_writeoff",
                    settlement_status="processed",
                    source_channel=actor_source,
                    initiated_by_staff_id=actor["staff_id"],
                    initiated_by_staff_name=actor["staff_name"],
                    initiated_by_staff_role=actor["staff_role"],
                    app_fee_amount=0.0,
                )
                db.session.add(writeoff_tx)
                writeoff_total += writeoff_amount
        else:
            if refund_amount > 0:
                repayment_type = _default_repayment_type(payment_use_case)
                if repayment_type == "credit":
                    wallet_credit_amount = float(
                        _credit_wallet_for_cancellation(
                            user_id=int(booking.user_id),
                            booking_id=booking_id,
                            amount=refund_amount,
                        )
                    )
                    wallet_credit_total += wallet_credit_amount
                else:
                    if tx:
                        if actor_scope == "dashboard":
                            from services.cash_shift_guard import require_cash_shift
                            for paid, _ in refund_shares(paid_rows, refund_amount):
                                require_cash_shift(tx.vendor_id, paid.mode_of_payment)
                        for paid, share in refund_shares(paid_rows, refund_amount):
                            refund_tx = Transaction(
                                booking_id=booking.id,
                                vendor_id=tx.vendor_id,
                                user_id=booking.user_id,
                                booked_date=booked_date,
                                booking_date=now_utc.date(),
                                booking_time=now_utc.time(),
                                user_name=f"{tx.user_name} NO_SHOW_REFUND-{paid.id}",
                                original_amount=-share,
                                discounted_amount=0,
                                amount=-share,
                                mode_of_payment=paid.mode_of_payment,
                                payment_use_case=paid.payment_use_case,
                                booking_type="no_show_refund",
                                settlement_status="processed",
                                source_channel=actor_source,
                                initiated_by_staff_id=actor["staff_id"],
                                initiated_by_staff_name=actor["staff_name"],
                                initiated_by_staff_role=actor["staff_role"],
                                app_fee_amount=0.0,
                            )
                            db.session.add(refund_tx)
                        refund_total += refund_amount

        booking.status = "no_show"
        booking.updated_at = now_utc
        if isinstance(booking.squad_details, dict):
            next_details = dict(booking.squad_details)
            next_details["settlement_status"] = (
                str(getattr(tx, "settlement_status", "")).strip().lower()
                if tx and getattr(tx, "settlement_status", None)
                else next_details.get("settlement_status")
            )
            next_details["no_show_marked_at"] = now_utc.isoformat()
            if reason:
                next_details["no_show_reason"] = str(reason)
            booking.squad_details = next_details

        no_show_ids.append(booking_id)
        no_show_fee_total += no_show_fee

        summary = {
            "booking_id": booking_id,
            "status": "no_show",
            "repayment_type": repayment_type,
            "refund_amount": round(refund_amount, 2),
            "wallet_credit_amount": round(wallet_credit_amount, 2),
            "no_show_fee": round(no_show_fee, 2),
            "writeoff_amount": round(writeoff_amount, 2),
            "payment_use_case": payment_use_case or None,
            "is_pay_at_cafe": is_pay_at_cafe,
        }
        booking_summaries.append(summary)
        booking_event_meta[booking_id] = summary

    db.session.commit()

    socketio = current_app.extensions.get('socketio')
    for booking in ordered_bookings:
        booking_id = int(booking.id)
        if booking_id not in no_show_ids:
            continue

        vendor_id = int(getattr(booking.game, "vendor_id", 0) or 0) or None
        booking_summary = booking_event_meta.get(booking_id, {})
        try:
            payload = {
                "booking_id": booking_id,
                "slot_id": booking.slot_id,
                "vendor_id": vendor_id,
                "user_id": booking.user_id,
                "game_id": booking.game_id,
                "status": "no_show",
                "booking_status": "discarded",
                "date": resolve_booking_booked_date(booking).isoformat(),
            }
            emit_booking_event(socketio, event="booking", data=payload, vendor_id=vendor_id)
        except Exception:
            current_app.logger.warning("Failed emitting booking no_show event booking_id=%s", booking.id)

        if socketio:
            update_payload = {
                "vendorId": vendor_id,
                "bookingId": booking_id,
                "event": "booking_no_show",
                "status": "no_show",
                "booking_status": "discarded",
                "no_show_fee": float(booking_summary.get("no_show_fee") or 0.0),
                "refund_total": float(booking_summary.get("refund_amount") or 0.0),
                "wallet_credit_amount": float(booking_summary.get("wallet_credit_amount") or 0.0),
                "writeoff_amount": float(booking_summary.get("writeoff_amount") or 0.0),
                "repayment_type": booking_summary.get("repayment_type") or "none",
                "payment_use_case": booking_summary.get("payment_use_case"),
                "reason": reason,
            }
            try:
                socketio.emit(
                    "booking_payment_update",
                    update_payload,
                    to=f"vendor_{int(vendor_id)}" if vendor_id else None,
                )
            except TypeError:
                socketio.emit(
                    "booking_payment_update",
                    update_payload,
                    room=f"vendor_{int(vendor_id)}" if vendor_id else None,
                )

    return {
        "success": len(no_show_ids) > 0,
        "message": "Booking marked as no-show" if no_show_ids else "No eligible booking marked as no-show",
        "no_show_ids": no_show_ids,
        "skipped_ids": skipped_ids,
        "skipped_details": skipped_details,
        "unauthorized_ids": unauthorized_ids,
        "refund_total": round(float(refund_total or 0.0), 2),
        "wallet_credit_total": round(float(wallet_credit_total or 0.0), 2),
        "no_show_fee_total": round(float(no_show_fee_total or 0.0), 2),
        "writeoff_total": round(float(writeoff_total or 0.0), 2),
        "reason": reason,
        "bookings": booking_summaries,
    }


@booking_blueprint.route('/bookings/no-show', methods=['POST'])
def mark_bookings_no_show_route():
    try:
        data = request.get_json(silent=True) or {}
        booking_ids = data.get("booking_ids") or []
        booking_id = data.get("booking_id")
        if booking_id:
            booking_ids = booking_ids or [booking_id]
        reason = data.get("reason") or "Marked as no-show from dashboard"
        result = mark_bookings_no_show(
            booking_ids=booking_ids,
            reason=reason,
            actor_scope="dashboard",
            apply_no_show_fee=True,
        )
        if not result.get("no_show_ids"):
            return jsonify({"success": False, "message": "No eligible booking marked as no-show", "details": result}), 400
        return jsonify(result), 200
    except ValueError as e:
        if getattr(e, "code", None) == "shift_required":  # cash refund with no open shift
            db.session.rollback()
            return jsonify(success=False, code="shift_required", error=str(e), message=str(e)), 409
        return jsonify({"success": False, "message": str(e)}), 404
    except Exception as e:
        current_app.logger.exception("Failed to mark booking as no-show")
        db.session.rollback()
        return jsonify({"success": False, "message": "Failed to mark no-show", "error": str(e)}), 500


@booking_blueprint.route('/bookings/no-show/app', methods=['POST'])
@auth_required_self(decrypt_user=True)
def mark_bookings_no_show_app_route():
    try:
        data = request.get_json(silent=True) or {}
        booking_ids = data.get("booking_ids") or []
        booking_id = data.get("booking_id")
        if booking_id:
            booking_ids = booking_ids or [booking_id]
        if not booking_ids:
            return jsonify({"success": False, "message": "booking_id or booking_ids required"}), 400

        user_id = int(g.auth_user_id)
        reason = data.get("reason") or "Marked as no-show from app"

        result = mark_bookings_no_show(
            booking_ids=booking_ids,
            reason=reason,
            actor_scope="app",
            actor_user_id=user_id,
            enforce_user_ownership=True,
            apply_no_show_fee=True,
        )

        if not result.get("no_show_ids"):
            if result.get("unauthorized_ids"):
                return jsonify({
                    "success": False,
                    "message": "You can mark no-show only for your own bookings.",
                    "details": result,
                }), 403
            return jsonify({
                "success": False,
                "message": "No eligible booking marked as no-show.",
                "details": result,
            }), 400

        return jsonify(result), 200
    except ValueError as e:
        return jsonify({"success": False, "message": str(e)}), 404
    except Exception as e:
        current_app.logger.exception("Failed to mark booking as no-show from app")
        db.session.rollback()
        return jsonify({"success": False, "message": "Failed to mark no-show", "error": str(e)}), 500




        
        # Add this route to get complete booking details including extra services

@booking_blueprint.route('/booking/<int:booking_id>/details', methods=['GET', 'OPTIONS'])
def get_booking_details(booking_id):
    # Handle CORS preflight request
    if request.method == 'OPTIONS':
        response = make_response()
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type,Authorization")
        response.headers.add("Access-Control-Allow-Methods", "GET,PUT,POST,DELETE,OPTIONS")
        return response
        
    try:
        current_app.logger.info(f"Fetching details for booking {booking_id}")
        
        # ✅ FIX: Updated eager loading with correct relationship names
        booking = (
            Booking.query
            .options(
                # Fixed: Use 'extra_service_menu' instead of 'menu_item'
                joinedload(Booking.booking_extra_services).joinedload(BookingExtraService.extra_service_menu).joinedload('category'),
                joinedload(Booking.game),
                joinedload(Booking.slot),
                joinedload(Booking.user).joinedload('contact_info'),
                joinedload(Booking.game).joinedload('console')
            )
            .filter(Booking.id == booking_id)
            .first()
        )
        
        # Booking ids are easy to guess and this names the customer and their phone. Same answer
        # for a missing booking and for another cafe's.
        cafe_id = token_vendor_id()
        if cafe_id is None:
            return jsonify({"success": False, "message": "Please sign in again."}), 401
        if not booking or not booking.game or booking.game.vendor_id != cafe_id:
            return jsonify({"success": False, "message": "Booking not found"}), 404
        
        # ✅ REMOVED: Status check so modal can show existing meals even for non-confirmed bookings
        # if booking.status != "confirmed":
        #     return jsonify({"message": "Booking is not confirmed yet"}), 400
        
        user = booking.user
        contact_info = user.contact_info if user else None
        slot = booking.slot
        game = booking.game
        console = getattr(game, 'console', None)
        
        transactions = (
            Transaction.query.filter(Transaction.booking_id == booking.id).all()
        )
        squad_members = (
            BookingSquadMember.query
            .filter(BookingSquadMember.booking_id == booking.id)
            .order_by(BookingSquadMember.member_position.asc())
            .all()
        )
        
        base_price = sum(t.amount for t in transactions if t.booking_type == 'direct')
        extra_services_price = 0
        extra_services_list = []
        
        # ✅ FIX: Use correct relationship name 'extra_service_menu'
        for bes in booking.booking_extra_services:
            item = bes.extra_service_menu  # Changed from bes.menu_item to bes.extra_service_menu
            category = getattr(item, 'category', None)
            extra_services_list.append({
                "id": bes.id,
                "menu_item_id": bes.menu_item_id,
                "menu_item_name": item.name if item else "Unknown",
                "category_name": category.name if category else "Unknown",
                "quantity": bes.quantity,
                "unit_price": float(bes.unit_price),
                "total_price": float(bes.total_price)
            })
            extra_services_price += bes.total_price
        
        # ✅ ENHANCED: Include additional meals transactions
        extra_controller_price = sum(t.amount for t in transactions if t.booking_type == 'extra_controller')
        additional_meals_price = sum(t.amount for t in transactions if t.booking_type == 'additional_meals')
        total_amount = base_price + extra_services_price + extra_controller_price + additional_meals_price
        
        # Format slot times nicely
        def format_time(t):
            if t:
                return t.strftime('%I:%M %p')
            return 'N/A'
        
        response = {
            "booking_id": booking.id,
            "status": booking.status,
            "squad_details": booking.squad_details or {},
            "squad_members": [member.to_dict() for member in squad_members],
            "user": {
                "id": user.id if user else None,
                "name": user.name if user else "Unknown",
                "email": contact_info.email if contact_info else None,
                "phone": contact_info.phone if contact_info else None
            },
            "game": {
                "id": game.id if game else None,
                "name": game.game_name if game else "Unknown",
                "vendor_id": game.vendor_id if game else None
            },
            "console": {
                "id": console.id if console else None,
                "model_number": console.model_number if console else "Unknown"
            },
            "slot": {
                "id": slot.id if slot else None,
                "start_time": format_time(getattr(slot, 'start_time', None)),
                "end_time": format_time(getattr(slot, 'end_time', None))
            },
            "pricing": {
                "base_price": float(base_price),
                "extra_services_price": float(extra_services_price),
                "extra_controller_price": float(extra_controller_price),
                "additional_meals_price": float(additional_meals_price),  # ✅ NEW: Added this
                "total_amount": float(total_amount)
            },
            "extra_services": extra_services_list,
            "transactions": [
                {
                    "id": t.id,
                    "original_amount": float(t.original_amount),
                    "discounted_amount": float(t.discounted_amount),
                    "final_amount": float(t.amount),
                    "mode_of_payment": t.mode_of_payment,
                    "booking_type": t.booking_type,
                    "settlement_status": t.settlement_status
                } for t in transactions
            ]
        }
        
        current_app.logger.info(f"✅ Successfully retrieved booking details for {booking_id} with {len(extra_services_list)} extra services")
        return jsonify({"success": True, "booking": response}), 200

    except Exception as ex:
        current_app.logger.error(f"❌ Error fetching booking details {booking_id}: {ex}")
        import traceback
        current_app.logger.error(f"❌ Traceback: {traceback.format_exc()}")
        return jsonify({"success": False, "error": str(ex)}), 500

        # Quick validation route for menu items

@booking_blueprint.route('/vendor/<int:vendor_id>/validate-meals', methods=['POST'])
def validate_selected_meals(vendor_id):
    """Validate selected meals and return pricing info"""
    try:
        data = request.json
        selected_meals = data.get('selectedMeals', [])
        
        if not selected_meals:
            return jsonify({
                'success': True,
                'total_cost': 0,
                'validated_meals': []
            }), 200

        validated_meals = []
        total_cost = 0

        for meal in selected_meals:
            menu_item_id = meal.get('menu_item_id')
            try:
                quantity = int(meal.get('quantity', 1) or 1)
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'Meal quantity must be a valid integer'}), 400

            menu_item = db.session.query(ExtraServiceMenu).join(
                ExtraServiceCategory
            ).filter(
                ExtraServiceMenu.id == menu_item_id,
                ExtraServiceCategory.vendor_id == vendor_id,
                ExtraServiceMenu.is_active == True,
                ExtraServiceCategory.is_active == True
            ).first()

            if not menu_item:
                return jsonify({
                    'success': False,
                    'error': f'Menu item {menu_item_id} not found or inactive'
                }), 400

            item_total = menu_item.price * quantity
            total_cost += item_total

            validated_meals.append({
                'menu_item_id': menu_item.id,
                'name': menu_item.name,
                'category': menu_item.category.name,
                'unit_price': float(menu_item.price),
                'quantity': quantity,
                'total_price': float(item_total)
            })

        return jsonify({
            'success': True,
            'total_cost': float(total_cost),
            'validated_meals': validated_meals
        }), 200

    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

# Get vendor's booking statistics including meals
@booking_blueprint.route('/vendor/<int:vendor_id>/booking-stats', methods=['GET'])
def get_vendor_booking_stats(vendor_id):
    """Get booking statistics including extra services revenue"""
    try:
        from datetime import datetime, timedelta
        from sqlalchemy import func, and_

        # Date range (last 30 days)
        end_date = datetime.now().date()
        start_date = end_date - timedelta(days=30)

        # Get booking statistics
        booking_stats = db.session.query(
            func.count(Booking.id).label('total_bookings'),
            func.count(func.distinct(Booking.user_id)).label('unique_customers')
        ).join(AvailableGame).filter(
            AvailableGame.vendor_id == vendor_id,
            Booking.status == 'confirmed'
        ).first()

        # Get extra services statistics
        extra_services_stats = db.session.query(
            func.count(BookingExtraService.id).label('total_extra_services'),
            func.sum(BookingExtraService.total_price).label('total_extra_revenue'),
            func.count(func.distinct(BookingExtraService.menu_item_id)).label('unique_items_ordered')
        ).join(Booking).join(AvailableGame).filter(
            AvailableGame.vendor_id == vendor_id,
            Booking.status == 'confirmed'
        ).first()

        # Most popular menu items
        popular_items = db.session.query(
            ExtraServiceMenu.name,
            ExtraServiceCategory.name.label('category_name'),
            func.sum(BookingExtraService.quantity).label('total_quantity'),
            func.sum(BookingExtraService.total_price).label('total_revenue')
        ).join(BookingExtraService).join(Booking).join(AvailableGame).join(
            ExtraServiceCategory, ExtraServiceMenu.category_id == ExtraServiceCategory.id
        ).filter(
            AvailableGame.vendor_id == vendor_id,
            Booking.status == 'confirmed'
        ).group_by(
            ExtraServiceMenu.id, ExtraServiceMenu.name, ExtraServiceCategory.name
        ).order_by(func.sum(BookingExtraService.quantity).desc()).limit(5).all()

        return jsonify({
            'success': True,
            'stats': {
                'bookings': {
                    'total_bookings': booking_stats.total_bookings or 0,
                    'unique_customers': booking_stats.unique_customers or 0
                },
                'extra_services': {
                    'total_orders': extra_services_stats.total_extra_services or 0,
                    'total_revenue': float(extra_services_stats.total_extra_revenue or 0),
                    'unique_items_ordered': extra_services_stats.unique_items_ordered or 0
                },
                'popular_items': [
                    {
                        'name': item.name,
                        'category': item.category_name,
                        'total_quantity': item.total_quantity,
                        'total_revenue': float(item.total_revenue)
                    }
                    for item in popular_items
                ]
            }
        }), 200

    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

def _overtime_squad_multiplier(booking, vendor_id):
    """How many times /extraBooking multiplies a slot-rate overtime amount:
    PC squads pay per player, every other booking once."""
    details = booking.squad_details if isinstance(booking.squad_details, dict) else {}
    try:
        count = max(int(details.get("player_count") or details.get("playerCount") or 1), 1)
    except (TypeError, ValueError):
        count = 1
    game = AvailableGame.query.filter_by(id=booking.game_id, vendor_id=int(vendor_id)).first()
    name = str(getattr(game, "game_name", "") or "")
    return count if count > 1 and _requires_multi_console_units(name, vendor_id=vendor_id) else 1


def _overtime_controllers_per_hour(booking, vendor_id):
    """Hourly price of the extra controllers charged on this booking, when the cafe
    charges controllers per hour. 0 when they are hired once per session, included
    in the rate card, or not priced."""
    details = booking.squad_details if isinstance(booking.squad_details, dict) else {}
    try:
        quantity = details.get("applied_extra_controller_qty")
        if quantity is None and details.get("pricing_mode") == "controller_pricing" and not details.get("desk_pricing"):
            # App bookings charge one controller per extra player without storing the count.
            quantity = int(details.get("player_count") or 1) - 1
        quantity = min(64, max(0, int(quantity or 0)))
    except (TypeError, ValueError):
        quantity = 0
    if not quantity:
        return 0.0
    from services.controller_charge import PER_HOUR, charge_mode
    if charge_mode(db.session, vendor_id, booking.game_id) != PER_HOUR:
        return 0.0
    return float(calculate_extra_controller_fare(int(vendor_id), booking.game_id, quantity, 60) or 0.0)


@booking_blueprint.route('/booking/<int:booking_id>/overtime-quote', methods=['GET'])
@require_vendor_permission("booking.manage")
def booking_overtime_quote(booking_id):
    """Overtime the desk should collect now, priced on the server."""
    from services.overtime_quote import quote as overtime_quote, parse_left, parse_played_until, OvertimeError
    booking = Booking.query.filter_by(id=booking_id).first()
    if not booking:
        return jsonify(success=False,message='Booking not found'),404
    try:
        result = overtime_quote(db.session, int(g.vendor_id), booking, console_id=request.args.get('console_id'),
                                played_until=parse_played_until(request.args.get('played_until')),
                                left=parse_left(request.args.get('left')),
                                squad_multiplier=_overtime_squad_multiplier(booking, int(g.vendor_id)),
                                controllers_per_hour=_overtime_controllers_per_hour(booking, int(g.vendor_id)))
    except OvertimeError as exc:
        return jsonify(success=False,message=exc.message),exc.status
    response = jsonify(success=True,quote=result)
    response.headers['Cache-Control'] = 'no-store'
    return response,200


@booking_blueprint.route('/extraBooking', methods=['POST'])
@require_vendor_permission("booking.manage")
def extra_booking():
    """
    Records extra booking (time extended) played by the user in a gaming cafe, with waive-off functionality.
    """
    try:
        data = request.get_json(silent=True) or {}

        # With booking_id the amount is priced on the server and a client amount
        # is ignored. The older call without booking_id still sends one.
        required_fields = ["consoleNumber", "consoleType", "date", "slotId", "userId", "username", "gameId", "modeOfPayment", "vendorId"]
        if not all(data.get(field) is not None for field in required_fields):
            return jsonify({"message": "Missing required fields"}), 400

        console_number = data["consoleNumber"]
        console_type = data["consoleType"]
        booked_date = None if data.get("booking_id") is not None else datetime.strptime(data["date"], "%Y-%m-%d").date()
        slot_id = int(data["slotId"])
        user_id = int(data["userId"])
        username = data["username"]
        amount = float(data.get("amount") or 0)
        game_id = int(data["gameId"])
        mode_of_payment = str(data["modeOfPayment"]).strip().lower()
        if mode_of_payment not in {'cash', 'card', 'upi', 'pay_at_cafe', 'monthly_credit', 'pending', 'unpaid'}:
            return jsonify(message='Unsupported desk payment method'), 400

        vendor_id = int(data["vendorId"])
        if vendor_id != int(g.vendor_id):
            return jsonify(message="Booking does not belong to this cafe"), 403
        from services.cash_shift_guard import cash_shift_block
        blocked = cash_shift_block(vendor_id, mode_of_payment)
        if blocked:
            return blocked
        waive_off_amount = float(data.get("waiveOffAmount", 0.0))
        reference_id = data.get("reference_id")

        actor = resolve_transaction_actor(request, default_source="dashboard")
        payment_use_case = normalize_payment_use_case(mode_of_payment, actor["source_channel"])
        settlement_status = resolve_settlement_status(payment_use_case)
        credit_account = None
        if payment_use_case == "monthly_credit":
            credit_account = MonthlyCreditAccount.query.filter_by(
                vendor_id=vendor_id,
                user_id=user_id,
                is_active=True
            ).with_for_update().first()
            if not credit_account:
                return jsonify({
                    "success": False,
                    "message": "Monthly credit account not configured for this customer."
                }), 400

        user = db.session.query(User).filter_by(id=user_id).first()
        slot = db.session.query(Slot).filter_by(id=slot_id).first()
        if not user or not slot:
            return jsonify({"message": "User or slot not found"}), 404

        runtime_game = AvailableGame.query.filter_by(id=game_id,vendor_id=vendor_id).first()
        if not runtime_game or int(slot.gaming_type_id) != game_id:
            return jsonify(message='Slot does not belong to this cafe and console type'), 400
        # Extra charges reuse the booking for this date, rather than a booking
        # with the same daily template from an unrelated visit.
        requested_booking_id = data.get('booking_id')
        if requested_booking_id is not None:
            primary_booking = Booking.query.filter_by(id=int(requested_booking_id)).populate_existing().with_for_update().first()
            if not primary_booking or (primary_booking.user_id,primary_booking.game_id,primary_booking.slot_id) != (user_id,game_id,slot_id):
                return jsonify(message='Session booking does not match this charge'),400
            original_day = db.session.query(func.min(Transaction.booked_date)).filter_by(booking_id=primary_booking.id,vendor_id=vendor_id).scalar()
            if not original_day:
                return jsonify(message='Session booking date could not be verified'),409
            booked_date = original_day
        else:
            primary_id = db.session.execute(text("""SELECT b.id FROM bookings b
                WHERE b.slot_id=:slot AND b.game_id=:game AND b.user_id=:user
                  AND b.status IN ('confirmed','checked_in','completed','extra','pending_verified','pending_acceptance')
                  AND COALESCE(NULLIF(b.squad_details->>'booked_date','')::date,
                      (SELECT MIN(t.booked_date) FROM transactions t WHERE t.booking_id=b.id))=:day
                ORDER BY b.id DESC LIMIT 1 FOR UPDATE OF b"""),
                {'slot':slot_id,'game':game_id,'user':user_id,'day':booked_date}).scalar()
            primary_booking = Booking.query.filter_by(id=primary_id).populate_existing().first() if primary_id else None
        kiosk_transfer = round_off = False
        if primary_booking and reference_id:
            existing = Transaction.query.filter_by(booking_id=primary_booking.id,vendor_id=vendor_id,reference_id=reference_id,booking_type='extra').first()
            if existing:
                return jsonify(success=True,message='Overtime charge already recorded'),200
        # New kiosk runtime has one metered extension invoice. Legacy client
        # amounts must not create a second overtime charge for that session.
        if primary_booking and db.session.execute(text("SELECT to_regclass('kiosk_runtime_sessions')")).scalar():
            managed = db.session.execute(text("""SELECT r.id FROM kiosk_runtime_sessions r JOIN consoles c ON c.id=r.console_id
                WHERE r.vendor_id=:vendor AND source_kind='booking'
                  AND (source_id=:booking OR booking_ids::jsonb @> to_jsonb(CAST(:bid AS integer)))
                  AND (CAST(r.console_id AS text)=:console OR CAST(c.console_number AS text)=:console)
                LIMIT 1"""), {'vendor':vendor_id,'booking':str(primary_booking.id),'bid':primary_booking.id,'console':str(console_number)}).scalar()
            if managed and data.get('kiosk_transfer'):
                # PC extra time the session engine moved to this booking's bill
                # (method booking_bill) is charged here, once, for credit or UPI QR.
                transferred = db.session.execute(text("""SELECT COALESCE(SUM(amount),0) FROM kiosk_session_receipts
                    WHERE runtime_id=:rid AND method='booking_bill'"""), {'rid': managed}).scalar() or 0
                if int(transferred) <= 0:
                    return jsonify(success=False,message='No PC extra time was moved to this bill. Refresh and try again.'),409
                amount = int(transferred) / 100.0
                reference_id = f"kiosk-transfer-{managed}"
                kiosk_transfer = True
                if Transaction.query.filter_by(booking_id=primary_booking.id,vendor_id=vendor_id,reference_id=reference_id,booking_type='extra').first():
                    return jsonify(success=True,message='PC extra time already on this bill'),200
            elif managed:
                return jsonify(success=False,code='managed_extension_settlement',runtime_id=managed,
                    message='Use the server session extension settlement; this time is already metered.'),409
        if requested_booking_id is not None and not kiosk_transfer:
            from services.overtime_quote import quote as overtime_quote, parse_left, parse_played_until, OvertimeError
            try:
                left = parse_left(data.get('left'))
                priced = overtime_quote(db.session, vendor_id, primary_booking, console_id=console_number,
                                        played_until=parse_played_until(data.get('played_until')), left=left,
                                        squad_multiplier=_overtime_squad_multiplier(primary_booking, vendor_id),
                                        controllers_per_hour=_overtime_controllers_per_hour(primary_booking, vendor_id))
            except OvertimeError as exc:
                return jsonify(success=False,message=exc.message),exc.status
            if priced['needs_end_time'] and not data.get('confirm_full_overtime'):
                return jsonify(success=False,code='overtime_needs_end_time',quote=priced,
                    message='This session ran more than 3 hours past its end. Confirm when play really ended.'),409
            amount = float(priced['amount'])
            if amount <= 0:
                if left:
                    from services.player_checkout import note_left
                    note_left(vendor_id, primary_booking.id, left, str(reference_id or uuid.uuid4()), actor)
                    db.session.commit()
                return jsonify(success=True,message='No overtime to charge',overtime_quote=priced,booking_id=primary_booking.id),200
            if data.get('round_off') is True:
                # Cafe setting: staff may leave a few extra minutes uncharged. Recorded in
                # full with the same discount, so it is never billed at the next check out.
                if not priced['can_round_off']:
                    return jsonify(success=False,code='round_off_not_allowed',overtime_quote=priced,
                        message='This extra time is over your round off limit. Refresh the bill and try again.'
                        if priced['round_off_limit_minutes'] else 'Round off is switched off at your cafe.'),409
                round_off = True
                mode_of_payment = payment_use_case = 'free'
                settlement_status = 'completed'
                credit_account = None
        elif amount <= 0:
            return jsonify(message='Missing required fields'),400
        else:
            priced = None
        created_booking = primary_booking is None
        if created_booking:
            from services.slot_capacity import reserve_slot
            reserve_slot(db.session,vendor_id,slot_id,booked_date)
            primary_booking = Booking(slot_id=slot_id,game_id=game_id,user_id=user_id,status='extra',
                squad_details={'slot_units':1,'booked_date':booked_date.isoformat()})
            db.session.add(primary_booking)
            db.session.flush()

        squad_details = primary_booking.squad_details if isinstance(primary_booking.squad_details, dict) else {}
        runtime_game = (
            AvailableGame.query.filter_by(id=int(game_id), vendor_id=int(vendor_id)).first()
            if game_id is not None else None
        )
        runtime_console_name = str(getattr(runtime_game, "game_name", "") or "")
        runtime_console_group = _resolve_console_group(runtime_console_name, vendor_id=vendor_id)
        squad_player_count = int(squad_details.get("player_count") or squad_details.get("playerCount") or 1)
        is_pc_squad = bool(
            _requires_multi_console_units(runtime_console_name, vendor_id=vendor_id)
            and squad_player_count > 1
            and (squad_details.get("enabled") is True or squad_player_count > 1)
        )
        effective_multiplier = max(squad_player_count, 1) if is_pc_squad else 1
        if priced and priced.get('amount_covers_squad'):
            # Priced from the cafe's rate card for the whole squad already.
            effective_multiplier = 1

        # Frontend sends overtime amount at per-player rate.
        # For PC squad, apply to full squad so billing remains transparent and complete.
        original_amount = amount * effective_multiplier
        discounted_amount = original_amount if round_off else waive_off_amount
        final_amount = max(original_amount - discounted_amount, 0.0)
        app_fee_amount = resolve_app_fee_amount(
            final_amount,
            data,
            source_channel=actor["source_channel"],
        )
        if credit_account:
            credit_limit_error = validate_monthly_credit_capacity(credit_account, final_amount)
            if credit_limit_error:
                return jsonify(credit_limit_error), 400
        gst = calculate_gst_breakdown(vendor_id, final_amount)

        transaction = Transaction(
            booking_id=primary_booking.id,
            vendor_id=vendor_id,
            user_id=user_id,
            booked_date=booked_date,
            booking_date=datetime.utcnow().date(),
            booking_time=datetime.utcnow().time(),
            user_name=username,
            original_amount=original_amount,
            discounted_amount=discounted_amount,
            amount=final_amount,
            mode_of_payment=mode_of_payment,
            payment_use_case=payment_use_case,
            booking_type="extra",
            settlement_status=settlement_status,
            source_channel=actor["source_channel"],
            initiated_by_staff_id=actor["staff_id"],
            initiated_by_staff_name=actor["staff_name"],
            initiated_by_staff_role=actor["staff_role"],
            base_amount=final_amount,
            meals_amount=0.0,
            controller_amount=0.0,
            waive_off_amount=discounted_amount,
            app_fee_amount=float(app_fee_amount or 0.0),
            taxable_amount=gst["taxable_amount"],
            gst_rate=gst["gst_rate"],
            cgst_amount=gst["cgst_amount"],
            sgst_amount=gst["sgst_amount"],
            igst_amount=gst["igst_amount"],
            total_with_tax=gst["total_with_tax"],
            reference_id=reference_id,
        )
        db.session.add(transaction)

        if is_pc_squad:
            updated_squad = dict(squad_details)
            ledger = updated_squad.get("extra_session_ledger")
            if not isinstance(ledger, list):
                ledger = []
            ledger.append({
                "recorded_at": datetime.utcnow().isoformat(),
                "slot_id": int(slot_id),
                "console_group": runtime_console_group or "unknown",
                "player_count": int(effective_multiplier),
                "per_player_amount": round(float(amount), 2),
                "original_amount": round(float(original_amount), 2),
                "waive_off_amount": round(float(discounted_amount), 2),
                "final_amount": round(float(final_amount), 2),
                "transaction_id_preview": None,
                "recorded_by": actor["source_channel"],
            })
            updated_squad["extra_session_ledger"] = ledger
            updated_squad["last_extra_charge_amount"] = round(float(final_amount), 2)
            updated_squad["last_extra_charge_multiplier"] = int(effective_multiplier)
            primary_booking.squad_details = updated_squad

        db.session.flush()
        if is_pc_squad and isinstance(primary_booking.squad_details, dict):
            updated_squad = dict(primary_booking.squad_details)
            ledger = updated_squad.get('extra_session_ledger')
            if isinstance(ledger,list) and ledger:
                ledger[-1]['transaction_id_preview'] = int(transaction.id)
                updated_squad['extra_session_ledger'] = ledger
                primary_booking.squad_details = updated_squad
        if created_booking:
            BookingService.insert_into_vendor_dashboard_table(transaction.id,console_number,commit=False)
        BookingService.insert_into_vendor_promo_table(transaction.id,console_number,commit=False)
        if priced and not is_pc_squad and (left or squad_details.get("player_leaves")):
            # Each player's part of it, for the minutes they stayed.
            from services.player_checkout import note_left
            note_left(vendor_id, primary_booking.id, left, str(reference_id or uuid.uuid4()), actor, transaction.id, priced)
        db.session.commit()

        if round_off:
            # Nothing to pay, so no "extra time" mail to the gamer.
            from services.staff_activity import describe
            describe('booking.time_rounded_off', booking_id=primary_booking.id,
                     minutes=(priced['overtime_seconds'] + 30) // 60, amount=int(round(original_amount * 100)))
            return jsonify(success=True, message='Extra time rounded off', booking_id=primary_booking.id,
                           transaction_id=transaction.id, rounded_off_amount=round(float(original_amount), 2),
                           financial_summary=compute_booking_financial_summary(primary_booking.id)), 201

        gamer_email = user.contact_info.email if user and user.contact_info else "no-reply@example.com"

        if not slot or not slot.start_time or not slot.end_time:
            slot_time_str = "N/A"
        else:
            slot_time_str = f"{slot.start_time.strftime('%-I:%M %p')} to {slot.end_time.strftime('%-I:%M %p')}"

        # Send the extra booking email
        extra_booking_time_mail(
            username=username,
            user_email=gamer_email,
            booked_date=booked_date.strftime("%Y-%m-%d"),
            slot_time=slot_time_str,
            console_type=console_type,
            console_number=console_number,
            amount=final_amount,  # Use final_amount after waive-off
            mode_of_payment=mode_of_payment,
            app_fee_amount=float(app_fee_amount or 0.0),
        )

        summary = compute_booking_financial_summary(primary_booking.id)

        return jsonify({
            "message": "Extra booking recorded successfully",
            "booking_id": primary_booking.id,
            "transaction_id": transaction.id,
            "payment_status": {
                "label": "Extra Payment Required" if summary["amount_due"] > 0 else "Settled",
                "amount_paid": summary["amount_paid"],
                "amount_due": summary["amount_due"],
                "total_charged": summary["total_charged"],
            },
            "session_notice": f"The session for {username} on {console_type} #{console_number} has exceeded the allotted time.",
            "financial_summary": summary,
            "squad_charge": {
                "is_pc_squad": is_pc_squad,
                "player_count": int(effective_multiplier),
                "per_player_amount": round(float(amount), 2),
                "charged_original_amount": round(float(original_amount), 2),
                "charged_final_amount": round(float(final_amount), 2),
            }
        }), 201

    except ValueError as error:
        db.session.rollback()
        return jsonify(message=str(error)), 409

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error recording extra booking: {str(e)}")
        return jsonify({"message": "Failed to record extra booking", "error": str(e)}), 500

@booking_blueprint.route('/getAllBooking/vendor/<int:vendor_id>/<string:date>/', methods=['GET'])
def get_all_booking(vendor_id, date):
    """
    Retrieves all booking details for a given vendor from the given date onwards.
    """
    try:
        current_app.logger.info("Fetching all bookings for vendor_id=%s from date=%s onwards", vendor_id, date)

        # Convert date format (YYYYMMDD → YYYY-MM-DD)
        formatted_date = datetime.strptime(date, "%Y%m%d").date()

        # Query to fetch booking details for given vendor from the date onwards
        results = db.session.query(
            Booking.id.label("bookingId"),
            Transaction.booked_date.label("bookingDate"),
            Transaction.booking_time.label("bookingTime"),
            User.name.label("userName"),
            AvailableGame.game_name.label("consoleType"),
            AvailableGame.id.label("consoleTypeId"),
            Transaction.booked_date.label("bookedDate"),
            Slot.start_time.label("startTime"),
            Slot.end_time.label("endTime"),
            Booking.status.label("status"),
            Transaction.booking_type.label("type"),
            Transaction.user_id.label("userId"),
            Transaction.booked_date.label("bookedDate")
        ).join(Transaction, Booking.id == Transaction.booking_id) \
         .join(User, Booking.user_id == User.id) \
         .join(AvailableGame, Booking.game_id == AvailableGame.id) \
         .join(Slot, Booking.slot_id == Slot.id) \
         .filter(Transaction.vendor_id == vendor_id, Transaction.booked_date >= formatted_date) \
         .distinct(Booking.id) \
         .order_by(Booking.id, Transaction.booking_time.desc()) \
         .all()

        # Convert results into a structured list
        bookings = [{
            "bookingId": row.bookingId,
            "bookingDate": row.bookingDate.strftime("%Y-%m-%d"),
            "bookingTime": row.bookingTime.strftime("%H:%M:%S"),
            "userName": row.userName,
            "consoleType": row.consoleType,
            "consoleTypeId": row.consoleTypeId,
            "bookedDate": row.bookedDate.strftime("%Y-%m-%d"),
            "startTime": row.startTime.strftime("%H:%M:%S"),
            "endTime": row.endTime.strftime("%H:%M:%S"),
            "status": row.status,
            "type": row.type,
            "userId":row.userId,
            "bookedDate":row.bookedDate
        } for row in results]

        return jsonify(bookings), 200

    except Exception as e:
        current_app.logger.error(f"Failed to fetch bookings: {str(e)}")
        return jsonify({"message": "Failed to fetch bookings", "error": str(e)}), 500


@booking_blueprint.route('/vendor/<int:vendor_id>/booking-field-config', methods=['GET', 'PUT', 'OPTIONS'])
@booking_blueprint.route('/vendor/<int:vendor_id>/booking-field-confg', methods=['GET', 'PUT', 'OPTIONS'])
def vendor_booking_field_config(vendor_id):
    if request.method == 'OPTIONS':
        # Keep explicit OPTIONS handler to avoid browser preflight failures.
        return jsonify({"success": True}), 200

    if request.method == 'GET':
        config = _load_vendor_booking_field_config(vendor_id)
        return jsonify({"success": True, "vendor_id": vendor_id, "config": config}), 200

    payload = request.get_json(silent=True) or {}
    normalized, error = _normalize_vendor_booking_field_config(payload)
    if error:
        return jsonify({"success": False, "message": error}), 400

    try:
        _save_vendor_booking_field_config(vendor_id, normalized)
        return jsonify({"success": True, "vendor_id": vendor_id, "config": normalized}), 200
    except Exception as err:
        db.session.rollback()
        current_app.logger.error(
            "Failed to save vendor booking field config vendor_id=%s err=%s",
            vendor_id,
            err,
        )
        return jsonify({"success": False, "message": "Failed to save booking field config"}), 500


def _collect_vendor_user_ids(vendor_id_int: int):
    user_ids = set()

    # 1) Primary booking users for this vendor branch.
    tx_user_ids = (
        db.session.query(Transaction.user_id)
        .filter(
            Transaction.vendor_id == vendor_id_int,
            Transaction.user_id.isnot(None),
        )
        .distinct()
        .all()
    )
    user_ids.update([row[0] for row in tx_user_ids if row and row[0]])

    # 2) Dashboard table (legacy compatibility).
    table_name = f"VENDOR_{vendor_id_int}_DASHBOARD"
    try:
        user_id_query = text(f"SELECT DISTINCT user_id FROM {table_name}")
        result = db.session.execute(user_id_query)
        user_ids.update([row[0] for row in result if row and row[0]])
    except Exception:
        db.session.rollback()

    # 3) Monthly credit account users.
    credit_user_ids = (
        db.session.query(MonthlyCreditAccount.user_id)
        .filter(MonthlyCreditAccount.vendor_id == vendor_id_int)
        .distinct()
        .all()
    )
    user_ids.update([row[0] for row in credit_user_ids if row and row[0]])

    # 4) Squad member mapped users.
    squad_user_ids = (
        db.session.query(BookingSquadMember.member_user_id)
        .join(Booking, Booking.id == BookingSquadMember.booking_id)
        .join(Transaction, Transaction.booking_id == Booking.id)
        .filter(
            Transaction.vendor_id == vendor_id_int,
            BookingSquadMember.member_user_id.isnot(None),
        )
        .distinct()
        .all()
    )
    user_ids.update([row[0] for row in squad_user_ids if row and row[0]])

    # 5) Gamers saved at the desk before their first booking.
    from services.cafe_gamers import saved_gamers_ready
    if saved_gamers_ready(db.session):
        saved = db.session.execute(text("SELECT user_id FROM cafe_member_profiles WHERE vendor_id=:v"), {"v": vendor_id_int})
        user_ids.update(row[0] for row in saved)

    return user_ids


def _user_contacts(user_ids):
    """Oldest contact row of each player, as {user_id: ContactInfo}, in one query."""
    contacts = {}
    rows = ContactInfo.query.filter(
        ContactInfo.parent_id.in_(user_ids), ContactInfo.parent_type == "user"
    ).order_by(ContactInfo.id)
    for contact in rows:
        contacts.setdefault(contact.parent_id, contact)
    return contacts


@booking_blueprint.route('/vendor/<string:vendor_id>/users', methods=['GET', 'POST', 'OPTIONS'])
def get_user_details(vendor_id):
    try:
        if request.method == "OPTIONS":
            return make_response("", 204)

        if request.method == 'POST':
            body = request.get_json(silent=True) or {}

            name = str(body.get("name") or "").strip()
            phone = str(body.get("phone") or "").strip()
            email = str(body.get("email") or "").strip().lower()
            whatsapp = str(body.get("whatsapp_number") or "").strip()
            address = str(body.get("address") or "").strip()

            if not name:
                return jsonify({"success": False, "message": "name is required"}), 400
            if not phone and whatsapp:
                phone = whatsapp
            # Same checks as the dashboard form: a real name, an Indian mobile, a valid email.
            import re
            from services.credit_workflow import indian_mobile, person_name
            try:
                name = person_name(name)
                phone = indian_mobile(phone) if phone else ""
                whatsapp = indian_mobile(whatsapp) if whatsapp else ""
                if email and (len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[A-Za-z]{2,}", email)):
                    raise ValueError("Enter a valid email address.")
                if len(address) > 500:
                    raise ValueError("Address must be at most 500 characters.")
            except ValueError as err:
                return jsonify({"success": False, "message": str(err)}), 400

            # Deduplicate by phone/email before creating a new user.
            existing_contact = None
            if phone:
                existing_contact = ContactInfo.query.filter_by(parent_type="user", phone=phone).first()
            if not existing_contact and email:
                existing_contact = ContactInfo.query.filter_by(parent_type="user", email=email).first()

            if existing_contact:
                existing_user = User.query.filter_by(id=existing_contact.parent_id).first()
                if existing_user:
                    return jsonify({
                        "success": True,
                        "created": False,
                        "user": {
                            "id": existing_user.id,
                            "name": existing_user.name,
                            "email": public_email(existing_contact.email),
                            "phone": public_phone(existing_contact.phone),
                        }
                    }), 200

            slug = "".join(ch for ch in name.lower() if ch.isalnum() or ch == " ").strip().replace(" ", "_")
            if not slug:
                slug = "gamer"
            game_username = f"{slug}{random.randint(1000, 9999)}"
            while User.query.filter_by(game_username=game_username).first():
                game_username = f"{slug}{random.randint(1000, 9999)}"

            # Name-only gamers (e.g. kids) get NULL phone/email.
            phone, email = storable_contact(phone, email)

            user = User(
                fid=generate_fid(),
                avatar_path="Not defined",
                name=name,
                game_username=game_username,
                parent_type="user",
                platform="dashboard",
            )
            db.session.add(user)
            db.session.flush()

            contact_info = ContactInfo(
                email=email,
                phone=phone,
                parent_id=user.id,
                parent_type="user"
            )
            user.contact_info = contact_info
            db.session.add(contact_info)

            db.session.commit()
            return jsonify({
                "success": True,
                "created": True,
                "user": {
                    "id": user.id,
                    "name": user.name,
                    "email": public_email(contact_info.email),
                    "phone": public_phone(contact_info.phone),
                    "address": address or None,
                    "whatsapp_number": whatsapp or None,
                }
            }), 201

        vendor_id_int = int(vendor_id)
        query_text = str(request.args.get("q") or "").strip()
        field = str(request.args.get("field") or "all").strip().lower()
        booked_only = _to_bool(request.args.get("booked_only"), False)
        limit = request.args.get("limit", 12)
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 12
        limit = max(1, min(limit, 25))
        if field not in {"all", "name", "phone", "email"}:
            field = "all"

        # Fast search mode for typeahead (branch-only when booked_only=true).
        if query_text or "field" in request.args or "booked_only" in request.args:
            if booked_only:
                # Search all historical customers, not a sample of recent transactions.
                # EXISTS avoids multiplying customers by their booking count.
                from services.customer_search import search_booked_customers
                rows = search_booked_customers(db.session, vendor_id_int, query_text, field, limit)
                for row in rows:
                    row["phone"] = public_phone(row["phone"])
                    row["email"] = public_email(row["email"])
                return jsonify(rows), 200

            # Non-booked-only search mode still remains vendor-scoped via known user IDs.
            user_ids = _collect_vendor_user_ids(vendor_id_int)
            if not user_ids:
                return jsonify([]), 200

            query = (
                db.session.query(
                    User.id.label("id"),
                    User.name.label("name"),
                    ContactInfo.email.label("email"),
                    ContactInfo.phone.label("phone"),
                )
                .outerjoin(
                    ContactInfo,
                    and_(ContactInfo.parent_id == User.id, ContactInfo.parent_type == "user"),
                )
                .filter(User.id.in_(list(user_ids)))
            )
            if query_text:
                token = f"{query_text.lower()}%"
                if field == "name":
                    query = query.filter(func.lower(User.name).like(token))
                elif field == "phone":
                    query = query.filter(func.lower(func.coalesce(ContactInfo.phone, "")).like(token))
                elif field == "email":
                    query = query.filter(func.lower(func.coalesce(ContactInfo.email, "")).like(token))
                else:
                    query = query.filter(
                        or_(
                            func.lower(User.name).like(token),
                            func.lower(func.coalesce(ContactInfo.phone, "")).like(token),
                            func.lower(func.coalesce(ContactInfo.email, "")).like(token),
                        )
                    )
            rows = query.order_by(User.id.desc()).limit(limit).all()
            return jsonify([
                {
                    "id": row.id,
                    "name": row.name,
                    "email": public_email(row.email),
                    "phone": public_phone(row.phone),
                }
                for row in rows
            ]), 200

        # Default full list mode (legacy behavior)
        user_ids = _collect_vendor_user_ids(vendor_id_int)
        if not user_ids:
            return jsonify([]), 200

        users = (
            db.session.query(User)
            .filter(User.id.in_(list(user_ids)))
            .order_by(User.id.desc())
            .all()
        )

        contacts = _user_contacts([user.id for user in users])
        user_list = []
        for user in users:
            contact = contacts.get(user.id)
            user_list.append({
                "id": user.id,
                "name": user.name,
                "game_username": user.game_username,
                "avatar_path": user.avatar_path,
                "gender": user.gender,
                "dob": user.dob.isoformat() if user.dob else None,
                "email": public_email(contact.email) if contact else None,
                "phone": public_phone(contact.phone) if contact else None
            })

        return jsonify(user_list), 200

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error fetching user details: {e}")
        return jsonify({"error": str(e)}), 500

@booking_blueprint.route('/vendor/<int:vendor_id>/getConsoleStatus/<int:console_id>', methods=['GET'])
def get_console_status(vendor_id, console_id):
    """Retrieve the availability status of a specific console for a vendor."""
    try:
        table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"

        # Construct SQL to get console details
        sql = text(f"""
            SELECT vendor_id, console_id, game_id, is_available
            FROM {table_name}
            WHERE console_id = :console_id
        """)

        result = db.session.execute(sql, {'console_id': console_id}).fetchall()

        if not result:
            return jsonify({"message": "Console not found."}), 404

        consoles = [
            {
                "vendor_id": row.vendor_id,
                "console_id": row.console_id,
                "game_id": row.game_id,
                "is_available": row.is_available
            } for row in result
        ]

        return jsonify(consoles), 200

    except Exception as e:
        current_app.logger.error(f"Error retrieving console status: {str(e)}")
        return jsonify({"error": "Internal Server Error"}), 500

def now_utc():
    return datetime.now(timezone.utc)

def to_utc(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        # Defensive: treat naive as IST, then to UTC
        return IST.localize(dt).astimezone(timezone.utc)
    return dt.astimezone(timezone.utc)

@booking_blueprint.route("/release_slot_job", methods=["POST"])
def release_slot_controller():
    """
    Releases bookings stuck in 'pending_verified' whose hold (HOLD_SECONDS) has run out.
    Uses Booking.created_at (IST-aware) and converts to UTC for comparison.
    """
    now = now_utc()
    hold_expired_utc = now - timedelta(seconds=app_checkout.HOLD_SECONDS)
    now_ist = now.astimezone(IST)
    hold_expired_ist = hold_expired_utc.astimezone(IST)

    # Optional: constrain to a recent window to keep scans lean
    # Set to None to disable.
    recent_window_hours = 6
    lower_bound_utc = now - timedelta(hours=recent_window_hours) if recent_window_hours else None
    lower_bound_ist = lower_bound_utc.astimezone(IST) if lower_bound_utc else None

    current_app.logger.info(
        "🔍 Start release scan | now_utc=%s | now_ist=%s | threshold_utc=%s | threshold_ist=%s | recent_window_hours=%s | lower_bound_utc=%s | lower_bound_ist=%s",
        now.isoformat(), now_ist.isoformat(),
        hold_expired_utc.isoformat(), hold_expired_ist.isoformat(),
        recent_window_hours, (lower_bound_utc.isoformat() if lower_bound_utc else None),
        (lower_bound_ist.isoformat() if lower_bound_ist else None),
    )

    try:
        # Quick metrics before fetching
        total_pending = db.session.query(func.count(Booking.id)).filter(Booking.status == 'pending_verified').scalar()
        current_app.logger.info("📊 Metrics: total_pending_verified=%s", total_pending)

        # Build base query
        q = (
            db.session.query(Booking)
            .options(
                joinedload(Booking.slot),
                joinedload(Booking.game)
            )
            .filter(Booking.status == 'pending_verified')
        )

        # Upper bound (safety) — created_at should not be in the future relative to now_ist
        q = q.filter(Booking.created_at <= now_ist)

        # Lower bound for performance if enabled
        if lower_bound_ist:
            q = q.filter(Booking.created_at >= lower_bound_ist)

        # Fetch candidates
        candidates = q.all()

        # Log candidate summary
        if candidates:
            min_created = min(b.created_at for b in candidates if b.created_at is not None)
            max_created = max(b.created_at for b in candidates if b.created_at is not None)
            current_app.logger.info(
                "📦 Candidates fetched: count=%s | created_at_min_ist=%s | created_at_max_ist=%s",
                len(candidates),
                (min_created.astimezone(IST).isoformat() if min_created else None),
                (max_created.astimezone(IST).isoformat() if max_created else None),
            )
        else:
            current_app.logger.info("📦 Candidates fetched: count=0 (no pending_verified within time window)")

        released = 0
        skipped = 0
        errors = []

        for booking in candidates:
            try:
                created_ist = booking.created_at  # should be tz-aware IST by model default
                created_utc = to_utc(created_ist)

                current_app.logger.debug(
                    "🔎 Candidate booking_id=%s user_id=%s status=%s created_ist=%s created_utc=%s",
                    booking.id, booking.user_id, booking.status,
                    (created_ist.isoformat() if created_ist else None),
                    (created_utc.isoformat() if created_utc else None),
                )

                if created_utc is None:
                    skipped += 1
                    current_app.logger.warning(
                        "⛔ Skip booking_id=%s: created_at is None or invalid", booking.id
                    )
                    continue

                # Decision: hold run out?
                if created_utc > hold_expired_utc:
                    skipped += 1
                    current_app.logger.debug(
                        "⏭️ Skip booking_id=%s: age too young (created_utc=%s > threshold_utc=%s)",
                        booking.id, created_utc.isoformat(), hold_expired_utc.isoformat()
                    )
                    continue

                # Format as YYYY-MM-DD (UTC)
                date_for_release_str = created_utc.strftime("%Y-%m-%d")
                vendor_id = getattr(booking.game, "vendor_id", None) if booking.game else None
                current_app.logger.info(
                    "⏳ Releasing id=%s user_id=%s slot_id=%s vendor_id=%s date_for_release=%s (UTC)",
                    booking.id, booking.user_id, booking.slot_id, vendor_id, date_for_release_str
                )

                # Perform release
                # If your release signature differs, adjust here.
                booked_date = resolve_booking_booked_date(booking)
                if not booked_date:
                    skipped += 1
                    continue
                current_app.logger.debug(
                    "🔧 Calling Booking.release_slot(slot_id=%s, booking_id=%s, booked_date=%s)",
                    booking.slot_id, booking.id, booked_date
                )
                BookingService.release_slot(booking.slot_id, booking.id, booked_date)

                released += 1
                current_app.logger.info("✅ Released booking_id=%s", booking.id)

            except Exception as item_err:
                db.session.rollback()
                errors.append({"booking_id": booking.id, "error": str(item_err)})
                current_app.logger.exception("❌ Release failed for booking_id=%s: %s", booking.id, item_err)

        # Clean up session after loop
        db.session.remove()

        current_app.logger.info(
            "🧾 Release summary | found=%s | released=%s | skipped=%s | errors=%s",
            len(candidates), released, skipped, len(errors)
        )

        status_code = 200 if not errors else 207
        return jsonify({
            "message": "Release scan complete",
            "found": len(candidates),
            "released": released,
            "skipped": skipped,
            "errors": errors
        }), status_code

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("❌ Release scan failed: %s", e)
        return jsonify({"message": "Release scan failed", "error": str(e)}), 500
    finally:
        db.session.remove()
        
# Add these endpoints to your booking_controller.py
@booking_blueprint.route('/pay-at-cafe/settings/<int:vendor_id>', methods=['GET'])
def get_pay_at_cafe_settings(vendor_id: int):
    try:
        settings = _get_vendor_pay_at_cafe_settings(vendor_id)
        return jsonify({"success": True, "settings": settings}), 200
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Failed to get pay-at-cafe settings vendor=%s err=%s", vendor_id, exc)
        return jsonify({"success": False, "message": "Failed to fetch pay-at-cafe settings"}), 500


@booking_blueprint.route('/pay-at-cafe/settings/<int:vendor_id>', methods=['PUT'])
def update_pay_at_cafe_settings(vendor_id: int):
    payload = request.get_json(silent=True) or {}
    try:
        settings = _save_vendor_pay_at_cafe_settings(vendor_id, payload)
        return jsonify({
            "success": True,
            "message": "Pay-at-cafe settings updated",
            "settings": settings,
        }), 200
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Failed to save pay-at-cafe settings vendor=%s err=%s", vendor_id, exc)
        return jsonify({"success": False, "message": "Failed to save pay-at-cafe settings"}), 500


@booking_blueprint.route('/pay-at-cafe/queue-summary/<int:vendor_id>', methods=['GET'])
def get_pay_at_cafe_queue_summary(vendor_id: int):
    try:
        start_date, end_date, mode, date_error = _parse_pay_at_cafe_queue_date_filters(request.args)
        if date_error:
            return jsonify({"success": False, "message": date_error}), 400

        force_refresh = str(request.args.get("refresh") or request.args.get("no_cache") or "").strip().lower() in {"1", "true", "yes"}
        cache_key = (
            f"pay-at-cafe|v:{int(vendor_id)}|queue-summary"
            f"|q:{request.query_string.decode('utf-8')}"
        )
        if not force_refresh:
            cached = _read_cache_get(cache_key)
            if cached is not None:
                return jsonify(cached), 200

        _ensure_pay_at_cafe_action_logs_table()

        pending_rows = db.session.query(Booking.id).join(
            AvailableGame, Booking.game_id == AvailableGame.id
        ).outerjoin(
            Transaction, Transaction.booking_id == Booking.id
        ).filter(
            AvailableGame.vendor_id == int(vendor_id),
            Booking.status == "pending_acceptance",
            _pay_at_cafe_queue_date_predicate(start_date, end_date),
        ).all()
        pending_ids = {int(r.id) for r in pending_rows}

        logs = db.session.execute(
            text(
                """
                SELECT booking_id, action, action_source, created_at
                FROM pay_at_cafe_action_logs
                WHERE vendor_id = :vendor_id
                  AND DATE(created_at) BETWEEN :start_date AND :end_date
                ORDER BY created_at DESC
                """
            ),
            {"vendor_id": int(vendor_id), "start_date": start_date, "end_date": end_date},
        ).mappings().all()

        accepted_ids = {int(row["booking_id"]) for row in logs if str(row["action"] or "").lower() == "accepted"}
        rejected_ids = {int(row["booking_id"]) for row in logs if str(row["action"] or "").lower() == "rejected"}

        auto_accepted_ids = {
            int(row["booking_id"])
            for row in logs
            if str(row["action"] or "").lower() == "accepted"
            and str(row["action_source"] or "").lower() == "auto_accept"
        }
        auto_rejected_ids = {
            int(row["booking_id"])
            for row in logs
            if str(row["action"] or "").lower() == "rejected"
            and str(row["action_source"] or "").lower() == "auto_reject"
        }

        unique_requested = pending_ids | accepted_ids | rejected_ids

        response_payload = {
            "success": True,
            "mode": mode,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "summary": {
                "requested": len(unique_requested),
                "pending": len(pending_ids),
                "accepted": len(accepted_ids),
                "rejected": len(rejected_ids),
                "auto_accepted": len(auto_accepted_ids),
                "auto_rejected": len(auto_rejected_ids),
            },
        }
        if mode == "single":
            response_payload["date"] = start_date.isoformat()
        _read_cache_set(
            cache_key,
            response_payload,
            int(current_app.config.get("PAY_AT_CAFE_QUEUE_SUMMARY_CACHE_TTL_SEC", 8)),
        )
        return jsonify(response_payload), 200
    except Exception as exc:
        current_app.logger.exception("Failed pay-at-cafe queue summary vendor=%s err=%s", vendor_id, exc)
        return jsonify({"success": False, "message": "Failed to fetch pay-at-cafe queue summary"}), 500


def _parse_pay_at_cafe_queue_date_filters(args):
    requested_date = (args.get("date") or "").strip()
    requested_start_date = (args.get("start_date") or "").strip()
    requested_end_date = (args.get("end_date") or "").strip()

    if requested_date and (requested_start_date or requested_end_date):
        return None, None, None, "Use either date or start_date/end_date, not both"

    if requested_start_date or requested_end_date:
        if not requested_start_date or not requested_end_date:
            return None, None, None, "Both start_date and end_date are required for range filter"
        start_date = _coerce_date_value(requested_start_date)
        end_date = _coerce_date_value(requested_end_date)
        if not start_date or not end_date:
            return None, None, None, "start_date and end_date must be YYYY-MM-DD"
        if start_date > end_date:
            return None, None, None, "start_date cannot be after end_date"
        return start_date, end_date, "range", None

    if requested_date:
        summary_date = _coerce_date_value(requested_date)
        if not summary_date:
            return None, None, None, "date must be YYYY-MM-DD"
        return summary_date, summary_date, "single", None

    today = datetime.now(IST).date()
    return today, today, "single", None


def _pay_at_cafe_queue_date_predicate(start_date, end_date):
    return or_(
        Transaction.booked_date.between(start_date, end_date),
        and_(
            Transaction.id.is_(None),
            func.date(Booking.created_at).between(start_date, end_date),
        ),
    )


def _fetch_pay_at_cafe_queue_id_sets(vendor_id: int, start_date, end_date):
    pending_rows = db.session.query(Booking.id).join(
        AvailableGame, Booking.game_id == AvailableGame.id
    ).outerjoin(
        Transaction, Transaction.booking_id == Booking.id
    ).filter(
        AvailableGame.vendor_id == int(vendor_id),
        Booking.status == "pending_acceptance",
        _pay_at_cafe_queue_date_predicate(start_date, end_date),
    ).all()
    pending_ids = {int(r.id) for r in pending_rows}

    logs = db.session.execute(
        text(
            """
            SELECT booking_id, action, action_source, created_at
            FROM pay_at_cafe_action_logs
            WHERE vendor_id = :vendor_id
              AND DATE(created_at) BETWEEN :start_date AND :end_date
            ORDER BY created_at DESC
            """
        ),
        {"vendor_id": int(vendor_id), "start_date": start_date, "end_date": end_date},
    ).mappings().all()

    accepted_ids = set()
    rejected_ids = set()
    auto_accepted_ids = set()
    auto_rejected_ids = set()
    latest_action_map = {}

    for row in logs:
        booking_id = row.get("booking_id")
        if booking_id is None:
            continue
        booking_id = int(booking_id)
        action = str(row.get("action") or "").lower()
        action_source = str(row.get("action_source") or "").lower()

        if action == "accepted":
            accepted_ids.add(booking_id)
            if action_source == "auto_accept":
                auto_accepted_ids.add(booking_id)
        elif action == "rejected":
            rejected_ids.add(booking_id)
            if action_source == "auto_reject":
                auto_rejected_ids.add(booking_id)

        if booking_id not in latest_action_map:
            latest_action_map[booking_id] = {
                "action": action,
                "action_source": action_source,
                "action_at": row.get("created_at").isoformat() if row.get("created_at") else None,
            }

    requested_ids = pending_ids | accepted_ids | rejected_ids
    return {
        "pending": pending_ids,
        "accepted": accepted_ids,
        "rejected": rejected_ids,
        "auto_accepted": auto_accepted_ids,
        "auto_rejected": auto_rejected_ids,
        "requested": requested_ids,
        "latest_action_map": latest_action_map,
    }


@booking_blueprint.route('/pay-at-cafe/queue-list/<int:vendor_id>', methods=['GET'])
def get_pay_at_cafe_queue_list(vendor_id: int):
    try:
        status = str(request.args.get("status") or "pending").strip().lower()
        allowed_statuses = {"requested", "pending", "accepted", "rejected", "auto_accepted", "auto_rejected"}
        if status not in allowed_statuses:
            return jsonify({"success": False, "message": f"status must be one of: {', '.join(sorted(allowed_statuses))}"}), 400

        start_date, end_date, mode, date_error = _parse_pay_at_cafe_queue_date_filters(request.args)
        if date_error:
            return jsonify({"success": False, "message": date_error}), 400

        _ensure_pay_at_cafe_action_logs_table()
        queue_sets = _fetch_pay_at_cafe_queue_id_sets(int(vendor_id), start_date, end_date)
        booking_ids = queue_sets.get(status, set()) or set()
        if not booking_ids:
            response_payload = {
                "success": True,
                "vendor_id": int(vendor_id),
                "mode": mode,
                "status": status,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "count": 0,
                "items": [],
            }
            if mode == "single":
                response_payload["date"] = start_date.isoformat()
            return jsonify(response_payload), 200

        rows = db.session.query(
            Booking.id.label("booking_id"),
            Booking.user_id.label("user_id"),
            Booking.game_id.label("game_id"),
            Booking.slot_id.label("slot_id"),
            Booking.status.label("booking_status"),
            Booking.created_at.label("created_at"),
            Booking.squad_details.label("squad_details"),
            User.name.label("username"),
            ContactInfo.phone.label("phone"),
            ContactInfo.email.label("email"),
            AvailableGame.game_name.label("game_name"),
            AvailableGame.single_slot_price.label("single_slot_price"),
            Slot.start_time.label("start_time"),
            Slot.end_time.label("end_time"),
            Transaction.booked_date.label("booked_date"),
        ).join(
            User, Booking.user_id == User.id
        ).outerjoin(
            ContactInfo,
            and_(ContactInfo.parent_id == User.id, ContactInfo.parent_type == "user")
        ).join(
            AvailableGame, Booking.game_id == AvailableGame.id
        ).outerjoin(
            Slot, Booking.slot_id == Slot.id
        ).outerjoin(
            Transaction, Transaction.booking_id == Booking.id
        ).filter(
            Booking.id.in_(list(booking_ids)),
            AvailableGame.vendor_id == int(vendor_id),
        ).order_by(
            Booking.created_at.desc()
        ).all()

        latest_action_map = queue_sets.get("latest_action_map", {}) or {}
        items = []
        for row in rows:
            details = _parse_json_details(row.squad_details)
            resolved_date = _coerce_date_value(details.get("booked_date") or details.get("book_date") or row.booked_date)
            if not resolved_date:
                resolved_date = row.created_at.date() if row.created_at else datetime.now(IST).date()

            if row.start_time and row.end_time:
                try:
                    slot_time = f"{row.start_time.strftime('%I:%M %p')} - {row.end_time.strftime('%I:%M %p')}"
                except Exception:
                    slot_time = "N/A"
            else:
                slot_time = "N/A"

            action_meta = latest_action_map.get(int(row.booking_id), {})
            items.append({
                "booking_id": int(row.booking_id),
                "user_id": int(row.user_id),
                "username": row.username or "Unknown User",
                "phone": row.phone,
                "email": row.email,
                "game_id": int(row.game_id) if row.game_id is not None else None,
                "game_name": row.game_name or "Unknown Game",
                "slot_id": int(row.slot_id) if row.slot_id is not None else None,
                "time": slot_time,
                "date": resolved_date.isoformat(),
                "booking_status": str(row.booking_status or ""),
                "queue_status": status,
                "action": action_meta.get("action"),
                "action_source": action_meta.get("action_source"),
                "action_at": action_meta.get("action_at"),
                "amount": float(row.single_slot_price or 0.0),
                "created_at": row.created_at.isoformat() if row.created_at else None,
            })

        response_payload = {
            "success": True,
            "vendor_id": int(vendor_id),
            "mode": mode,
            "status": status,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "count": len(items),
            "items": items,
        }
        if mode == "single":
            response_payload["date"] = start_date.isoformat()
        return jsonify(response_payload), 200
    except Exception as exc:
        current_app.logger.exception("Failed pay-at-cafe queue list vendor=%s err=%s", vendor_id, exc)
        return jsonify({"success": False, "message": "Failed to fetch pay-at-cafe queue list"}), 500


@booking_blueprint.route('/pay-at-cafe/pending/<int:vendor_id>', methods=['GET'])
def get_pending_pay_at_cafe_bookings(vendor_id):
    """Get all pending pay-at-cafe bookings for a vendor"""
    try:
        current_app.logger.info(f"Fetching pending pay at cafe bookings for vendor {vendor_id}")
        force_refresh = str(request.args.get("refresh") or request.args.get("no_cache") or "").strip().lower() in {"1", "true", "yes"}
        from services.vendor_access import request_permits
        # Contact details only for signed-in staff of this cafe; the public shape is unchanged.
        with_contact = request_permits(vendor_id, "booking.manage")
        cache_key = (
            f"pay-at-cafe|v:{int(vendor_id)}|pending"
            f"|q:{request.query_string.decode('utf-8')}"
            f"{'|staff' if with_contact else ''}"
        )
        if not force_refresh:
            cached = _read_cache_get(cache_key)
            if cached is not None:
                return jsonify(cached), 200
        settings = _get_vendor_pay_at_cafe_settings(vendor_id)
        auto_reject_enabled = bool(settings.get("auto_reject_enabled"))
        auto_reject_after_minutes = int(settings.get("auto_reject_after_minutes") or 15)
        
        # Updated query with proper timezone handling
        pending_bookings = db.session.query(
            Booking.id.label('bookingId'),
            Booking.slot_id.label('slotId'),
            Booking.user_id.label('userId'),
            Booking.game_id,
            Booking.created_at.label('emitted_at'),  # Direct access since it's not nullable
            Booking.squad_details.label('squad_details'),
            User.name.label('username'),
            User.game_username.label('game_username'),
            Slot.start_time,
            Slot.end_time,
            AvailableGame.game_name,
            AvailableGame.single_slot_price,
            AvailableGame.vendor_id.label('vendorId')
        ).join(User, Booking.user_id == User.id)\
         .join(Slot, Booking.slot_id == Slot.id)\
         .join(AvailableGame, Booking.game_id == AvailableGame.id)\
         .filter(
             AvailableGame.vendor_id == vendor_id,
             Booking.status == 'pending_acceptance'
         ).order_by(Booking.created_at.desc()).all()

        game_ids = {row.game_id for row in pending_bookings if row and row.game_id}
        slot_ids = {row.slotId for row in pending_bookings if row and row.slotId}
        game_map = {
            int(g.id): g for g in AvailableGame.query.filter(AvailableGame.id.in_(game_ids)).all()
        } if game_ids else {}
        slot_map = {
            int(s.id): s for s in Slot.query.filter(Slot.id.in_(slot_ids)).all()
        } if slot_ids else {}

        notifications_by_key = {}
        stale_skipped = []
        auto_rejected_ids = []
        now_ist = datetime.now(IST)
        # Additive for the dashboard card: a contact to show when the profile name is a generated handle.
        user_ids = {int(row.userId) for row in pending_bookings if row and row.userId} if with_contact else set()
        contacts = {
            int(c.parent_id): c for c in ContactInfo.query.filter(
                ContactInfo.parent_type == "user", ContactInfo.parent_id.in_(user_ids)).all()
        } if user_ids else {}
        # Same rate-card price the accept will charge (off unless DESK_RATE_CHECKOUT_VENDORS names this cafe).
        desk_rate_price_by_booking = {}
        pending_groups = {}
        for row in pending_bookings:
            row_details = _parse_json_details(row.squad_details)
            group_key = str(row_details.get("batch_id")) if row_details.get("batch_id") else f"booking:{row.bookingId}"
            pending_groups.setdefault(group_key, []).append((row, row_details))
        for group in pending_groups.values():
            first_row, first_details = group[0]
            group_game = game_map.get(int(first_row.game_id)) if first_row.game_id else None
            if (group_game is None or len({row.game_id for row, _ in group}) != 1
                    or any(row_details.get("enabled") for _, row_details in group)):
                continue
            group_date = _coerce_date_value(first_details.get("booked_date") or first_details.get("book_date"))
            if not group_date:
                continue
            desk_rate_price_by_booking.update(_desk_rate_line_prices(
                vendor_id, group_game,
                [(row.bookingId, slot_map.get(int(row.slotId)) if row.slotId else None) for row, _ in group],
                group_date, app_offers.booking_offers(vendor_id, first_details),
            ))
        for booking in pending_bookings:
            try:
                if booking.emitted_at:
                    emitted_at_iso = booking.emitted_at.isoformat()
                else:
                    emitted_at_iso = datetime.utcnow().isoformat()

                details = _parse_json_details(booking.squad_details)
                resolved_date = _coerce_date_value(details.get("booked_date") or details.get("book_date"))
                if not resolved_date:
                    resolved_date = booking.emitted_at.date() if booking.emitted_at else datetime.utcnow().date()
                booking_date = resolved_date.strftime('%Y-%m-%d')

                available_game_obj = game_map.get(int(booking.game_id)) if booking.game_id else None
                slot_obj = slot_map.get(int(booking.slotId)) if booking.slotId else None

                # Guard: old pending_acceptance rows should not keep reappearing in dashboard notifications.
                slot_end_time = getattr(booking, "end_time", None) or getattr(slot_obj, "end_time", None)
                slot_start_time = getattr(booking, "start_time", None) or getattr(slot_obj, "start_time", None)
                if resolved_date and slot_end_time:
                    # A slot ending at or before its start (e.g. 11 PM - 12 AM) ends on the next day.
                    if slot_start_time:
                        _, slot_end_dt = _slot_window_for_date(resolved_date, slot_start_time, slot_end_time)
                    else:
                        slot_end_dt = datetime.combine(resolved_date, slot_end_time)
                    if slot_end_dt.tzinfo is None:
                        slot_end_dt_ist = IST.localize(slot_end_dt)
                    else:
                        slot_end_dt_ist = slot_end_dt.astimezone(IST)
                    if slot_end_dt_ist < (now_ist - timedelta(minutes=15)):
                        if auto_reject_enabled:
                            auto_rejected_ids.append(int(booking.bookingId))
                        else:
                            stale_skipped.append(booking.bookingId)
                        continue
                elif booking.emitted_at:
                    emitted_at_dt = booking.emitted_at
                    if emitted_at_dt.tzinfo is None:
                        emitted_at_dt = pytz.UTC.localize(emitted_at_dt)
                    threshold = now_ist - timedelta(minutes=auto_reject_after_minutes if auto_reject_enabled else 15)
                    if emitted_at_dt.astimezone(IST) < threshold:
                        if auto_reject_enabled:
                            auto_rejected_ids.append(int(booking.bookingId))
                        else:
                            stale_skipped.append(booking.bookingId)
                        continue

                if auto_reject_enabled:
                    # Secondary safety: request age based auto-reject.
                    emitted_at_dt = booking.emitted_at
                    if emitted_at_dt:
                        if emitted_at_dt.tzinfo is None:
                            emitted_at_dt = pytz.UTC.localize(emitted_at_dt)
                        if emitted_at_dt.astimezone(IST) < (now_ist - timedelta(minutes=auto_reject_after_minutes)):
                            auto_rejected_ids.append(int(booking.bookingId))
                            continue

                batch_id = details.get("batch_id")
                key = str(batch_id) if batch_id else f"booking:{booking.bookingId}"
                if available_game_obj:
                    pricing = _compute_pay_at_cafe_pricing(
                        vendor_id,
                        available_game_obj,
                        details,
                        booking_date=resolved_date,
                        slot_obj=slot_obj,
                        include_controller=key not in notifications_by_key,
                        offers_in_app=app_offers.booking_offers(vendor_id, details),
                    )
                    if booking.bookingId in desk_rate_price_by_booking and pricing.get("pricing_mode") == "solo_only":
                        pricing = dict(pricing, final_amount=desk_rate_price_by_booking[booking.bookingId])
                    unit_total = float(calculate_gst_breakdown(
                        vendor_id, float(pricing.get("final_amount") or 0.0))["total_with_tax"])
                else:
                    unit_total = float(booking.single_slot_price or 0.0)
                
                # Format time slot
                if booking.start_time and booking.end_time:
                    try:
                        start_time = booking.start_time.strftime('%I:%M %p')
                        end_time = booking.end_time.strftime('%I:%M %p')
                        time_slot = f"{start_time} - {end_time}"
                    except Exception:
                        time_slot = "N/A"
                else:
                    time_slot = "N/A"

                if key not in notifications_by_key:
                    notifications_by_key[key] = {
                        "event_id": f"db-{booking.bookingId}",
                        "emitted_at": emitted_at_iso,
                        "bookingId": booking.bookingId,
                        "slotId": booking.slotId,
                        "vendorId": booking.vendorId,
                        "userId": booking.userId,
                        "username": booking.username or "Unknown User",
                        # Additive: the gamer tag, shown by the dashboard when the profile name is a generated handle.
                        "game_username": booking.game_username or None,
                        "game": {
                            "vendor_id": booking.vendorId,
                            "single_slot_price": booking.single_slot_price or 0,
                            "game_name": booking.game_name or "Unknown Game"
                        },
                        "game_id": booking.game_id,
                        "consoleType": "Console--1",
                        "consoleNumber": "-1",
                        "date": booking_date,
                        "slot_price": {
                            "vendor_id": booking.vendorId,
                            "single_slot_price": booking.single_slot_price or 0,
                            "game_name": booking.game_name or "Unknown Game"
                        },
                        "status": "pending_acceptance",
                        "statusLabel": "Pending",
                        "booking_status": "pending_acceptance",
                        "time": time_slot,
                        "processed_time": time_slot,
                        "batch_id": batch_id,
                        "booking_ids": [booking.bookingId],
                        "slot_ids": [booking.slotId],
                        "slot_count": 1,
                        "total_amount": round(unit_total, 2),
                        # Additive fields (dashboard Pay at Cafe card); older readers ignore them.
                        **({"customer_phone": public_phone(getattr(contacts.get(int(booking.userId or 0)), "phone", None)) or None,
                            "customer_email": public_email(getattr(contacts.get(int(booking.userId or 0)), "email", None)) or None}
                           if with_contact else {}),
                        "assigned_console_ids": [int(c) for c in (details.get("assigned_console_ids") or details.get("desk_console_ids") or []) if str(c).lstrip("-").isdigit() and int(c) > 0],
                        "start_time_24": booking.start_time.strftime('%H:%M') if booking.start_time else None,
                        "end_time_24": booking.end_time.strftime('%H:%M') if booking.end_time else None,
                    }
                else:
                    existing = notifications_by_key[key]
                    if booking.start_time and (not existing.get("start_time_24") or booking.start_time.strftime('%H:%M') < existing["start_time_24"]):
                        existing["start_time_24"] = booking.start_time.strftime('%H:%M')
                    if booking.end_time and (not existing.get("end_time_24") or booking.end_time.strftime('%H:%M') > existing["end_time_24"]):
                        existing["end_time_24"] = booking.end_time.strftime('%H:%M')
                    existing["booking_ids"].append(booking.bookingId)
                    existing["slot_ids"].append(booking.slotId)
                    existing["slot_count"] = len(existing["booking_ids"])
                    existing["total_amount"] = round(float(existing["total_amount"]) + unit_total, 2)

            except Exception as item_error:
                current_app.logger.error(f"Error processing booking {booking.bookingId}: {item_error}")
                continue

        # Auto reject stale requests in background so queue stays clean.
        if auto_reject_enabled and auto_rejected_ids:
            for bid in sorted(set(auto_rejected_ids)):
                _trigger_pay_at_cafe_action_async(
                    booking_id=int(bid),
                    vendor_id=int(vendor_id),
                    action="reject",
                    action_source="auto_reject",
                    reason="Auto rejected by vendor setting due to pending timeout",
                )
                stale_skipped.append(int(bid))

        notifications = list(notifications_by_key.values())
        current_app.logger.info(
            "Successfully processed pending pay-at-cafe notifications vendor=%s active=%s stale_skipped=%s auto_reject_enabled=%s auto_rejected=%s",
            vendor_id,
            len(notifications),
            len(stale_skipped),
            auto_reject_enabled,
            len(set(auto_rejected_ids)),
        )
        
        response_payload = {
            'success': True,
            'notifications': notifications,
            'count': len(notifications),
            'stale_skipped_count': len(stale_skipped),
            'auto_rejected_count': len(set(auto_rejected_ids)),
        }
        _read_cache_set(
            cache_key,
            response_payload,
            int(current_app.config.get("PAY_AT_CAFE_PENDING_CACHE_TTL_SEC", 8)),
        )
        return jsonify(response_payload), 200

    except Exception as e:
        current_app.logger.exception(f"Error fetching pending pay at cafe bookings: {e}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@booking_blueprint.route('/pay-at-cafe/email-action', methods=['GET'])
def pay_at_cafe_email_action():
    """
    One-click email action endpoint for vendor to accept/reject pay-at-cafe requests.
    """
    dashboard_url = _resolve_dashboard_public_url()
    token = request.args.get("token")
    token_payload, token_error = _decode_pay_at_cafe_email_action_token(token)
    if token_error:
        page = _render_pay_at_cafe_email_action_page(
            success=False,
            title="Invalid Action Link",
            message=token_error,
            dashboard_url=dashboard_url,
        )
        return page, 400, {"Content-Type": "text/html; charset=utf-8"}

    booking_id = int(token_payload["booking_id"])
    vendor_id = int(token_payload["vendor_id"])
    action = token_payload["action"]
    action_url = (
        f"{_resolve_booking_public_base_url()}/api/pay-at-cafe/accept"
        if action == "accept"
        else f"{_resolve_booking_public_base_url()}/api/pay-at-cafe/reject"
    )
    action_payload = {
        "booking_id": booking_id,
        "vendor_id": vendor_id,
        "action_source": "manual_email",
    }
    if action == "reject":
        action_payload["rejection_reason"] = "Rejected using secure email action link"

    try:
        upstream = requests.post(action_url, json=action_payload, headers=internal_booking_headers(vendor_id, booking_id, action), timeout=12)
    except Exception as exc:
        current_app.logger.exception(
            "pay_at_cafe.email_action upstream call failed booking_id=%s vendor_id=%s action=%s error=%s",
            booking_id,
            vendor_id,
            action,
            exc,
        )
        page = _render_pay_at_cafe_email_action_page(
            success=False,
            title="Could Not Process Action",
            message="We could not process your request right now. Please retry from dashboard.",
            dashboard_url=dashboard_url,
        )
        return page, 502, {"Content-Type": "text/html; charset=utf-8"}

    upstream_json = {}
    try:
        upstream_json = upstream.json() if upstream.content else {}
    except Exception:
        upstream_json = {}

    upstream_message = (
        str(upstream_json.get("message") or "").strip()
        or str(upstream_json.get("error") or "").strip()
        or f"Request failed with status {upstream.status_code}"
    )

    if upstream.ok and bool(upstream_json.get("success", True)):
        title = "Booking Accepted" if action == "accept" else "Booking Rejected"
        message = (
            "Pay at Cafe booking request was accepted successfully."
            if action == "accept"
            else "Pay at Cafe booking request was rejected successfully."
        )
        page = _render_pay_at_cafe_email_action_page(
            success=True,
            title=title,
            message=message,
            dashboard_url=dashboard_url,
        )
        return page, 200, {"Content-Type": "text/html; charset=utf-8"}

    # If already processed, show user-friendly state instead of error wall.
    normalized_message = upstream_message.lower()
    already_processed = "not pending acceptance" in normalized_message or "booking is not pending" in normalized_message
    if already_processed:
        page = _render_pay_at_cafe_email_action_page(
            success=True,
            title="Request Already Processed",
            message="This pay-at-cafe request was already accepted/rejected earlier.",
            dashboard_url=dashboard_url,
        )
        return page, 200, {"Content-Type": "text/html; charset=utf-8"}

    page = _render_pay_at_cafe_email_action_page(
        success=False,
        title="Action Failed",
        message=upstream_message,
        dashboard_url=dashboard_url,
    )
    return page, 400, {"Content-Type": "text/html; charset=utf-8"}

@booking_blueprint.route('/pay-at-cafe/accept', methods=['POST'])
@require_vendor_permission("booking.manage")
def accept_pay_at_cafe_booking():
    """Accept a pay-at-cafe booking and change status to confirmed"""
    try:
        data = request.get_json(silent=True) or {}
        booking_id = data.get('booking_id')
        vendor_id = data.get('vendor_id')
        action_source = str(data.get("action_source") or "manual_dashboard").strip().lower()
        if action_source not in {"manual_dashboard", "manual_email", "auto_accept"}:
            action_source = "manual_dashboard"

        try:
            booking_id = int(booking_id)
            vendor_id = int(vendor_id)
        except Exception:
            return jsonify({"success": False, "message": "booking_id and vendor_id must be integers"}), 400

        current_app.logger.info(f"Accept pay at cafe booking: booking_id={booking_id}, vendor_id={vendor_id}")
        try:
            dialect = db.engine.dialect
            current_app.logger.info(
                "Pay-at-cafe accept env booking_id=%s vendor_id=%s sqlalchemy=%s dialect=%s driver=%s",
                booking_id,
                vendor_id,
                sa.__version__,
                getattr(dialect, "name", "unknown"),
                getattr(dialect, "driver", "unknown"),
            )
        except Exception as env_err:
            current_app.logger.warning(
                "Pay-at-cafe accept env logging failed booking_id=%s vendor_id=%s err=%s",
                booking_id,
                vendor_id,
                env_err,
            )

        # Validation
        if not all([booking_id, vendor_id]):
            return jsonify({"success": False, "message": "booking_id and vendor_id are required"}), 400

        # Fetch booking
        booking = Booking.query.filter_by(id=booking_id).first()
        if not booking:
            return jsonify({"success": False, "message": "Booking not found"}), 404

        if booking.status != 'pending_acceptance':
            return jsonify({"success": False, "message": "Booking is not pending acceptance"}), 400

        # Verify vendor ownership
        available_game = AvailableGame.query.filter_by(id=booking.game_id).first()
        if not available_game or int(available_game.vendor_id) != int(vendor_id):
            return jsonify({"success": False, "message": "Unauthorized - This booking doesn't belong to your vendor"}), 403

        # Resolve batch scope (squad)
        details = _parse_json_details(booking.squad_details)
        batch_id = details.get("batch_id")
        base_query = (
            Booking.query
            .join(AvailableGame, Booking.game_id == AvailableGame.id)
            .filter(Booking.status == 'pending_acceptance')
            .filter(AvailableGame.vendor_id == vendor_id)
        )
        bookings_to_accept = _resolve_pay_at_cafe_batch(
            base_query,
            batch_id,
            booking,
            vendor_id,
            action_label="accept",
        )
        current_app.logger.info(
            "Pay-at-cafe accept batch resolved booking_id=%s vendor_id=%s batch_id=%s count=%s",
            booking_id,
            vendor_id,
            batch_id,
            len(bookings_to_accept),
        )

        # Get related objects
        vendor = Vendor.query.filter_by(id=vendor_id).first()
        actor = resolve_transaction_actor(request)
        if actor.get("source_channel") != "dashboard":
            actor["source_channel"] = "dashboard"

        # Create access code for confirmed booking(s)
        code = generate_access_code()
        access_code_entry = AccessBookingCode(access_code=code)
        db.session.add(access_code_entry)
        db.session.flush()

        accepted_booking_ids = []
        event_payloads = []
        controller_charged = False
        desk_rate_price_by_booking = {}
        if (len({row.game_id for row in bookings_to_accept}) == 1
                and not any(_parse_json_details(row.squad_details).get("enabled") for row in bookings_to_accept)):
            accept_slots = {s.id: s for s in Slot.query.filter(Slot.id.in_([row.slot_id for row in bookings_to_accept])).all()}
            desk_rate_price_by_booking = _desk_rate_line_prices(
                vendor_id, available_game,
                [(row.id, accept_slots.get(row.slot_id)) for row in bookings_to_accept],
                resolve_booking_booked_date(bookings_to_accept[0]),
                app_offers.booking_offers(vendor_id, _parse_json_details(bookings_to_accept[0].squad_details)),
            )
        for booking_row in bookings_to_accept:
            available_game = AvailableGame.query.filter_by(id=booking_row.game_id).first()
            if not available_game or available_game.vendor_id != vendor_id:
                continue

            user = User.query.filter_by(id=booking_row.user_id).first()
            slot_obj = Slot.query.filter_by(id=booking_row.slot_id).first()
            booked_date = resolve_booking_booked_date(booking_row)

            booking_row.status = 'confirmed'
            booking_row.updated_at = datetime.utcnow()
            booking_row.access_code_id = access_code_entry.id

            existing_details = _parse_json_details(booking_row.squad_details)
            updated_details = dict(existing_details)
            if booked_date:
                updated_details["booked_date"] = booked_date.isoformat()
            updated_details["payment_use_case"] = "pay_at_cafe"
            updated_details["settlement_status"] = "pending"
            booking_row.squad_details = updated_details

            pricing = _compute_pay_at_cafe_pricing(
                vendor_id,
                available_game,
                updated_details,
                booking_date=booked_date,
                slot_obj=slot_obj,
                include_controller=not controller_charged,
                offers_in_app=app_offers.booking_offers(vendor_id, existing_details),
            )
            if float(pricing.get("controller_amount") or 0.0) > 0:
                controller_charged = True
            if booking_row.id in desk_rate_price_by_booking and pricing.get("pricing_mode") == "solo_only":
                pricing = dict(pricing, base_amount=desk_rate_price_by_booking[booking_row.id],
                               final_amount=desk_rate_price_by_booking[booking_row.id])
            base_amount = float(pricing.get("base_amount") or 0.0)
            discount_amount = float(pricing.get("discounted_amount") or 0.0)
            final_amount = float(pricing.get("final_amount") or 0.0)
            controller_amount = float(pricing.get("controller_amount") or 0.0)
            controller_qty = int(pricing.get("controller_qty") or 0)
            app_fee_amount = resolve_app_fee_amount(final_amount, data, source_channel="app")
            # GST exactly as desk bookings store it: amount stays pre-tax and the
            # bill (payment summary) uses total_with_tax.
            gst = calculate_gst_breakdown(vendor_id, final_amount)

            updated_details["pricing_mode"] = pricing.get("pricing_mode")
            updated_details["console_group"] = pricing.get("console_group")
            updated_details["discount_percent"] = float(pricing.get("discount_percent") or 0.0)
            updated_details["slot_base_total_before_discount"] = round(base_amount, 2)
            updated_details["total_discount"] = round(discount_amount, 2)
            updated_details["slot_base_total_after_discount"] = round(max(base_amount - discount_amount, 0.0), 2)
            updated_details["applied_extra_controller_qty"] = controller_qty
            if controller_amount > 0:
                updated_details["controller_amount"] = round(controller_amount, 2)

            _log_pricing_event(
                "pay_at_cafe_accept_line",
                vendor_id=vendor_id,
                booking_id=booking_row.id,
                booked_date=booked_date,
                base_amount=base_amount,
                discount_amount=discount_amount,
                controller_amount=controller_amount,
                final_amount=final_amount,
            )
            transaction = Transaction(
                booking_id=booking_row.id,
                vendor_id=vendor_id,
                user_id=booking_row.user_id,
                user_name=user.name if user else "Unknown",
                original_amount=base_amount + controller_amount,
                amount=final_amount,
                discounted_amount=discount_amount,
                mode_of_payment="pay_at_cafe",
                payment_use_case="pay_at_cafe",
                booking_date=datetime.utcnow().date(),
                booked_date=booked_date,
                booking_time=datetime.utcnow().time(),
                booking_type="pay_at_cafe",
                settlement_status="pending",
                source_channel=actor["source_channel"],
                initiated_by_staff_id=actor.get("staff_id"),
                initiated_by_staff_name=actor.get("staff_name"),
                initiated_by_staff_role=actor.get("staff_role"),
                base_amount=base_amount,
                meals_amount=0.0,
                controller_amount=controller_amount,
                waive_off_amount=discount_amount,
                app_fee_amount=float(app_fee_amount or 0.0),
                taxable_amount=gst["taxable_amount"],
                gst_rate=gst["gst_rate"],
                cgst_amount=gst["cgst_amount"],
                sgst_amount=gst["sgst_amount"],
                igst_amount=gst["igst_amount"],
                total_with_tax=gst["total_with_tax"],
            )
            db.session.add(transaction)
            db.session.flush()

            BookingService.insert_into_vendor_dashboard_table(transaction.id, -1)
            BookingService.insert_into_vendor_promo_table(transaction.id, -1)

            accepted_booking_ids.append(booking_row.id)

            if slot_obj and available_game and user:
                event_payloads.append(
                    build_booking_event_payload(
                        vendor_id=vendor_id,
                        booking_id=booking_row.id,
                        slot_id=booking_row.slot_id,
                        user_id=booking_row.user_id,
                        username=user.name,
                        game_id=booking_row.game_id,
                        game_name=available_game.game_name,
                        date_value=booked_date,
                        slot_price=available_game.single_slot_price,
                        start_time=slot_obj.start_time,
                        end_time=slot_obj.end_time,
                        console_id=None,
                        status="confirmed",
                        booking_status="upcoming",
                        squad_details=updated_details,
                    )
                )

            # Send booking confirmation email
            if user and user.contact_info and slot_obj:
                booking_mail(
                    gamer_name=user.name,
                    gamer_phone=user.contact_info.phone,
                    gamer_email=user.contact_info.email,
                    cafe_name=vendor.cafe_name if vendor else "Gaming Cafe",
                    booking_date=datetime.utcnow().strftime("%Y-%m-%d"),
                    booked_for_date=booked_date.strftime("%Y-%m-%d"),
                    booking_details=[{
                        "booking_id": booking_row.id,
                        "slot_time": f"{slot_obj.start_time} - {slot_obj.end_time}"
                    }],
                    price_paid=float(gst["total_with_tax"]),
                    app_fee_amount=float(app_fee_amount or 0.0),
                    net_total=max(float(gst["total_with_tax"] or 0.0) - float(app_fee_amount or 0.0), 0.0),
                )

        current_app.logger.info(
            "Pay-at-cafe batch accepted booking_ids=%s vendor_id=%s",
            accepted_booking_ids, vendor_id
        )
        
        accepted_event = {
            'bookingId': booking_id,
            'vendorId': vendor_id,
            'bookingIds': accepted_booking_ids,
            'batch_id': batch_id,
            'userId': booking.user_id,
            'status': 'confirmed',
            'access_code': code,
            'message': 'Your booking has been accepted! Please visit the cafe with this confirmation.',
            'timestamp': datetime.utcnow().isoformat()
        }

        # Commit all changes
        db.session.commit()
        _invalidate_pay_at_cafe_vendor_cache(int(vendor_id))
        _invalidate_user_bookings_cache(accepted_event['userId'])

        # Publish only after commit (a refetch must see the accepted rows) and
        # only to this vendor: the payload carries the gamer's access code.
        from utils.realtime import emit_vendor_event
        emit_vendor_event(current_app.extensions.get('socketio'), 'pay_at_cafe_accepted', accepted_event, vendor_id)
        if accepted_booking_ids:
            try:
                source_reason = {
                    "manual_email": "Accepted from email action link",
                    "auto_accept": "Auto accepted by vendor setting",
                }.get(action_source, "Accepted via dashboard")
                _log_pay_at_cafe_action(
                    vendor_id=int(vendor_id),
                    booking_ids=accepted_booking_ids,
                    action="accepted",
                    action_source=action_source,
                    reason=source_reason,
                )
            except Exception as log_err:
                current_app.logger.warning(
                    "pay_at_cafe.accept action_log_failed vendor_id=%s booking_ids=%s err=%s",
                    vendor_id,
                    accepted_booking_ids,
                    log_err,
                )

        # Emit booking events so dashboards update upcoming list in real time
        socketio = current_app.extensions.get('socketio')
        for payload in event_payloads:
            try:
                emit_booking_event(
                    socketio,
                    event="booking",
                    data=payload,
                    vendor_id=vendor_id,
                )
            except Exception as emit_error:
                current_app.logger.warning(
                    "pay_at_cafe.accept emit failed booking_id=%s err=%s",
                    payload.get("booking_id") if isinstance(payload, dict) else None,
                    emit_error,
                )
        
        return jsonify({
            "success": True,
            "message": "Booking accepted and confirmed successfully!",
            "booking_id": booking_id,
            "booking_ids": accepted_booking_ids,
            "status": "confirmed",
            "batch_id": batch_id,
            "access_code": code
        }), 200

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(
            "Error accepting pay at cafe booking booking_id=%s vendor_id=%s error=%s",
            data.get("booking_id") if isinstance(data, dict) else None,
            data.get("vendor_id") if isinstance(data, dict) else None,
            e
        )
        return jsonify({
            "success": False,
            "message": "Failed to accept booking",
            "error": str(e)
        }), 500

@booking_blueprint.route('/pay-at-cafe/reject', methods=['POST'])
@require_vendor_permission("booking.manage")
def reject_pay_at_cafe_booking():
    """Reject a pay-at-cafe booking and change status to cancelled"""
    try:
        data = request.get_json(silent=True) or {}
        booking_id = data.get('booking_id')
        vendor_id = data.get('vendor_id')
        rejection_reason = data.get('rejection_reason', 'No reason provided')
        action_source = str(data.get("action_source") or "manual_dashboard").strip().lower()
        if action_source not in {"manual_dashboard", "manual_email", "auto_reject"}:
            action_source = "manual_dashboard"

        try:
            booking_id = int(booking_id)
            vendor_id = int(vendor_id)
        except Exception:
            return jsonify({"success": False, "message": "booking_id and vendor_id must be integers"}), 400

        current_app.logger.info(f"Reject pay at cafe booking: booking_id={booking_id}, vendor_id={vendor_id}, reason={rejection_reason}")

        # Validation
        if not all([booking_id, vendor_id]):
            return jsonify({"success": False, "message": "booking_id and vendor_id are required"}), 400

        # Fetch booking
        booking = Booking.query.filter_by(id=booking_id).first()
        if not booking:
            return jsonify({"success": False, "message": "Booking not found"}), 404

        if booking.status != 'pending_acceptance':
            return jsonify({"success": False, "message": "Booking is not pending acceptance"}), 400

        # Verify vendor ownership
        available_game = AvailableGame.query.filter_by(id=booking.game_id).first()
        if not available_game or int(available_game.vendor_id) != int(vendor_id):
            return jsonify({"success": False, "message": "Unauthorized - This booking doesn't belong to your vendor"}), 403

        details = _parse_json_details(booking.squad_details)
        batch_id = details.get("batch_id")
        base_query = (
            Booking.query
            .join(AvailableGame, Booking.game_id == AvailableGame.id)
            .filter(Booking.status == 'pending_acceptance')
            .filter(AvailableGame.vendor_id == vendor_id)
        )
        bookings_to_reject = _resolve_pay_at_cafe_batch(
            base_query,
            batch_id,
            booking,
            vendor_id,
            action_label="reject",
        )

        vendor = Vendor.query.filter_by(id=vendor_id).first()
        rejected_booking_ids = []
        released_slots = []
        primary_user = None
        for booking_row in bookings_to_reject:
            available_game = AvailableGame.query.filter_by(id=booking_row.game_id).first()
            if not available_game or available_game.vendor_id != vendor_id:
                continue

            user = User.query.filter_by(id=booking_row.user_id).first()
            if primary_user is None:
                primary_user = user

            booked_date = resolve_booking_booked_date(booking_row)

            # Free the reserved capacity inside this transaction. The old
            # BookingService.release_slot only handles pending_verified rows and
            # ends with db.session.remove(), which threw away the 'cancelled'
            # status set here, so rejected requests stayed pending_acceptance.
            try:
                _release_slot_for_booking(booking_row, vendor_id, booked_date)
            except ValueError as release_err:
                # Missing schedule row: nothing to give back, still reject.
                current_app.logger.warning(
                    "pay_at_cafe.reject slot_release_skipped booking_id=%s err=%s",
                    booking_row.id,
                    release_err,
                )

            booking_row.status = 'cancelled'
            booking_row.updated_at = datetime.utcnow()
            rejected_booking_ids.append(booking_row.id)
            released_slots.append((booking_row.id, booking_row.slot_id))

        current_app.logger.info(
            "Pay-at-cafe batch rejected booking_ids=%s vendor_id=%s reason=%s",
            rejected_booking_ids, vendor_id, rejection_reason
        )

        # Commit before telling anyone: listeners refetch the pending list and
        # must not see these rows again.
        db.session.commit()
        _invalidate_pay_at_cafe_vendor_cache(int(vendor_id))
        _invalidate_user_bookings_cache(getattr(primary_user, "id", None))

        from utils.realtime import emit_vendor_event
        emit_vendor_event(current_app.extensions.get('socketio'), 'pay_at_cafe_rejected', {
            'bookingId': booking_id,
            'vendorId': vendor_id,
            'bookingIds': rejected_booking_ids,
            'batch_id': batch_id,
            'userId': booking.user_id,
            'status': 'cancelled',
            'reason': rejection_reason,
            'message': f'Your booking has been rejected by the vendor. Reason: {rejection_reason}',
            'timestamp': datetime.utcnow().isoformat()
        }, vendor_id)
        # Same shape release_slot uses, so slot grids show the capacity again.
        for released_id, released_slot in released_slots:
            try:
                emit_booking_event(current_app.extensions.get('socketio'), event='booking', data={
                    'vendor_id': vendor_id,
                    'status': 'cancelled',
                    'slot_id': released_slot,
                    'slot_status': 'available',
                    'booking_id': released_id,
                    'booking_status': 'cancelled',
                }, vendor_id=vendor_id)
            except Exception as emit_err:
                current_app.logger.warning(
                    "pay_at_cafe.reject emit_failed booking_id=%s err=%s", released_id, emit_err
                )

        if primary_user and primary_user.contact_info:
            try:
                reject_booking_mail(
                    gamer_name=primary_user.name,
                    gamer_email=primary_user.contact_info.email,
                    cafe_name=vendor.cafe_name if vendor else "Gaming Cafe",
                    reason=rejection_reason
                )
            except Exception as mail_err:
                current_app.logger.warning(
                    "pay_at_cafe.reject mail_failed booking_id=%s err=%s", booking_id, mail_err
                )
        if rejected_booking_ids:
            try:
                _log_pay_at_cafe_action(
                    vendor_id=int(vendor_id),
                    booking_ids=rejected_booking_ids,
                    action="rejected",
                    action_source=action_source,
                    reason=str(rejection_reason or "").strip() or "Rejected by vendor",
                )
            except Exception as log_err:
                current_app.logger.warning(
                    "pay_at_cafe.reject action_log_failed vendor_id=%s booking_ids=%s err=%s",
                    vendor_id,
                    rejected_booking_ids,
                    log_err,
                )
        
        return jsonify({
            "success": True,
            "message": "Booking rejected and cancelled successfully!",
            "booking_id": booking_id,
            "booking_ids": rejected_booking_ids,
            "batch_id": batch_id,
            "status": "cancelled",
            "reason": rejection_reason
        }), 200

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(f"Error rejecting pay at cafe booking: {e}")
        return jsonify({
            "success": False,
            "message": "Failed to reject booking",
            "error": str(e)
        }), 500

@booking_blueprint.route('/booking/<int:booking_id>/add-meals', methods=['POST', 'OPTIONS'])
def add_meals_to_booking(booking_id):
    """
    Add additional meals to an existing booking and update total amount
    """
    # Handle CORS preflight request
    if request.method == 'OPTIONS':
        response = make_response()
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type,Authorization")
        response.headers.add("Access-Control-Allow-Methods", "GET,PUT,POST,DELETE,OPTIONS")
        return response
    
    try:
        current_app.logger.info(f"Adding meals to booking {booking_id}")
        data = request.get_json(silent=True) or {}
        gamer_id, refused = gamer_food_orders.signed_in_gamer(
            _safe_decode_jwt_claims((request.headers.get("Authorization") or "").removeprefix("Bearer ").strip()))
        if refused is not None:
            return refused
        pay_later = bool(data.get("settle_on_release", True))
        if gamer_id:
            refused = gamer_food_orders.refusal(gamer_id, booking_id)
            if refused:
                return jsonify(success=False, message=refused[0], code=refused[1]), refused[2]
        
        # Get meals from request
        meals = data.get("meals", [])
        if not meals:
            return jsonify({"success": False, "message": "No meals provided"}), 400

        # Food for the whole table belongs to nobody in particular (services.visit_breakdown shares it).
        for_everyone = data.get("for_everyone") is True
        squad_member = data.get("squad_member") if isinstance(data.get("squad_member"), dict) and not for_everyone else None
        squad_member_position = None
        squad_member_user_id = None
        squad_member_name = None
        if squad_member:
            try:
                squad_member_position = int(squad_member.get("member_position")) if squad_member.get("member_position") is not None else None
            except (TypeError, ValueError):
                squad_member_position = None
            try:
                squad_member_user_id = int(squad_member.get("member_user_id")) if squad_member.get("member_user_id") is not None else None
            except (TypeError, ValueError):
                squad_member_user_id = None
            squad_member_name = str(squad_member.get("name") or "").strip() or None
        
        # Validate booking exists and get vendor_id
        booking = db.session.query(Booking).filter_by(id=booking_id).first()
        if not booking:
            return jsonify({"success": False, "message": "Booking not found"}), 404
        
        # Get vendor_id from the booking's game
        available_game = db.session.query(AvailableGame).filter_by(id=booking.game_id).first()
        if not available_game:
            return jsonify({"success": False, "message": "Game not found"}), 404
        
        vendor_id = available_game.vendor_id
        if gamer_id and pay_later and not gamer_food_orders.cafe_takes_orders(vendor_id):
            return jsonify(success=False, message=SELF_ORDERING_OFF_MESSAGE, code="food_ordering_off"), 403
        vendor = db.session.query(Vendor).filter_by(id=vendor_id).first()
        current_app.logger.info(f"Adding meals to booking {booking_id} for vendor {vendor_id}")
        
        squad_member_rows = (
            BookingSquadMember.query
            .filter_by(booking_id=booking_id)
            .order_by(BookingSquadMember.member_position.asc())
            .all()
        )

        if squad_member_rows and not for_everyone:
            resolved_member = None
            if squad_member_user_id is not None:
                resolved_member = next(
                    (row for row in squad_member_rows if row.member_user_id == squad_member_user_id),
                    None,
                )
            if resolved_member is None and squad_member_position is not None:
                resolved_member = next(
                    (row for row in squad_member_rows if int(row.member_position or 0) == int(squad_member_position)),
                    None,
                )
            if resolved_member is None and squad_member_name:
                normalized_name = squad_member_name.strip().lower()
                resolved_member = next(
                    (row for row in squad_member_rows if str(row.name_snapshot or "").strip().lower() == normalized_name),
                    None,
                )
            from services.session_players import player_count
            unnamed = bool(resolved_member is None and squad_member_position
                           and 1 < squad_member_position <= player_count(booking.squad_details))
            if unnamed:
                # A player nobody named yet still gets their own food.
                from types import SimpleNamespace
                resolved_member = SimpleNamespace(member_position=squad_member_position, member_user_id=None,
                                                  name_snapshot=f"Player {squad_member_position}")
            if resolved_member is None:
                # Default to captain for squad bookings when the client omits or partially sends member info.
                resolved_member = next((row for row in squad_member_rows if bool(row.is_captain)), None) or squad_member_rows[0]

            squad_member_position = int(resolved_member.member_position or 0) or squad_member_position
            squad_member_user_id = int(resolved_member.member_user_id) if resolved_member.member_user_id else squad_member_user_id
            squad_member_name = str(resolved_member.name_snapshot or squad_member_name or "").strip() or squad_member_name
            squad_member = {
                "member_position": squad_member_position,
                "member_user_id": squad_member_user_id,
                "name": squad_member_name,
            }

        # Validate and process meals
        meal_details = []
        total_meals_cost = 0
        
        for meal in meals:
            menu_item_id = meal.get('menu_item_id')
            try:
                quantity = int(meal.get('quantity', 1) or 1)
            except (TypeError, ValueError):
                return jsonify({"success": False, "message": "Invalid meal quantity"}), 400
            
            if not menu_item_id or quantity <= 0:
                return jsonify({"success": False, "message": "Invalid meal data provided"}), 400
            
            # Validate menu item
            menu_item = db.session.query(ExtraServiceMenu).join(
                ExtraServiceCategory
            ).filter(
                ExtraServiceMenu.id == menu_item_id,
                ExtraServiceCategory.vendor_id == vendor_id,
                ExtraServiceMenu.is_active == True,
                ExtraServiceCategory.is_active == True
            ).first()
            
            if not menu_item:
                return jsonify({
                    "success": False,
                    "message": f"Invalid or inactive menu item {menu_item_id} for this vendor"
                }), 400

            stock_ok, stock_error = _ensure_menu_stock_available(menu_item, quantity)
            if not stock_ok:
                return jsonify({
                    "success": False,
                    "message": stock_error
                }), 400
            
            item_total = menu_item.price * quantity
            total_meals_cost += item_total
            
            meal_details.append({
                'menu_item': menu_item,
                'quantity': quantity,
                'unit_price': menu_item.price,
                'total_price': item_total
            })
            
            current_app.logger.info(f"Adding meal: {menu_item.name} x {quantity} = ₹{item_total}")
        
        # A gamer paying now has already paid through the gateway, whatever label the app sent.
        gamer_payment_id = None
        if gamer_id and not pay_later and total_meals_cost > 0:
            gamer_payment_id = gamer_food_orders.claim_payment(gamer_id, booking_id, float(total_meals_cost))
            if not gamer_payment_id:
                db.session.rollback()
                current_app.logger.error("add_meals.payment_not_found booking_id=%s total=%s", booking_id, total_meals_cost)
                return jsonify(success=False, code="food_payment_not_found",
                               message="We could not find a payment for this food. If you paid, Hash support will refund it."), 409

        # Create booking extra services for the existing booking
        for meal_detail in meal_details:
            _consume_menu_stock(meal_detail['menu_item'], int(meal_detail['quantity'] or 0))
            booking_extra_service = BookingExtraService(
                booking_id=booking_id,
                menu_item_id=meal_detail['menu_item'].id,
                quantity=meal_detail['quantity'],
                unit_price=meal_detail['unit_price'],
                total_price=meal_detail['total_price']
            )
            db.session.add(booking_extra_service)
            current_app.logger.info(f"Created extra service for booking {booking_id}: {meal_detail['menu_item'].name}")

        # Persist member-level meal attribution inside squad_details ledger for audit/billing clarity.
        if squad_member:
            existing_squad_details = booking.squad_details if isinstance(booking.squad_details, dict) else {}
            ledger = existing_squad_details.get("member_meal_ledger")
            if not isinstance(ledger, list):
                ledger = []
            ledger_entry = {
                "added_at": datetime.utcnow().isoformat(),
                "member_position": squad_member_position,
                "member_user_id": squad_member_user_id,
                "member_name": squad_member_name,
                "meals_total": float(total_meals_cost),
                "meals": [
                    {
                        "menu_item_id": int(detail["menu_item"].id),
                        "name": str(detail["menu_item"].name),
                        "quantity": int(detail["quantity"]),
                        "unit_price": float(detail["unit_price"]),
                        "total_price": float(detail["total_price"]),
                    }
                    for detail in meal_details
                ],
            }
            ledger.append(ledger_entry)
            updated_squad_details = dict(existing_squad_details)
            updated_squad_details["enabled"] = bool(updated_squad_details.get("enabled", True))
            updated_squad_details["member_meal_ledger"] = ledger
            booking.squad_details = updated_squad_details
        
        actor = resolve_transaction_actor(request, default_source="app" if gamer_id else "dashboard")
        # Default behavior for in-session meal additions:
        # keep transaction pending and settle at end of session from Extra Payment overlay.
        settle_on_release = pay_later
        requested_mode = str(data.get("mode_of_payment") or "pending").strip().lower()
        if gamer_id and not settle_on_release:
            requested_mode = "payment_gateway" if gamer_payment_id else "free"
        if not settle_on_release and requested_mode in {"", "pending"}:
            return jsonify({
                "success": False,
                "message": "mode_of_payment is required when settle_on_release is false"
            }), 400
        mode_for_transaction = "pending" if settle_on_release else requested_mode
        from services.cash_shift_guard import cash_shift_block
        blocked = cash_shift_block(vendor_id, mode_for_transaction)
        if blocked:
            return blocked
        payment_use_case = (
            "pay_at_cafe"
            if settle_on_release
            else normalize_payment_use_case(mode_for_transaction, actor["source_channel"])
        )
        settlement_status = "pending" if settle_on_release else resolve_settlement_status(payment_use_case)

        # Create additional transaction record for meal increment only.
        user = db.session.query(User).filter_by(id=booking.user_id).first()
        # The day played, like the booking's other charges: the UTC day is still yesterday until 5:30 AM here.
        booked_date = resolve_booking_booked_date(booking)
        # A session billed with a cafe membership gets the plan's food % on food added later too.
        member_food_discount = 0.0
        booked_membership = (booking.squad_details or {}).get("membership") if isinstance(booking.squad_details, dict) else None
        if booked_membership and total_meals_cost > 0 and not gamer_payment_id:
            from services.memberships import rupees
            member_food_discount = float(min(
                rupees(total_meals_cost),
                rupees(Decimal(str(total_meals_cost)) * int(booked_membership.get("food_percent") or 0) / 100),
            ))
        meals_payable = max(float(total_meals_cost) - member_food_discount, 0.0)
        gst = calculate_gst_breakdown(vendor_id, meals_payable)
        
        # Food settled at the cafe carries no app fee, whoever ordered it.
        app_fee_amount = 0.0 if gamer_id and settle_on_release else resolve_app_fee_amount(
            meals_payable,
            data,
            source_channel=actor["source_channel"],
        )
        additional_transaction = Transaction(
            booking_id=booking_id,
            vendor_id=vendor_id,
            user_id=booking.user_id,
            booked_date=booked_date,
            booking_date=datetime.utcnow().date(),
            booking_time=datetime.utcnow().time(),
            user_name=user.name if user else "Unknown User",
            original_amount=total_meals_cost,
            discounted_amount=member_food_discount,
            amount=meals_payable,
            mode_of_payment=mode_for_transaction,
            payment_use_case=payment_use_case,
            booking_type="additional_meals",
            settlement_status=settlement_status,
            source_channel=actor["source_channel"],
            initiated_by_staff_id=actor["staff_id"],
            initiated_by_staff_name=actor["staff_name"],
            initiated_by_staff_role=actor["staff_role"],
            base_amount=0.0,
            meals_amount=total_meals_cost,
            controller_amount=0.0,
            waive_off_amount=member_food_discount,
            app_fee_amount=float(app_fee_amount or 0.0),
            taxable_amount=gst["taxable_amount"],
            gst_rate=gst["gst_rate"],
            cgst_amount=gst["cgst_amount"],
            sgst_amount=gst["sgst_amount"],
            igst_amount=gst["igst_amount"],
            total_with_tax=gst["total_with_tax"],
            reference_id=gamer_payment_id,
        )
        db.session.add(additional_transaction)
        if squad_member:
            # Ties the charge to the player it was for.
            db.session.flush()
            named = {**ledger_entry, "transaction_id": int(additional_transaction.id)}
            booking.squad_details = {**booking.squad_details, "member_meal_ledger": ledger[:-1] + [named]}
        
        # Commit database changes first
        db.session.commit()
        current_app.logger.info(f"✅ Database changes committed for booking {booking_id}")
        _invalidate_user_bookings_cache(booking.user_id)

        # Emit a payment update event for realtime dashboards.
        socketio = current_app.extensions.get('socketio')
        if socketio:
            payload = {
                "vendorId": int(vendor_id),
                "bookingId": int(booking_id),
                "slotId": int(booking.slot_id) if booking.slot_id else None,
                "userId": int(booking.user_id) if booking.user_id else None,
                "username": user.name if user else None,
                "game_id": int(booking.game_id) if booking.game_id else None,
                "date": resolve_booking_booked_date(booking).isoformat(),
                "event": "meals_added",
                "settle_on_release": bool(settle_on_release),
                "payment_use_case": payment_use_case,
                "settlement_status": settlement_status,
                "amount_added": float(meals_payable),
                "membership_discount_amount": member_food_discount,
            }
            try:
                socketio.emit("booking_payment_update", payload, to=f"vendor_{int(vendor_id)}")
            except TypeError:
                socketio.emit("booking_payment_update", payload, room=f"vendor_{int(vendor_id)}")
        
        email_sent_to = None
        # ✅ NEW: Send email notification with meal details using dedicated function
        try:
            if user:
                contact_info = db.session.query(ContactInfo).filter_by(
                    parent_id=user.id, 
                    parent_type='user'
                ).first()
                
                slot = db.session.query(Slot).filter_by(id=booking.slot_id).first()
                
                if contact_info and contact_info.email:
                    # Prepare meal details for email
                    email_meal_details = []
                    for detail in meal_details:
                        email_meal_details.append({
                            'name': detail['menu_item'].name,
                            'quantity': detail['quantity'],
                            'unit_price': float(detail['unit_price']),
                            'total_price': float(detail['total_price'])
                        })
                    
                    summary_for_email = compute_booking_financial_summary(booking_id)
                    updated_total = float(summary_for_email["total_charged"])
                    
                    # Format slot time
                    if slot and slot.start_time and slot.end_time:
                        slot_time = f"{slot.start_time.strftime('%I:%M %p')} - {slot.end_time.strftime('%I:%M %p')}"
                    else:
                        slot_time = "N/A"
                    
                    # ✅ Use the dedicated meals_added_mail function
                    from services.mail_service import meals_added_mail
                    
                    meals_added_mail(
                        gamer_name=user.name,
                        gamer_email=contact_info.email,
                        cafe_name=vendor.cafe_name if vendor else "Gaming Cafe",
                        booking_id=booking.id,
                        slot_time=slot_time,
                        added_meals=email_meal_details,
                        meals_total=float(total_meals_cost),
                        updated_booking_total=updated_total,
                        app_fee_amount=float(summary_for_email.get("total_app_fee", 0.0) or 0.0),
                        net_total=float(summary_for_email.get("net_total", 0.0) or 0.0),
                        booking_date=booking.created_at.strftime('%Y-%m-%d') if booking.created_at else datetime.utcnow().strftime('%Y-%m-%d')
                    )
                    
                    current_app.logger.info(f"✅ Meals added email sent successfully to {contact_info.email}")
                    email_sent_to = contact_info.email
                else:
                    current_app.logger.warning(f"⚠️ No email address found for user {user.id}")
        except Exception as email_error:
            # Don't fail the request if email fails - log and continue
            current_app.logger.error(f"❌ Failed to send email notification: {str(email_error)}")
            import traceback
            current_app.logger.error(f"Email error traceback: {traceback.format_exc()}")
        
        current_app.logger.info(f"✅ Successfully added {len(meal_details)} meals to booking {booking_id}, total cost: ₹{total_meals_cost}")
        summary = compute_booking_financial_summary(booking_id)
        
        # Return success response with all details
        return jsonify({
            "success": True,
            "message": "Meals added successfully",
            "booking_id": booking_id,
            "total_meals_cost": float(total_meals_cost),
            "membership_discount_amount": member_food_discount,
            "squad_member": {
                "member_position": squad_member_position,
                "member_user_id": squad_member_user_id,
                "member_name": squad_member_name,
            } if squad_member else None,
            "payment_status": {
                "label": "Extra Payment Required" if summary["amount_due"] > 0 else "Settled",
                "amount_paid": summary["amount_paid"],
                "amount_due": summary["amount_due"],
                "total_charged": summary["total_charged"],
            },
            "added_meals": [
                {
                    "name": detail['menu_item'].name,
                    "category": detail['menu_item'].category.name,
                    "quantity": detail['quantity'],
                    "unit_price": float(detail['unit_price']),
                    "total_price": float(detail['total_price'])
                }
                for detail in meal_details
            ],
            "email_sent": email_sent_to,
            "financial_summary": summary
        }), 200
        
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f'❌ Failed to add meals to booking {booking_id}: {str(e)}')
        import traceback
        current_app.logger.error(f'Traceback: {traceback.format_exc()}')
        return jsonify({
            "success": False,
            "message": "Failed to add meals",
            "error": str(e)
        }), 500


@booking_blueprint.route('/booking/<int:booking_id>/payment-summary', methods=['GET'])
def booking_payment_summary(booking_id):
    try:
        booking = Booking.query.filter_by(id=booking_id).first()
        if not booking:
            return jsonify({"success": False, "message": "Booking not found"}), 404

        summary = compute_booking_financial_summary(booking_id)
        response = jsonify({
            "success": True,
            "payment_status": {
                "label": "Extra Payment Required" if summary["amount_due"] > 0 else "Settled",
                "amount_paid": summary["amount_paid"],
                "amount_due": summary["amount_due"],
                "total_charged": summary["total_charged"],
            },
            "financial_summary": summary,
            "squad_member_meal_ledger": (
                booking.squad_details.get("member_meal_ledger", [])
                if isinstance(booking.squad_details, dict)
                else []
            ),
        })
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
        return response, 200
    except Exception as e:
        current_app.logger.error(f"Failed to build booking payment summary for {booking_id}: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 500


@booking_blueprint.route('/booking/<int:booking_id>/played-time-quote', methods=['GET'])
@require_vendor_permission("booking.manage")
def booking_played_time_quote(booking_id):
    """What an unpaid pay-later booking costs if play ends now (or at played_until)."""
    from services import played_time as played_time_billing
    from services.overtime_quote import parse_played_until, OvertimeError
    booking = Booking.query.filter_by(id=booking_id).first()
    if not booking:
        return jsonify(success=False, message='Booking not found'), 404
    rows = Transaction.query.filter(Transaction.booking_id == booking_id).all()
    try:
        result = played_time_billing.quote(db.session, int(g.vendor_id), booking, rows,
                                           played_until=parse_played_until(request.args.get('played_until')))
    except OvertimeError as exc:
        return jsonify(success=False, message=exc.message), exc.status
    response = jsonify(success=True, quote=result)
    response.headers['Cache-Control'] = 'no-store'
    return response, 200


@booking_blueprint.route('/booking/<int:booking_id>/settle-pending', methods=['POST'])
@require_vendor_permission("booking.manage")
def settle_pending_booking_transactions(booking_id):
    """
    Settle pending end-of-session charges for a booking.
    By default settles only extra and additional_meals transactions.
    """
    try:
        body = request.get_json(silent=True) or {}
        mode = str(body.get("mode_of_payment") or "").strip().lower()
        waive_off_amount = float(body.get("waive_off_amount") or 0.0)
        # Paid in more than one way: [{mode, amount}]. Rows are settled as one, then split.
        # A squad may add who paid each amount: {player: position, name}.
        from services import desk_payments, player_payments
        try:
            parts = desk_payments.parse_parts(body.get("payments"), allow_credit=True)
            player_shares = player_payments.parse(body.get("payments"))
        except desk_payments.PaymentError as exc:
            return jsonify(success=False, message=exc.message), exc.status
        if parts:
            mode = next((m for m in parts if m != "monthly_credit"), "monthly_credit")
        if not mode:
            return jsonify({"success": False, "message": "mode_of_payment is required"}), 400
        if mode not in {'cash', 'card', 'upi', 'pay_at_cafe', 'monthly_credit'}:
            return jsonify(success=False, message='Use cash, cafe UPI/card or monthly credit for desk settlement'), 400
        # Collecting accrued charges is independent of new-booking payment options.


        booking = Booking.query.filter_by(id=booking_id).first()
        if not booking:
            return jsonify({"success": False, "message": "Booking not found"}), 404
        from services.cash_shift_guard import cash_shift_block
        blocked = cash_shift_block(booking.game.vendor_id if booking.game else None, "cash" if parts and "cash" in parts else mode)
        if blocked:
            return blocked

        # Pay-later time is charged only up to when play ended.
        played_time = None
        if body.get("bill_played_time"):
            from services import played_time as played_time_billing
            from services.overtime_quote import parse_played_until, OvertimeError
            vendor_of_booking = booking.game.vendor_id if booking.game else g.vendor_id
            booking_rows = Transaction.query.filter(Transaction.booking_id == booking_id).with_for_update().all()
            try:
                played_time = played_time_billing.apply(
                    db.session, vendor_of_booking, booking, booking_rows,
                    played_until=parse_played_until(body.get("played_until")))
            except OvertimeError as exc:
                db.session.rollback()
                return jsonify(success=False, message=exc.message), exc.status

        include_types = body.get("booking_types") or ["extra", "additional_meals", "pay_at_cafe"]
        include_types = [str(x).strip().lower() for x in include_types if str(x).strip()]
        if not include_types:
            include_types = ["extra", "additional_meals", "pay_at_cafe"]

        actor = resolve_transaction_actor(request)
        payment_use_case = normalize_payment_use_case(mode, actor["source_channel"])
        credit_account = None
        staff_family = None
        if payment_use_case == "monthly_credit" or (parts and "monthly_credit" in parts):
            from services.staff_family import credit_note, for_booking
            staff_family = for_booking(booking.game.vendor_id if booking.game else 0, booking.id)
            credit_account = MonthlyCreditAccount.query.filter_by(
                vendor_id=booking.game.vendor_id if booking.game else None,
                user_id=staff_family["credit_user_id"] if staff_family else booking.user_id,
                is_active=True
            ).with_for_update().first()
            if not credit_account:
                return jsonify({
                    "success": False,
                    "message": "Monthly credit account not configured for this customer."
                }), 400

        pending_rows = (
            Transaction.query
            .filter(Transaction.booking_id == booking_id)
            .filter(func.lower(Transaction.booking_type).in_(include_types))
            .filter(or_(
                Transaction.settlement_status.is_(None),
                func.lower(Transaction.settlement_status).in_(["pending", "unpaid", "due"])
            ))
            .all()
        )

        pending_total = 0.0
        for tx in pending_rows:
            line_total = float(tx.total_with_tax or 0) if float(tx.total_with_tax or 0) > 0 else float(tx.amount or 0)
            pending_total += max(line_total, 0.0)

        applied_waive_off = min(max(waive_off_amount, 0.0), pending_total)
        # What goes on credit: everything, or only that part of a split payment.
        credit_charge = max(pending_total - applied_waive_off, 0.0)
        if parts:
            try:
                parts = desk_payments.fit(parts, int(round(credit_charge * 100)))
            except desk_payments.PaymentError as exc:
                db.session.rollback()
                return jsonify(success=False, message=exc.message), exc.status
            credit_charge = parts.get("monthly_credit", 0) / 100
        if credit_account:
            projected_credit_charge = credit_charge
            credit_limit_error = validate_monthly_credit_capacity(credit_account, projected_credit_charge)
            if credit_limit_error:
                return jsonify(credit_limit_error), 400

        # Keep discount auditable via a dedicated negative transaction.
        if applied_waive_off > 0:
            discount_tx = Transaction(
                booking_id=booking_id,
                vendor_id=(pending_rows[0].vendor_id if pending_rows else None),
                user_id=booking.user_id,
                booked_date=resolve_booking_booked_date(booking),
                booking_date=datetime.utcnow().date(),
                booking_time=datetime.utcnow().time(),
                user_name=(pending_rows[0].user_name if pending_rows else "Unknown User"),
                original_amount=applied_waive_off,
                discounted_amount=applied_waive_off,
                amount=-applied_waive_off,
                mode_of_payment=mode,
                payment_use_case=normalize_payment_use_case(mode, actor["source_channel"]),
                booking_type="settlement_waive_off",
                settlement_status="completed",
                source_channel=actor["source_channel"],
                initiated_by_staff_id=actor["staff_id"],
                initiated_by_staff_name=actor["staff_name"],
                initiated_by_staff_role=actor["staff_role"],
                base_amount=0.0,
                meals_amount=0.0,
                controller_amount=0.0,
                waive_off_amount=applied_waive_off,
                app_fee_amount=0.0,
                taxable_amount=0.0,
                gst_rate=0.0,
                cgst_amount=0.0,
                sgst_amount=0.0,
                igst_amount=0.0,
                total_with_tax=-applied_waive_off
            )
            db.session.add(discount_tx)
        else:
            discount_tx = None

        settled_amount = 0.0
        settled_ids = []
        settled_at = datetime.utcnow()
        for tx in pending_rows:
            line_total = float(tx.total_with_tax or 0) if float(tx.total_with_tax or 0) > 0 else float(tx.amount or 0)
            settled_amount += line_total
            if payment_use_case != "monthly_credit":
                # Money is collected now: stamp the row with the collection time so the cash
                # lands in the shift (and day) that actually took it, not when the charge accrued.
                tx.booking_date = settled_at.date()
                tx.booking_time = settled_at.time()
                tx.created_at = settled_at
            tx.mode_of_payment = mode
            tx.payment_use_case = payment_use_case
            tx.settlement_status = "pending" if payment_use_case == "monthly_credit" else "completed"
            tx.source_channel = actor["source_channel"]
            tx.initiated_by_staff_id = actor["staff_id"]
            tx.initiated_by_staff_name = actor["staff_name"]
            tx.initiated_by_staff_role = actor["staff_role"]
            settled_ids.append(tx.id)

        if parts and settled_ids:
            db.session.flush()
            desk_payments.allocate_ids(settled_ids + ([discount_tx.id] if discount_tx else []), parts)
            player_payments.add(booking_id, player_shares, parts)

        if credit_account and credit_charge > 0:
            due_date = compute_credit_due_date(
                datetime.utcnow().date(),
                credit_account.billing_cycle_day
            )
            db.session.add(
                MonthlyCreditLedger(
                    account_id=credit_account.id,
                    transaction_id=None,
                    entry_type="charge",
                    amount=credit_charge,
                    description=f"Pending session settlement #{booking_id}{credit_note(staff_family)}",
                    booked_date=datetime.utcnow().date(),
                    due_date=due_date,
                    source_channel=actor["source_channel"],
                    staff_id=actor["staff_id"],
                    staff_name=actor["staff_name"],
                )
            )
            credit_account.outstanding_amount = float(credit_account.outstanding_amount or 0) + credit_charge

        db.session.commit()

        summary = compute_booking_financial_summary(booking_id)
        return jsonify({
            "success": True,
            "booking_id": booking_id,
            "settled_transaction_ids": settled_ids,
            "settled_count": len(settled_ids),
            "settled_amount": round(max(settled_amount - applied_waive_off, 0.0), 2),
            "applied_waive_off": round(applied_waive_off, 2),
            "played_time": played_time,
            "payment_status": {
                "label": "Extra Payment Required" if summary["amount_due"] > 0 else "Settled",
                "amount_paid": summary["amount_paid"],
                "amount_due": summary["amount_due"],
                "total_charged": summary["total_charged"],
            },
            "financial_summary": summary
        }), 200
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Failed to settle pending charges for booking {booking_id}: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 500



def _ist_now_naive() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def _to_ist_iso(dt_value: datetime):
    if not dt_value:
        return None
    try:
        if dt_value.tzinfo is None:
            if hasattr(IST, "localize"):
                return IST.localize(dt_value).isoformat()
            return dt_value.replace(tzinfo=IST).isoformat()
        return dt_value.astimezone(IST).isoformat()
    except Exception:
        return dt_value.isoformat()


def _slot_window_for_date(slot_date: date, start_time_obj, end_time_obj):
    start_dt = datetime.combine(slot_date, start_time_obj)
    end_dt = datetime.combine(slot_date, end_time_obj)
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    return start_dt, end_dt


def _resolve_current_booking_id_for_console(vendor_id: int, console_id: int, game_id: int = None, user_id: int = None):
    booking_table = f"VENDOR_{int(vendor_id)}_DASHBOARD"
    filters = ["console_id = :console_id", "book_status = 'current'"]
    params = {"console_id": int(console_id)}
    if game_id is not None:
        filters.append("game_id = :game_id")
        params["game_id"] = int(game_id)
    if user_id is not None:
        filters.append("user_id = :user_id")
        params["user_id"] = int(user_id)

    row = db.session.execute(
        text(
            f"""
            SELECT book_id
            FROM {booking_table}
            WHERE {' AND '.join(filters)}
            ORDER BY date DESC, end_time DESC
            LIMIT 1
            """
        ),
        params,
    ).fetchone()
    return int(row.book_id) if row and row.book_id is not None else None


def _resolve_booking_id_from_access_code(vendor_id: int, access_code: str, game_id: int = None):
    if not access_code:
        return None
    query = """
        SELECT b.id AS booking_id
        FROM access_booking_codes a
        JOIN bookings b ON b.access_code_id = a.id
        JOIN available_games ag ON ag.id = b.game_id
        WHERE a.access_code = :access_code
          AND ag.vendor_id = :vendor_id
    """
    params = {"access_code": str(access_code).strip(), "vendor_id": int(vendor_id)}
    if game_id is not None:
        query += " AND b.game_id = :game_id"
        params["game_id"] = int(game_id)
    query += " ORDER BY b.id DESC LIMIT 1"
    row = db.session.execute(text(query), params).fetchone()
    return int(row.booking_id) if row and row.booking_id is not None else None


def _resolve_extension_candidate(vendor_id: int, current_booking_id: int, requested_game_id: int = None):
    booking = Booking.query.filter_by(id=int(current_booking_id)).first()
    if not booking:
        return None, {"code": 404, "message": "Current booking not found"}

    game_id = _coerce_int_value(requested_game_id, _coerce_int_value(booking.game_id, 0)) or 0
    if not game_id:
        return None, {"code": 400, "message": "game_id missing for current booking"}

    current_slot = Slot.query.filter_by(id=int(booking.slot_id), gaming_type_id=int(game_id)).first()
    if not current_slot:
        return None, {"code": 404, "message": "Current booking slot not found"}

    available_game = AvailableGame.query.filter_by(id=int(game_id), vendor_id=int(vendor_id)).first()
    if not available_game:
        return None, {"code": 404, "message": "Game is not configured for vendor"}

    booked_date = resolve_booking_booked_date(booking)
    next_slot_date = booked_date + timedelta(days=1) if current_slot.end_time <= current_slot.start_time else booked_date

    next_slot = (
        Slot.query
        .filter(
            Slot.gaming_type_id == int(game_id),
            Slot.start_time == current_slot.end_time
        )
        .order_by(Slot.end_time.asc())
        .first()
    )
    if not next_slot:
        return None, {"code": 200, "message": "No immediate next slot configured for this game"}

    # Self-heal missing VENDOR_<id>_SLOT rows for next slot date.
    try:
        _ensure_vendor_slot_rows_for_date(
            vendor_id=int(vendor_id),
            game_id=int(game_id),
            booked_date_obj=next_slot_date,
            slot_ids=[int(next_slot.id)],
        )
    except Exception:
        current_app.logger.warning(
            "Could not self-heal next-slot row vendor_id=%s game_id=%s date=%s slot_id=%s",
            vendor_id,
            game_id,
            next_slot_date,
            getattr(next_slot, "id", None),
        )

    reason = _precheck_slot_booking_eligibility(
        vendor_id=int(vendor_id),
        slot_id=int(next_slot.id),
        booked_date_obj=next_slot_date,
        required_units=1,
    )

    if reason == "Slot row not found for selected date.":
        try:
            _ensure_vendor_slot_rows_for_date(
                vendor_id=int(vendor_id),
                game_id=int(game_id),
                booked_date_obj=next_slot_date,
                slot_ids=[int(next_slot.id)],
            )
            reason = _precheck_slot_booking_eligibility(
                vendor_id=int(vendor_id),
                slot_id=int(next_slot.id),
                booked_date_obj=next_slot_date,
                required_units=1,
            )
        except Exception:
            current_app.logger.warning(
                "Next-slot row retry failed vendor_id=%s game_id=%s date=%s slot_id=%s",
                vendor_id,
                game_id,
                next_slot_date,
                getattr(next_slot, "id", None),
            )

    start_dt, end_dt = _slot_window_for_date(next_slot_date, next_slot.start_time, next_slot.end_time)
    current_start_dt, current_end_dt = _slot_window_for_date(booked_date, current_slot.start_time, current_slot.end_time)

    effective_price = float(
        get_effective_price_for_schedule(int(vendor_id), available_game, next_slot_date, next_slot) or 0.0
    )
    available_slot_row = db.session.execute(
        text(
            f"""
            SELECT available_slot
            FROM VENDOR_{int(vendor_id)}_SLOT
            WHERE vendor_id = :vendor_id AND date = :slot_date AND slot_id = :slot_id
            """
        ),
        {"vendor_id": int(vendor_id), "slot_date": next_slot_date, "slot_id": int(next_slot.id)},
    ).fetchone()
    available_slots = int(available_slot_row.available_slot) if available_slot_row and available_slot_row.available_slot is not None else 0

    return {
        "vendor_id": int(vendor_id),
        "current_booking_id": int(booking.id),
        "user_id": int(booking.user_id),
        "game_id": int(game_id),
        "current_slot_id": int(current_slot.id),
        "current_slot_date": booked_date,
        "current_start_dt": current_start_dt,
        "current_end_dt": current_end_dt,
        "next_slot_id": int(next_slot.id),
        "next_slot_date": next_slot_date,
        "next_start_dt": start_dt,
        "next_end_dt": end_dt,
        "price": round(float(effective_price), 2),
        "available_slots": available_slots,
        "is_available": reason is None and available_slots > 0,
        "reason": reason,
        "available_game_name": available_game.game_name,
    }, None


@booking_blueprint.route('/kiosk/next-slot/check/vendor/<int:vendor_id>', methods=['POST'])
def kiosk_check_next_slot(vendor_id):
    """
    Checks whether immediate next slot can be reserved for session continuation.
    """
    try:
        body = request.get_json(silent=True) or {}
        current_booking_id = _coerce_int_value(
            body.get("current_booking_id") or body.get("currentBookingId") or body.get("booking_id")
        )
        game_id = _coerce_int_value(body.get("game_id") or body.get("gameId"))
        console_id = _coerce_int_value(body.get("console_id") or body.get("consoleId"))
        user_id = _coerce_int_value(body.get("user_id") or body.get("userId"))
        access_code = body.get("access_code") or body.get("accessCode")

        if not current_booking_id and console_id is not None:
            try:
                current_booking_id = _resolve_current_booking_id_for_console(
                    vendor_id=int(vendor_id),
                    console_id=int(console_id),
                    game_id=game_id,
                    user_id=user_id,
                )
            except Exception:
                current_booking_id = None

        if not current_booking_id and access_code:
            current_booking_id = _resolve_booking_id_from_access_code(
                vendor_id=int(vendor_id),
                access_code=str(access_code),
                game_id=game_id,
            )

        if not current_booking_id:
            return jsonify({
                "success": False,
                "can_extend": False,
                "message": "current_booking_id is required (or provide console_id tied to a current session / access_code)"
            }), 400

        candidate, err = _resolve_extension_candidate(
            vendor_id=int(vendor_id),
            current_booking_id=int(current_booking_id),
            requested_game_id=game_id,
        )
        if err and int(err.get("code", 500)) != 200:
            return jsonify({"success": False, "can_extend": False, "message": err.get("message")}), int(err.get("code", 500))

        if not candidate:
            return jsonify({
                "success": True,
                "can_extend": False,
                "message": err.get("message") if err else "No next slot found",
                "candidate": None,
            }), 200

        return jsonify({
            "success": True,
            "can_extend": bool(candidate["is_available"]),
            "message": "Next slot available" if candidate["is_available"] else (candidate["reason"] or "Next slot unavailable"),
            "current_booking": {
                "booking_id": candidate["current_booking_id"],
                "slot_id": candidate["current_slot_id"],
                "start_time_ist": _to_ist_iso(candidate["current_start_dt"]),
                "end_time_ist": _to_ist_iso(candidate["current_end_dt"]),
            },
            "candidate": {
                "slot_id": candidate["next_slot_id"],
                "booked_date": candidate["next_slot_date"].isoformat(),
                "start_time_ist": _to_ist_iso(candidate["next_start_dt"]),
                "end_time_ist": _to_ist_iso(candidate["next_end_dt"]),
                "amount": candidate["price"],
                "available_slots": int(candidate["available_slots"]),
                "payment_mode": "pay_at_cafe_pending",
                "settlement_status": "pending",
                "reason": candidate["reason"],
            },
            "checked_at_ist": _to_ist_iso(_ist_now_naive()),
        }), 200
    except Exception as e:
        current_app.logger.exception("kiosk_check_next_slot error")
        return jsonify({"success": False, "can_extend": False, "message": "Server error", "error": str(e)}), 500


@booking_blueprint.route('/kiosk/next-slot/vendor/<int:vendor_id>', methods=['POST'])
def kiosk_book_next_slot(vendor_id):
    """
    Books the immediate next slot for kiosk continuation.
    - Charges are recorded as unpaid (settlement_status='pending')
    - Session can auto-start if slot time already began.
    """
    try:
        body = request.get_json(silent=True) or {}
        console_id = _coerce_int_value(body.get("console_id") or body.get("consoleId"))
        game_id = _coerce_int_value(body.get("game_id") or body.get("gameId") or body.get("GameId"))
        current_booking_id = _coerce_int_value(
            body.get("current_booking_id") or body.get("currentBookingId") or body.get("booking_id")
        )
        user_id = _coerce_int_value(body.get("user_id") or body.get("userId"))
        access_code = body.get("access_code") or body.get("accessCode")
        auto_start = bool(body.get("auto_start") if body.get("auto_start") is not None else body.get("autoStart", True))

        if console_id is None:
            return jsonify({"success": False, "message": "console_id is required"}), 400

        if not current_booking_id:
            current_booking_id = _resolve_current_booking_id_for_console(
                vendor_id=int(vendor_id),
                console_id=int(console_id),
                game_id=game_id,
                user_id=user_id,
            )

        if not current_booking_id and access_code:
            current_booking_id = _resolve_booking_id_from_access_code(
                vendor_id=int(vendor_id),
                access_code=str(access_code),
                game_id=game_id,
            )

        if not current_booking_id:
            return jsonify({
                "success": False,
                "message": "Unable to resolve current_booking_id. Pass current_booking_id or ensure console has an active current booking / valid access_code."
            }), 400

        candidate, err = _resolve_extension_candidate(
            vendor_id=int(vendor_id),
            current_booking_id=int(current_booking_id),
            requested_game_id=game_id,
        )
        if err and int(err.get("code", 500)) != 200:
            return jsonify({"success": False, "message": err.get("message")}), int(err.get("code", 500))
        if not candidate:
            return jsonify({"success": False, "message": err.get("message") if err else "No next slot found"}), 409

        requested_slot_id = _coerce_int_value(body.get("slot_id") or body.get("slotId"))
        if requested_slot_id is not None and int(requested_slot_id) != int(candidate["next_slot_id"]):
            return jsonify({
                "success": False,
                "message": "Requested slot does not match immediate next slot candidate",
                "expected_slot_id": int(candidate["next_slot_id"]),
            }), 409

        if not candidate["is_available"]:
            return jsonify({
                "success": False,
                "message": candidate["reason"] or "Next slot unavailable",
                "candidate_slot_id": int(candidate["next_slot_id"]),
                "available_slots": int(candidate["available_slots"]),
            }), 409

        vendor_slot_table = f"VENDOR_{int(vendor_id)}_SLOT"
        booking_table = f"VENDOR_{int(vendor_id)}_DASHBOARD"
        console_table = f"VENDOR_{int(vendor_id)}_CONSOLE_AVAILABILITY"

        # Idempotency guard for kiosk retries/network retries:
        # if continuation already exists for this current booking + next slot, return it.
        existing_tx = (
            Transaction.query
            .filter(
                Transaction.vendor_id == int(vendor_id),
                Transaction.reference_id == f"kiosk-extension:{int(current_booking_id)}",
            )
            .order_by(Transaction.id.desc())
            .first()
        )
        if existing_tx and existing_tx.booking_id:
            existing_booking = Booking.query.filter_by(id=int(existing_tx.booking_id)).first()
            if existing_booking and int(existing_booking.slot_id or 0) == int(candidate["next_slot_id"]):
                existing_status = "current" if str(existing_booking.status or "").lower() == "checked_in" else "upcoming"
                return jsonify({
                    "success": True,
                    "message": "Continuation slot already booked",
                    "booking_id": int(existing_booking.id),
                    "previous_booking_id": int(current_booking_id),
                    "slot_id": int(candidate["next_slot_id"]),
                    "book_status": existing_status,
                    "auto_started": bool(str(existing_booking.status or "").lower() == "checked_in"),
                    "settlement_status": str(existing_tx.settlement_status or "pending"),
                    "amount_due": float(existing_tx.amount or 0.0),
                    "payment_use_case": str(existing_tx.payment_use_case or "pay_at_cafe"),
                    "start_time_ist": _to_ist_iso(candidate["next_start_dt"]),
                    "end_time_ist": _to_ist_iso(candidate["next_end_dt"]),
                }), 200

        # Lock and decrement slot capacity atomically.
        slot_row = db.session.execute(
            text(
                f"""
                SELECT is_available, available_slot
                FROM {vendor_slot_table}
                WHERE vendor_id = :vendor_id AND date = :slot_date AND slot_id = :slot_id
                FOR UPDATE
                """
            ),
            {
                "vendor_id": int(vendor_id),
                "slot_date": candidate["next_slot_date"],
                "slot_id": int(candidate["next_slot_id"]),
            },
        ).mappings().first()

        if not slot_row:
            return jsonify({"success": False, "message": "Vendor slot row not found for next slot"}), 404
        if not bool(slot_row["is_available"]) or int(slot_row["available_slot"] or 0) <= 0:
            db.session.rollback()
            return jsonify({"success": False, "message": "Next slot became unavailable. Please refresh and retry."}), 409

        db.session.execute(
            text(
                f"""
                UPDATE {vendor_slot_table}
                SET available_slot = available_slot - 1,
                    is_available = CASE WHEN available_slot - 1 > 0 THEN TRUE ELSE FALSE END
                WHERE vendor_id = :vendor_id AND date = :slot_date AND slot_id = :slot_id
                """
            ),
            {
                "vendor_id": int(vendor_id),
                "slot_date": candidate["next_slot_date"],
                "slot_id": int(candidate["next_slot_id"]),
            },
        )

        primary_booking = Booking.query.filter_by(id=int(candidate["current_booking_id"])).first()
        if not primary_booking:
            db.session.rollback()
            return jsonify({"success": False, "message": "Current booking not found"}), 404

        resolved_user_id = int(user_id) if user_id is not None else int(candidate["user_id"])
        user = User.query.filter_by(id=resolved_user_id).first()
        username = user.name if user and user.name else "Guest"

        now_ist = _ist_now_naive()
        can_start_now = now_ist >= (candidate["next_start_dt"] - timedelta(seconds=15))
        should_start_now = bool(auto_start and can_start_now)

        continuation_details = {}
        if isinstance(primary_booking.squad_details, dict):
            continuation_details = dict(primary_booking.squad_details)
        continuation_details.update({
            "continuation_of_booking_id": int(primary_booking.id),
            "continuation_created_at": datetime.utcnow().isoformat(),
            "continuation_console_id": int(console_id),
            "continuation_source": "kiosk",
            "continuation_auto_started": bool(should_start_now),
        })

        new_booking = Booking(
            slot_id=int(candidate["next_slot_id"]),
            game_id=int(candidate["game_id"]),
            user_id=int(resolved_user_id),
            status="checked_in" if should_start_now else "confirmed",
            squad_details=continuation_details,
        )
        db.session.add(new_booking)
        db.session.flush()

        final_amount = round(float(candidate["price"]), 2)
        app_fee_amount = resolve_app_fee_amount(final_amount, body, source_channel="kiosk")
        gst = calculate_gst_breakdown(int(vendor_id), final_amount)
        tx_mode = str(body.get("paymentType") or body.get("modeOfPayment") or "cash").strip().lower() or "cash"

        transaction = Transaction(
            booking_id=int(new_booking.id),
            vendor_id=int(vendor_id),
            user_id=int(resolved_user_id),
            booked_date=candidate["next_slot_date"],
            booking_date=datetime.utcnow().date(),
            booking_time=datetime.utcnow().time(),
            user_name=username,
            amount=float(final_amount),
            original_amount=float(final_amount),
            discounted_amount=0.0,
            mode_of_payment=tx_mode if tx_mode not in {"pending", "unpaid", "due"} else "cash",
            payment_use_case="pay_at_cafe",
            booking_type="kiosk_extension",
            settlement_status="pending",
            source_channel="kiosk",
            initiated_by_staff_id=str(body.get("kioskId") or body.get("kiosk_id") or ""),
            initiated_by_staff_name="Kiosk",
            initiated_by_staff_role="kiosk",
            base_amount=float(final_amount),
            meals_amount=0.0,
            controller_amount=0.0,
            waive_off_amount=0.0,
            app_fee_amount=float(app_fee_amount or 0.0),
            taxable_amount=gst["taxable_amount"],
            gst_rate=gst["gst_rate"],
            cgst_amount=gst["cgst_amount"],
            sgst_amount=gst["sgst_amount"],
            igst_amount=gst["igst_amount"],
            total_with_tax=gst["total_with_tax"],
            reference_id=f"kiosk-extension:{primary_booking.id}",
        )
        db.session.add(transaction)

        dashboard_status = "current" if should_start_now else "upcoming"
        db.session.execute(
            text(
                f"""
                INSERT INTO {booking_table}
                    (username, user_id, start_time, end_time, date, book_id, game_id, game_name, console_id, book_status)
                VALUES
                    (:username, :user_id, :start_time, :end_time, :booked_date, :book_id, :game_id, :game_name, :console_id, :book_status)
                """
            ),
            {
                "book_id": int(new_booking.id),
                "game_id": int(candidate["game_id"]),
                "booked_date": candidate["next_slot_date"],
                "start_time": candidate["next_start_dt"].time(),
                "end_time": candidate["next_end_dt"].time(),
                "book_status": dashboard_status,
                "console_id": int(console_id) if should_start_now else None,
                "username": username,
                "user_id": int(resolved_user_id),
                "game_name": candidate["available_game_name"],
            },
        )

        if should_start_now:
            db.session.execute(
                text(
                    f"""
                    UPDATE {booking_table}
                    SET book_status = 'past'
                    WHERE book_id = :book_id AND book_status = 'current'
                    """
                ),
                {"book_id": int(primary_booking.id)},
            )
            db.session.execute(
                text(
                    f"""
                    UPDATE {console_table}
                    SET is_available = FALSE
                    WHERE console_id = :console_id AND game_id = :game_id
                    """
                ),
                {"console_id": int(console_id), "game_id": int(candidate["game_id"])},
            )

        db.session.commit()

        socketio = current_app.extensions.get("socketio")
        room = f"vendor_{int(vendor_id)}"
        event_payload = build_booking_event_payload(
            vendor_id=int(vendor_id),
            booking_id=int(new_booking.id),
            slot_id=int(candidate["next_slot_id"]),
            user_id=int(resolved_user_id),
            username=username,
            game_id=int(candidate["game_id"]),
            game_name=candidate["available_game_name"],
            date_value=candidate["next_slot_date"].isoformat(),
            slot_price=float(final_amount),
            start_time=candidate["next_start_dt"].time(),
            end_time=candidate["next_end_dt"].time(),
            console_id=int(console_id) if should_start_now else None,
            status="checked_in" if should_start_now else "confirmed",
            booking_status=dashboard_status,
            squad_details=continuation_details,
        )
        emit_booking_event(socketio, event="booking", data=event_payload, vendor_id=int(vendor_id))
        try:
            socketio.emit("booking_admin", sanitize_realtime_payload(event_payload), to="dashboard_admin")
        except Exception:
            pass

        if should_start_now and socketio:
            current_slot_payload = {
                "vendorId": int(vendor_id),
                "vendor_id": int(vendor_id),
                "slotId": int(candidate["next_slot_id"]),
                "slot_id": int(candidate["next_slot_id"]),
                "bookId": int(new_booking.id),
                "bookingId": int(new_booking.id),
                "book_id": int(new_booking.id),
                "booking_id": int(new_booking.id),
                "startTime": candidate["next_start_dt"].strftime("%I:%M %p"),
                "endTime": candidate["next_end_dt"].strftime("%I:%M %p"),
                "start_time": candidate["next_start_dt"].isoformat(),
                "end_time": candidate["next_end_dt"].isoformat(),
                "status": "Booked",
                "consoleId": int(console_id),
                "console_id": int(console_id),
                "consoleNumber": str(console_id),
                "userId": int(resolved_user_id),
                "user_id": int(resolved_user_id),
                "username": username,
                "game_id": int(candidate["game_id"]),
                "date": candidate["next_slot_date"].isoformat(),
                "slot_price": float(final_amount),
                "single_slot_price": float(final_amount),
            }
            socketio.emit("current_slot", current_slot_payload, room=room)

        if socketio:
            remaining_row = db.session.execute(
                text(
                    f"""
                    SELECT COUNT(*) AS remaining
                    FROM {console_table}
                    WHERE game_id = :game_id AND is_available = TRUE
                    """
                ),
                {"game_id": int(candidate["game_id"])},
            ).fetchone()
            remaining = int(remaining_row.remaining) if remaining_row and remaining_row.remaining is not None else 0
            socketio.emit("console_availability", {
                "vendorId": int(vendor_id),
                "game_id": int(candidate["game_id"]),
                "console_id": int(console_id),
                "is_available": False,
                "remaining_available_for_game": remaining,
            }, room=room)
            socketio.emit("kiosk_session_extended", {
                "vendor_id": int(vendor_id),
                "console_id": int(console_id),
                "previous_booking_id": int(primary_booking.id),
                "booking_id": int(new_booking.id),
                "slot_id": int(candidate["next_slot_id"]),
                "book_status": dashboard_status,
                "settlement_status": "pending",
                "amount_due": float(final_amount),
                "start_time_ist": _to_ist_iso(candidate["next_start_dt"]),
                "end_time_ist": _to_ist_iso(candidate["next_end_dt"]),
                "auto_started": bool(should_start_now),
            }, room=room)

        return jsonify({
            "success": True,
            "message": "Continuation slot booked successfully",
            "booking_id": int(new_booking.id),
            "previous_booking_id": int(primary_booking.id),
            "slot_id": int(candidate["next_slot_id"]),
            "book_status": dashboard_status,
            "auto_started": bool(should_start_now),
            "settlement_status": "pending",
            "amount_due": float(final_amount),
            "payment_use_case": "pay_at_cafe",
            "start_time_ist": _to_ist_iso(candidate["next_start_dt"]),
            "end_time_ist": _to_ist_iso(candidate["next_end_dt"]),
        }), 201

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("kiosk_book_next_slot error")
        return jsonify({"success": False, "message": "Server error", "error": str(e)}), 500


def _booking_record_filters(day, starts):
    filters = []
    date_from = request.args.get('date_from')
    date_to = request.args.get('date_to')
    lower = _coerce_date_value(date_from) if date_from else None
    upper = _coerce_date_value(date_to) if date_to else None
    if (date_from and not lower) or (date_to and not upper) or (lower and upper and lower > upper):
        raise ValueError('Invalid date range')
    if lower:
        filters.append(day >= lower)
    if upper:
        filters.append(day <= upper)

    time_from = request.args.get('time_from')
    time_to = request.args.get('time_to')
    start = datetime.strptime(time_from, '%H:%M').time() if time_from else None
    end = datetime.strptime(time_to, '%H:%M').time() if time_to else None
    if start and end and start > end:
        filters.append(or_(starts >= start, starts <= end))
    else:
        if start is not None:
            filters.append(starts >= start)
        if end is not None:
            filters.append(starts <= end)
    return filters


def _booking_records_page(vendor_id, page, page_size):
    from sqlalchemy import Integer, case, column, literal, null, select, table, union_all
    from sqlalchemy.dialects.postgresql import ARRAY, aggregate_order_by

    archive = table('desk_booking_archive', *(column(name) for name in (
        'vendor_id', 'source_key', 'played_on', 'started', 'ended', 'player', 'device', 'paid',
    )))
    slots = (select(Booking.id, Booking.access_code_id, Booking.user_id, Booking.game_id,
                    func.max(Transaction.booked_date).label('played_on'),
                    Slot.start_time.label('started'), Slot.end_time.label('ended'))
             .select_from(Booking)
             .join(Transaction, Transaction.booking_id == Booking.id)
             .join(Slot, Slot.id == Booking.slot_id)
             .where(Transaction.vendor_id == vendor_id)
             .group_by(Booking.id, Booking.access_code_id, Booking.user_id, Booking.game_id,
                       Slot.start_time, Slot.end_time).cte('record_slots'))

    # Access codes identify a checkout. A gap starts a separate session within it.
    partition = [slots.c.access_code_id, slots.c.user_id, slots.c.game_id, slots.c.played_on]
    order = [slots.c.started, slots.c.id]
    previous_end = func.lag(slots.c.ended).over(partition_by=partition, order_by=order)
    new_session = case((slots.c.access_code_id.is_not(None) & (previous_end == slots.c.started), 0), else_=1)
    boundaries = select(slots, new_session.label('new_session')).cte('session_boundaries')
    numbered = select(boundaries, func.sum(boundaries.c.new_session).over(
        partition_by=[boundaries.c[col.key] for col in partition],
        order_by=[boundaries.c[col.key] for col in order], rows=(None, 0)
    ).label('session_number')).cte('numbered_slots')
    session_start = func.min(numbered.c.started)
    native = (select(literal(False).label('imported'), cast(func.min(numbered.c.id), String).label('record_key'),
                     numbered.c.played_on, session_start.label('started'),
                     func.array_agg(aggregate_order_by(numbered.c.id, numbered.c.started, numbered.c.id)).label('booking_ids'))
              .group_by(numbered.c.access_code_id, numbered.c.user_id, numbered.c.game_id,
                        numbered.c.played_on, numbered.c.session_number)
              .having(*_booking_record_filters(numbered.c.played_on, session_start)))
    imported = select(literal(True), archive.c.source_key, archive.c.played_on, archive.c.started,
                      cast(null(), ARRAY(Integer))).where(
        archive.c.vendor_id == vendor_id, *_booking_record_filters(archive.c.played_on, archive.c.started)
    )
    records = union_all(native, imported).subquery()
    total = db.session.execute(select(func.count()).select_from(records)).scalar_one()
    keys = db.session.execute(
        select(records.c.imported, records.c.record_key, records.c.booking_ids)
        .order_by(records.c.played_on.desc().nullslast(), records.c.started.desc().nullslast(),
                  records.c.imported, records.c.record_key.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ).all()
    archive_keys = [key for is_imported, key, _ in keys if is_imported]
    archive_records = {}
    if archive_keys:
        rows = db.session.execute(select(archive).where(
            archive.c.vendor_id == vendor_id, archive.c.source_key.in_(archive_keys)
        )).mappings()
        archive_records = {row['source_key']: {
            'booking_id': f"import:{row['source_key']}",
            'booking_fid': 'Excel import',
            'customer_name': row['player'],
            'device': row['device'],
            'booking_date': row['played_on'].isoformat(),
            'slot_start_time': row['started'].strftime('%I:%M %p'),
            'slot_end_time': row['ended'].strftime('%I:%M %p'),
            'status': 'completed',
            'amount_paid': float(row['paid']),
        } for row in rows}
    return keys, archive_records, total


@booking_blueprint.route('/vendor/<int:vendor_id>/booking-records', methods=['GET'])
@require_vendor_permission("booking.manage")
def get_booking_records(vendor_id):
    return get_slot_bookings(vendor_id, records_view=True)


@booking_blueprint.route('/vendor/<int:vendor_id>/slot-bookings', methods=['GET'])
def get_slot_bookings(vendor_id, records_view=False):
    """Read slot bookings or paginated vendor booking records."""
    try:
        booking_date = None
        filters = [Transaction.vendor_id == vendor_id]
        page, page_size = 1, 25
        try:
            if records_view:
                page = max(1, int(request.args.get('page', 1)))
                keys, archive_records, total = _booking_records_page(vendor_id, page, page_size)
            else:
                slot_ids_param = request.args.get('slot_ids')
                booking_date = _coerce_date_value(request.args.get('date'))
                if not slot_ids_param or not booking_date:
                    raise ValueError('Valid slot_ids and date are required')
                slot_ids = [int(sid.strip()) for sid in slot_ids_param.split(',')]
                filters.extend([Booking.slot_id.in_(slot_ids), Transaction.booked_date == booking_date,
                                Booking.status.in_(['confirmed', 'checked_in', 'completed', 'pending_verified', 'pending_acceptance'])])
        except (ValueError, TypeError):
            return jsonify({'success': False, 'message': 'Invalid booking filters. Check dates, times, and page.'}), 400

        query = (db.session.query(Booking)
                 .join(Transaction, Transaction.booking_id == Booking.id)
                 .join(Slot, Slot.id == Booking.slot_id)
                 .filter(*filters)
                 .options(joinedload(Booking.transaction), joinedload(Booking.slot),
                          joinedload(Booking.booking_extra_services).joinedload(BookingExtraService.extra_service_menu),
                          joinedload(Booking.squad_members))
                 .distinct())
        if records_view:
            query = query.filter(Booking.id.in_([bid for imported, _, ids in keys if not imported for bid in ids]))
        else:
            query = query.order_by(Booking.id.desc())
        bookings_query = query.all()

        current_app.logger.info(f"Found {len(bookings_query)} bookings")
        
        # Players and their contact details in two queries, however many bookings there are.
        user_ids = {booking.user_id for booking in bookings_query if booking.user_id}
        users = {user.id: user for user in User.query.filter(User.id.in_(user_ids))}
        contacts = _user_contacts(list(users))

        # Format response
        bookings_data = []
        for booking in bookings_query:
            user = users.get(booking.user_id)
            contact_info = contacts.get(booking.user_id) if user else None
            
            # Get meal selections
            meals = []
            for extra_service in booking.booking_extra_services:
                if extra_service.extra_service_menu:
                    meals.append({
                        'name': extra_service.extra_service_menu.name,
                        'quantity': extra_service.quantity,
                        'price': float(extra_service.unit_price),
                        'total': float(extra_service.total_price)
                    })
            
            # Format meal selection display
            meal_text = "No meal selected"
            if meals:
                meal_text = ", ".join([f"{m['quantity']}x {m['name']}" for m in meals])

            squad_details = booking.squad_details if isinstance(booking.squad_details, dict) else {}
            squad_member_rows = sorted(
                booking.squad_members or [],
                key=lambda m: int(getattr(m, "member_position", 9999) or 9999)
            )
            squad_members = [
                {
                    "id": int(member.id),
                    "member_user_id": int(member.member_user_id) if member.member_user_id else None,
                    "member_position": int(member.member_position),
                    "is_captain": bool(member.is_captain),
                    "name": member.name_snapshot,
                    "phone": member.phone_snapshot,
                }
                for member in squad_member_rows
            ]
            squad_player_count = int(
                squad_details.get("player_count")
                or squad_details.get("playerCount")
                or (len(squad_members) if squad_members else 1)
            )
            squad_enabled = bool(squad_details.get("enabled")) or squad_player_count > 1
            
            bookings_data.append({
                'booking_id': booking.id,
                'booking_fid': f"#BK-{booking.id}",
                'user_id': booking.user_id,
                'customer_name': user.name if user else "Unknown",
                'customer_email': contact_info.email if contact_info else "N/A",
                'customer_phone': contact_info.phone if contact_info else "N/A",
                'status': booking.status,
                'meal_selection': meal_text,
                'meals': meals,
                'slot_id': booking.slot_id,
                'booking_mode': booking.booking_mode,
                'created_at': booking.created_at.isoformat() if booking.created_at else None,
                'amount_paid': float(booking.transaction.amount) if booking.transaction else 0,
                'booking_date': booking.transaction.booked_date.isoformat() if booking.transaction and booking.transaction.booked_date else (booking_date.isoformat() if booking_date else None),
                'slot_start_time': booking.slot.start_time.strftime('%I:%M %p') if booking.slot and booking.slot.start_time else None,
                'slot_end_time': booking.slot.end_time.strftime('%I:%M %p') if booking.slot and booking.slot.end_time else None,
                'squad_enabled': squad_enabled,
                'squad_player_count': max(1, squad_player_count),
                'squad_members': squad_members,
                'squad_details': squad_details,
            })
        
        if records_view:
            native_records = {row['booking_id']: row for row in bookings_data}
            bookings_data = []
            for imported, key, ids in keys:
                if imported:
                    if key in archive_records:
                        bookings_data.append(archive_records[key])
                    continue
                session = [native_records[bid] for bid in ids if bid in native_records]
                if not session:
                    continue
                record = dict(session[0])
                record['slot_end_time'] = session[-1]['slot_end_time']
                record['amount_paid'] = round(sum(row['amount_paid'] for row in session), 2)
                statuses = {row['status'] for row in session}
                if len(statuses) > 1:
                    record['status'] = 'checked_in' if 'checked_in' in statuses else 'mixed'
                meals = [meal for row in session for meal in row['meals']]
                record['meals'] = meals
                if meals:
                    record['meal_selection'] = ", ".join(f"{meal['quantity']}x {meal['name']}" for meal in meals)
                bookings_data.append(record)

        return jsonify({
            'success': True,
            'bookings': bookings_data,
            'count': len(bookings_data),
            'total': total if records_view else len(bookings_data),
            'page': page,
            'page_size': page_size
        }), 200
        
    except Exception as e:
        current_app.logger.exception(f"Error fetching slot bookings: {str(e)}")
        return jsonify({
            'success': False,
            'message': 'Failed to fetch bookings',
            'error': str(e)
        }), 500


@booking_blueprint.route('/vendor/<int:vendor_id>/tax-profile', methods=['GET', 'PUT'])
def vendor_tax_profile(vendor_id):
    try:
        profile = VendorTaxProfile.query.filter_by(vendor_id=vendor_id).first()

        if request.method == 'GET':
            if not profile:
                return jsonify({
                    "success": True,
                    "profile": {
                        "vendor_id": vendor_id,
                        "gst_registered": False,
                        "gst_enabled": False,
                        "gst_rate": 18.0,
                        "tax_inclusive": False,
                    }
                }), 200
            return jsonify({"success": True, "profile": profile.to_dict()}), 200

        body = request.get_json(silent=True) or {}
        if not profile:
            profile = VendorTaxProfile(vendor_id=vendor_id)
            db.session.add(profile)

        profile.gst_registered = bool(body.get("gst_registered", profile.gst_registered))
        profile.gstin = body.get("gstin", profile.gstin)
        profile.legal_name = body.get("legal_name", profile.legal_name)
        profile.state_code = body.get("state_code", profile.state_code)
        profile.place_of_supply_state_code = body.get("place_of_supply_state_code", profile.place_of_supply_state_code)
        profile.gst_enabled = bool(body.get("gst_enabled", profile.gst_enabled))
        profile.gst_rate = float(body.get("gst_rate", profile.gst_rate or 18.0))
        profile.tax_inclusive = bool(body.get("tax_inclusive", profile.tax_inclusive))

        db.session.commit()
        return jsonify({"success": True, "profile": profile.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Tax profile update failed: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


@booking_blueprint.route('/vendor/<int:vendor_id>/time-wallet/<int:user_id>', methods=['GET'])
def get_time_wallet(vendor_id, user_id):
    try:
        account = TimeWalletAccount.query.filter_by(vendor_id=vendor_id, user_id=user_id).first()
        if not account:
            return jsonify({
                "success": True,
                "wallet": {
                    "vendor_id": vendor_id,
                    "user_id": user_id,
                    "balance_minutes": 0,
                    "balance_amount": 0,
                },
                "ledger": []
            }), 200

        rows = TimeWalletLedger.query.filter_by(account_id=account.id).order_by(TimeWalletLedger.created_at.desc()).limit(100).all()
        return jsonify({
            "success": True,
            "wallet": {
                "vendor_id": vendor_id,
                "user_id": user_id,
                "balance_minutes": int(account.balance_minutes or 0),
                "balance_amount": float(account.balance_amount or 0),
                "expires_at": account.expires_at.isoformat() if account.expires_at else None
            },
            "ledger": [
                {
                    "id": r.id,
                    "entry_type": r.entry_type,
                    "minutes": r.minutes,
                    "amount": float(r.amount or 0),
                    "description": r.description,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "booking_id": r.booking_id,
                    "transaction_id": r.transaction_id
                } for r in rows
            ]
        }), 200
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


NON_GAMING_BOOKING_TYPES = {"extra", "additional_meals", "extra_controller", "settlement_waive_off",
                            "early_release_credit", "early_release_refund", "meal_return"}
VOID_SETTLEMENTS = {"cancelled", "canceled", "refunded", "reversed", "rejected"}


def paid_gaming_amount(lines):
    """What a booking's gaming time actually cost the gamer, or None with no gaming line.

    lines: the booking's transactions as dicts. Only the slot lines count
    (not extra time, food, controllers or a bill-wide waiver), net of their
    food/controller share, so squad pricing, squad discount, rate card,
    staff waive-off, voucher and passes (Rs 0) are all already applied.
    """
    total, found = Decimal("0"), False
    for line in lines or []:
        kind = str(line.get("booking_type") or "").strip().lower()
        if kind in NON_GAMING_BOOKING_TYPES:
            continue
        if str(line.get("settlement_status") or "").strip().lower() in VOID_SETTLEMENTS:
            continue
        found = True
        amount = Decimal(str(line.get("amount") or 0))
        amount -= Decimal(str(line.get("meals_amount") or 0)) + Decimal(str(line.get("controller_amount") or 0))
        total += max(amount, Decimal("0"))
    return float(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if found else None


@booking_blueprint.route('/vendor/<int:vendor_id>/time-wallet/credit-unused', methods=['POST'])
def credit_unused_slots_to_wallet(vendor_id):
    """
    Credit unused booked slots to user's time wallet.
    Body: { "user_id": 1, "booking_ids": [11,12], "description": "Early checkout" }
    """
    try:
        body = request.get_json(silent=True) or {}
        user_id = int(body.get("user_id"))
        booking_ids = body.get("booking_ids") or []
        description = body.get("description", "Unused slot carry-forward")

        if not booking_ids:
            return jsonify({"success": False, "message": "booking_ids required"}), 400

        account = TimeWalletAccount.query.filter_by(vendor_id=vendor_id, user_id=user_id).first()
        if not account:
            account = TimeWalletAccount(vendor_id=vendor_id, user_id=user_id, balance_minutes=0, balance_amount=0.0)
            db.session.add(account)
            db.session.flush()

        actor = resolve_transaction_actor(request)
        credited_minutes = 0
        credited_amount = 0.0

        for booking_id in booking_ids:
            booking = Booking.query.filter_by(id=booking_id, user_id=user_id).first()
            if not booking or not booking.slot_id:
                continue

            game = AvailableGame.query.filter_by(id=booking.game_id, vendor_id=vendor_id).first()
            if not game:
                continue

            slot = Slot.query.filter_by(id=booking.slot_id).first()
            slot_minutes = calculate_slot_minutes(slot)
            if slot_minutes <= 0:
                continue

            booked_date = resolve_booking_booked_date(booking)
            paid_lines = (
                Transaction.query
                .filter(Transaction.booking_id == booking.id, Transaction.vendor_id == vendor_id)
                .all()
            )
            slot_amount = paid_gaming_amount([{
                "booking_type": tx.booking_type,
                "settlement_status": tx.settlement_status,
                "amount": tx.amount,
                "meals_amount": tx.meals_amount,
                "controller_amount": tx.controller_amount,
            } for tx in paid_lines])
            if slot_amount is None:
                # No booking transaction to read (legacy rows): the scheduled price.
                slot_amount = float(get_effective_price_for_schedule(vendor_id, game, booked_date, slot))
            account.balance_minutes = int(account.balance_minutes or 0) + slot_minutes
            account.balance_amount = float(account.balance_amount or 0) + slot_amount
            credited_minutes += slot_minutes
            credited_amount += slot_amount

            booking.status = "wallet_credited"

            db.session.add(
                TimeWalletLedger(
                    account_id=account.id,
                    booking_id=booking.id,
                    entry_type="credit",
                    minutes=slot_minutes,
                    amount=slot_amount,
                    description=description,
                    source_channel=actor["source_channel"],
                    staff_id=actor["staff_id"],
                    staff_name=actor["staff_name"],
                )
            )

        db.session.commit()
        return jsonify({
            "success": True,
            "credited_minutes": credited_minutes,
            "credited_amount": round(credited_amount, 2),
            "wallet_balance_minutes": int(account.balance_minutes or 0),
            "wallet_balance_amount": float(account.balance_amount or 0),
        }), 200
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Failed to credit time wallet: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


@booking_blueprint.route('/vendor/<int:vendor_id>/monthly-credit/eligibility/<int:user_id>', methods=['GET'])
@require_vendor_permission("booking.manage", "credit.manage")
def monthly_credit_eligibility(vendor_id, user_id):
    account = MonthlyCreditAccount.query.filter_by(vendor_id=vendor_id, user_id=user_id).first()
    rows = [] if account is None else [{
        "user_id": account.user_id,
        "is_active": account.is_active,
        "credit_limit": float(account.credit_limit or 0),
        "outstanding_amount": float(account.outstanding_amount or 0),
    }]
    return jsonify(success=True, accounts=rows)


def _emit_gamers_credit_updated(vendor_id, user_id=None):
    """Tell open dashboards (via the dashboard-service bridge) that credit changed."""
    from utils.realtime import emit_vendor_event
    emit_vendor_event(current_app.extensions.get('socketio'), 'gamers_credit_updated',
                      {'user_id': int(user_id) if user_id else None}, vendor_id)


def _emit_vendor_transaction_update(vendor_id, transaction_id):
    """A credit settlement is money in: refresh live Transactions."""
    from utils.realtime import emit_vendor_event
    emit_vendor_event(current_app.extensions.get('socketio'), 'booking_payment_update',
                      {'transaction_id': int(transaction_id) if transaction_id else None,
                       'payment_use_case': 'monthly_credit_settlement', 'status': 'paid'}, vendor_id)


@booking_blueprint.route('/vendor/<int:vendor_id>/monthly-credit/accounts', methods=['GET', 'PUT'])
@require_vendor_permission("credit.manage")
def monthly_credit_accounts(vendor_id):
    from zoneinfo import ZoneInfo
    from services.credit_workflow import validate_account, amount_due, SENSITIVE
    from services.vendor_access import permits
    from flask import g
    sensitive = permits(g.vendor_claims,vendor_id,("staff.manage",))
    try:
        if request.method == 'GET':
            from services.kid_session_credit import kid_due_by_user
            rows = MonthlyCreditAccount.query.filter_by(vendor_id=vendor_id).all()
            ledger = MonthlyCreditLedger.query.filter(MonthlyCreditLedger.account_id.in_([r.id for r in rows])).all() if rows else []
            kid_due = kid_due_by_user(vendor_id) if rows else {}
            return jsonify({
                "success": True,
                "accounts": [
                    {
                        "id": r.id,
                        "vendor_id": r.vendor_id,
                        "user_id": r.user_id,
                        "credit_limit": float(r.credit_limit or 0),
                        "outstanding_amount": float(r.outstanding_amount or 0),
                        "amount_due": amount_due([e for e in ledger if e.account_id==r.id],r.outstanding_amount,datetime.now(ZoneInfo("Asia/Kolkata")).date()),
                        # Part of the balance owed for kid PC sessions (collected per session).
                        "kid_session_due": kid_due.get(r.user_id, 0),
                        "over_limit": float(r.outstanding_amount or 0) > float(r.credit_limit or 0) + 0.004,
                        "billing_cycle_day": r.billing_cycle_day,
                        "grace_days": r.grace_days,
                        "is_active": r.is_active,
                        "notes": r.notes,
                        "customer_name": r.customer_name,
                        "whatsapp_number": r.whatsapp_number,
                        "phone_number": r.phone_number,
                        "email": r.email,
                        "address_line1": r.address_line1 if sensitive else None,
                        "address_line2": r.address_line2 if sensitive else None,
                        "city": r.city if sensitive else None,
                        "state": r.state if sensitive else None,
                        "pincode": r.pincode if sensitive else None,
                        "id_proof_type": r.id_proof_type if sensitive else None,
                        "id_proof_number": r.id_proof_number if sensitive else None,
                    } for r in rows
                ]
            }), 200

        body = request.get_json(silent=True) or {}
        user_id = int(body.get("user_id"))
        if not sensitive and any(key in body for key in SENSITIVE):
            return jsonify(success=False,message="Administrator permission is required to edit identity and address details."),403
        if body.get("confirmed") is not True:
            return jsonify(success=False,message="Review and confirm the credit account changes."),400
        if not User.query.filter_by(id=user_id).first():
            return jsonify(success=False,message="Gamer not found."),404
        account = MonthlyCreditAccount.query.filter_by(vendor_id=vendor_id, user_id=user_id).with_for_update().first()
        limit,day,grace = validate_account(body,float(account.outstanding_amount or 0) if account else 0)
        old_limit = float(account.credit_limit or 0) if account else 0
        if not account:
            account = MonthlyCreditAccount(vendor_id=vendor_id, user_id=user_id)
            db.session.add(account)

        account.credit_limit = limit
        account.billing_cycle_day = day
        account.grace_days = grace
        account.is_active = bool(body.get("is_active", True))
        account.notes = body.get("notes", account.notes)
        account.customer_name = body.get("customer_name", account.customer_name)
        account.whatsapp_number = body.get("whatsapp_number", account.whatsapp_number)
        account.phone_number = body.get("phone_number", account.phone_number)
        account.email = body.get("email", account.email)
        account.address_line1 = body.get("address_line1", account.address_line1)
        account.address_line2 = body.get("address_line2", account.address_line2)
        account.city = body.get("city", account.city)
        account.state = body.get("state", account.state)
        account.pincode = body.get("pincode", account.pincode)
        account.id_proof_type = body.get("id_proof_type", account.id_proof_type)
        account.id_proof_number = body.get("id_proof_number", account.id_proof_number)

        db.session.flush()
        actor=resolve_transaction_actor(request)
        db.session.add(MonthlyCreditLedger(account_id=account.id,entry_type="limit_change",amount=0,
            description=f"Credit limit ₹{old_limit:.2f} → ₹{limit:.2f}; account {'active' if account.is_active else 'paused'}",
            booked_date=datetime.utcnow().date(),source_channel=actor["source_channel"],staff_id=actor["staff_id"],staff_name=actor["staff_name"]))
        db.session.commit()
        _emit_gamers_credit_updated(vendor_id, account.user_id)
        return jsonify({"success": True, "account_id": account.id}), 200
    except (ValueError,TypeError,KeyError) as e:
        db.session.rollback()
        return jsonify(success=False,message=str(e)),400
    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)}), 500


@booking_blueprint.route('/vendor/<int:vendor_id>/monthly-credit/statement/<int:user_id>', methods=['GET'])
@require_vendor_permission("credit.manage")
def monthly_credit_statement(vendor_id, user_id):
    try:
        account = MonthlyCreditAccount.query.filter_by(vendor_id=vendor_id, user_id=user_id).first()
        if not account:
            return jsonify({"success": False, "message": "No monthly credit account"}), 404

        rows = MonthlyCreditLedger.query.filter_by(account_id=account.id).order_by(MonthlyCreditLedger.created_at.desc()).limit(500).all()
        transaction_ids = [r.transaction_id for r in rows if r.transaction_id]
        tx_map = {}
        if transaction_ids:
            tx_rows = (
                Transaction.query
                .filter(Transaction.id.in_(transaction_ids))
                .all()
            )
            tx_map = {t.id: t for t in tx_rows}

        from services.kid_session_credit import open_kid_sessions
        return jsonify({
            "success": True,
            # Open kid PC-session dues: collect each through its session so the floor clears too.
            "kid_sessions": open_kid_sessions(vendor_id, user_id),
            "account": {
                "credit_limit": float(account.credit_limit or 0),
                "outstanding_amount": float(account.outstanding_amount or 0),
                "billing_cycle_day": account.billing_cycle_day,
                "grace_days": account.grace_days,
                "customer_name": account.customer_name,
                "whatsapp_number": account.whatsapp_number,
                "phone_number": account.phone_number,
                "email": account.email,
            },
            "entries": [
                {
                    "id": r.id,
                    "entry_type": r.entry_type,
                    "amount": float(r.amount or 0),
                    "description": r.description,
                    "booked_date": r.booked_date.isoformat() if r.booked_date else None,
                    "due_date": r.due_date.isoformat() if r.due_date else None,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "transaction_id": r.transaction_id,
                    "source_channel": r.source_channel,
                    "staff_id": r.staff_id,
                    "staff_name": r.staff_name,
                    "mode_of_payment": tx_map.get(r.transaction_id).mode_of_payment if r.transaction_id in tx_map else None,
                    "payment_use_case": tx_map.get(r.transaction_id).payment_use_case if r.transaction_id in tx_map else None,
                    "booking_type": tx_map.get(r.transaction_id).booking_type if r.transaction_id in tx_map else None,
                } for r in rows
            ]
        }), 200
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@booking_blueprint.route('/vendor/<int:vendor_id>/monthly-credit/settle', methods=['POST'])
@require_vendor_permission("credit.manage")
def settle_monthly_credit(vendor_id):
    """
    Settle monthly credit outstanding at month-end.
    Body: { "user_id": 1, "amount": 5000, "mode_of_payment": "UPI" }
    """
    try:
        body = request.get_json(silent=True) or {}
        user_id = int(body.get("user_id"))
        from services.credit_workflow import amount as validate_amount
        amount = validate_amount(body.get("amount",0),positive=True)
        if body.get("confirmed") is not True:
            return jsonify(success=False,message="Confirm the payment amount before saving."),400
        mode = str(body.get("mode_of_payment", "UPI"))
        if mode not in ("UPI","Cash","Bank Transfer"):
            return jsonify(success=False,message="Choose a valid payment method."),400
        from services.cash_shift_guard import cash_shift_block
        blocked = cash_shift_block(vendor_id, mode)
        if blocked:
            return blocked
        if amount <= 0:
            return jsonify({"success": False, "message": "amount must be > 0"}), 400

        account = MonthlyCreditAccount.query.filter_by(vendor_id=vendor_id, user_id=user_id).with_for_update().first()
        if not account:
            return jsonify({"success": False, "message": "Monthly credit account not found"}), 404

        if amount > float(account.outstanding_amount or 0):
            return jsonify(success=False,message="Payment exceeds the current outstanding balance. Refresh the account."),400
        from services.kid_session_credit import kid_due_by_user, settlement_cap
        kid_due = kid_due_by_user(vendor_id).get(user_id, 0)
        if kid_due and amount > settlement_cap(account.outstanding_amount, kid_due):
            return jsonify(success=False,code="kid_session_due",kid_session_due=kid_due,
                           message=f"₹{kid_due:.2f} of this balance is for kid PC sessions. Collect those from the session lines below so the PC tab clears too."),400
        user = User.query.filter_by(id=user_id).first()
        actor = resolve_transaction_actor(request)

        transaction = Transaction(
            booking_id=None,
            vendor_id=vendor_id,
            user_id=user_id,
            booked_date=datetime.utcnow().date(),
            booking_date=datetime.utcnow().date(),
            booking_time=datetime.utcnow().time(),
            user_name=user.name if user else "Unknown",
            original_amount=amount,
            discounted_amount=0.0,
            amount=amount,
            mode_of_payment=mode,
            payment_use_case=normalize_payment_use_case(mode, actor["source_channel"]),
            booking_type="monthly_credit_settlement",
            settlement_status="completed",
            source_channel=actor["source_channel"],
            initiated_by_staff_id=actor["staff_id"],
            initiated_by_staff_name=actor["staff_name"],
            initiated_by_staff_role=actor["staff_role"],
            base_amount=0.0,
            meals_amount=0.0,
            controller_amount=0.0,
            waive_off_amount=0.0,
            app_fee_amount=0.0,
            taxable_amount=0.0,
            gst_rate=0.0,
            cgst_amount=0.0,
            sgst_amount=0.0,
            igst_amount=0.0,
            total_with_tax=amount
        )
        db.session.add(transaction)
        db.session.flush()

        db.session.add(
            MonthlyCreditLedger(
                account_id=account.id,
                transaction_id=transaction.id,
                entry_type="payment",
                amount=amount,
                description="Month-end settlement",
                booked_date=datetime.utcnow().date(),
                due_date=None,
                source_channel=actor["source_channel"],
                staff_id=actor["staff_id"],
                staff_name=actor["staff_name"],
            )
        )

        account.outstanding_amount = max(0.0, float(account.outstanding_amount or 0) - amount)
        db.session.commit()
        _emit_gamers_credit_updated(vendor_id, account.user_id)
        _emit_vendor_transaction_update(vendor_id, transaction.id)

        return jsonify({
            "success": True,
            "transaction_id": transaction.id,
            "remaining_outstanding": float(account.outstanding_amount or 0),
        }), 200
    except (ValueError,TypeError) as e:
        db.session.rollback()
        return jsonify(success=False,message=str(e)),400
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Monthly settlement failed: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500

@booking_blueprint.route('/vendor/<int:vendor_id>/monthly-credit/adjust', methods=['POST'])
@require_vendor_permission('credit.manage')
def adjust_monthly_credit(vendor_id):
    from services.credit_workflow import amount
    try:
        body=request.get_json(silent=True) or {}
        change=amount(body.get('amount'),signed=True)
        reason=str(body.get('reason') or '').strip()
        if not change or not 5<=len(reason)<=200 or body.get('confirmed') is not True:
            raise ValueError('Enter an adjustment, a reason (5–200 characters), and confirm the change.')
        account=MonthlyCreditAccount.query.filter_by(vendor_id=vendor_id,user_id=int(body['user_id'])).with_for_update().first()
        if not account:return jsonify(success=False,message='Credit account not found.'),404
        balance=round(float(account.outstanding_amount or 0)+change,2)
        if balance<0 or balance>float(account.credit_limit or 0):raise ValueError('Adjustment must keep the balance between zero and the credit limit.')
        actor=resolve_transaction_actor(request)
        account.outstanding_amount=balance
        db.session.add(MonthlyCreditLedger(account_id=account.id,entry_type='adjustment',amount=change,
            description=reason,booked_date=datetime.utcnow().date(),due_date=datetime.utcnow().date(),
            source_channel=actor['source_channel'],staff_id=actor['staff_id'],staff_name=actor['staff_name']))
        db.session.commit()
        _emit_gamers_credit_updated(vendor_id, account.user_id)
        return jsonify(success=True,outstanding_amount=balance)
    except (ValueError,TypeError,KeyError) as e:
        db.session.rollback();return jsonify(success=False,message=str(e)),400
    except Exception:
        db.session.rollback();current_app.logger.exception('Credit adjustment failed')
        return jsonify(success=False,message='Unable to record adjustment.'),500
