"""GET /api/bookings/rate-quote: exact session total from the desk's standard rate card.

Read only and not used by any existing flow yet (create_order, slot listings
and pricing-estimate are unchanged). See services/desk_rate_quote.py for the rule.
"""
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import text

from db.extensions import db
from services.desk_rate_quote import order_slots, price_session, slot_dates, slots_from_start

desk_rate_quote = Blueprint("desk_rate_quote", __name__)


def _resolve_game(vendor_id, game_id, console_type):
    from controllers.booking_controller import _resolve_available_game_for_vendor
    return _resolve_available_game_for_vendor(vendor_id=vendor_id, console_type=console_type, game_id=game_id)


def _load_slots(game_id):
    from models.slot import Slot
    return Slot.query.filter_by(gaming_type_id=game_id).all()


def _load_cards(vendor_id, game_id):
    """Active rate cards of a device that uses rate-card pricing at the desk ([] otherwise)."""
    from services.desk_pricing import legacy_definition
    try:
        rows = db.session.execute(text("""SELECT c.profile,c.revision,c.rates,c.definition FROM desk_rate_cards c
            JOIN desk_pricing_settings s ON s.vendor_id=c.vendor_id AND s.game_id=c.game_id AND s.mode='variants'
            WHERE c.vendor_id=:v AND c.game_id=:g AND c.is_active=true AND c.archived=false
            ORDER BY c.profile"""), {"v": int(vendor_id), "g": int(game_id)}).mappings().all()
    except Exception:
        db.session.rollback()
        return []  # rate-card tables missing (older database): plain slot pricing
    cards = []
    for row in rows:
        try:
            definition = row["definition"] or legacy_definition(row["profile"], row["rates"] or [])
        except (ValueError, KeyError, TypeError, IndexError):
            continue
        cards.append(dict(profile=row["profile"], revision=row["revision"], definition=definition))
    return cards


def _slot_price(vendor_id, game, day, slot):
    from controllers.booking_controller import get_effective_price_for_schedule
    return get_effective_price_for_schedule(vendor_id, game, day, slot)


def _whole(raw, label, low, high):
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a whole number.")
    if not low <= value <= high:
        raise ValueError(f"{label} must be between {low} and {high}.")
    return value


def _money(value):
    return format(value, ".2f")


@desk_rate_quote.get("/bookings/rate-quote")
def rate_quote():
    args = request.args
    try:
        vendor_id = _whole(args.get("vendor_id"), "vendor_id", 1, 2147483647)
        game_id = _whole(args["game_id"], "game_id", 1, 2147483647) if args.get("game_id") else None
        console_type = args.get("console_type") or args.get("consoleType")
        try:
            book_date = datetime.strptime(str(args.get("book_date") or ""), "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("book_date is required as YYYY-MM-DD.")
        players = _whole(args.get("players", 1), "players", 1, 1000)
        raw_ids = args.get("slot_ids")
        start_raw = args.get("start_time")
        if not raw_ids and not start_raw:
            raise ValueError("Send slot_ids, or start_time with slots or minutes.")
        slot_ids = [_whole(part, "slot_ids", 1, 2147483647) for part in raw_ids.split(",") if part.strip()] if raw_ids else None
        if slot_ids is not None and not 1 <= len(slot_ids) <= 96:
            raise ValueError("Choose between 1 and 96 slots.")
        count = minutes = start_time = None
        if slot_ids is None:
            try:
                start_time = datetime.strptime(start_raw.strip(), "%H:%M").time()
            except ValueError:
                raise ValueError("start_time must be HH:MM.")
            if args.get("slots"):
                count = _whole(args["slots"], "slots", 1, 96)
            elif args.get("minutes"):
                minutes = _whole(args["minutes"], "minutes", 1, 1440)
            else:
                raise ValueError("Send slots or minutes with start_time.")
    except ValueError as error:
        return jsonify(success=False, message=str(error)), 400

    try:
        game = _resolve_game(vendor_id, game_id, console_type)
        if not game or (game_id and game.id != game_id):
            return jsonify(success=False, message="Game not found for this vendor"), 404
        slots = _load_slots(game.id)
        try:
            run = order_slots(slots, slot_ids) if slot_ids is not None else slots_from_start(slots, start_time, count, minutes)
        except ValueError as error:
            return jsonify(success=False, message=str(error)), 400
        dates = slot_dates(run, book_date)
        slot_prices = [_slot_price(vendor_id, game, day, slot) for day, slot in zip(dates, run)]
        result = price_session(_load_cards(vendor_id, game.id), run, slot_prices, players)
    except Exception:
        current_app.logger.exception("Failed to build desk rate quote")
        db.session.rollback()
        return jsonify(success=False, message="Could not work out the price. Please retry."), 500

    card = result["card"]
    response = jsonify(
        success=True,
        vendor_id=vendor_id,
        game_id=game.id,
        platform_name=getattr(game, "game_name", None),
        currency="INR",
        book_date=book_date.isoformat(),
        start_time=run[0].start_time.strftime("%H:%M"),
        end_time=run[-1].end_time.strftime("%H:%M"),
        minutes=result["minutes"],
        slot_count=len(run),
        players=players,
        pricing_source=result["source"],
        rate_card=None if card is None else dict(
            profile=card["profile"], revision=card["revision"],
            name=card["definition"].get("name"), screen_size_inches=card["definition"].get("screen_size_inches"),
        ),
        total=_money(result["total"]),
        amount_paise=int(result["total"] * 100),
        slot_price_total=_money(result["slot_price_total"]),
        slots=[dict(slot_id=slot.id, date=day.isoformat(), start_time=slot.start_time.strftime("%H:%M"),
                    end_time=slot.end_time.strftime("%H:%M"), amount=_money(part))
               for slot, day, part in zip(run, dates, result["parts"])],
    )
    response.headers["Cache-Control"] = "no-store"
    return response
