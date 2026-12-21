"""Cafe memberships and counter sales of memberships and passes.

Plans (Basic / Pro / Elite ...) are set up by the owner. Staff sell a plan or a
prepaid pass at the desk for cash, UPI or card: each sale is one ``transactions``
row with no booking (booking_type 'membership' or 'pass_purchase'), so it shows in
the transaction report and the day's takings. Bills are whole rupees.
"""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from db.extensions import db
from services.memberships import (MembershipError, active_membership, get_settings, member_discount,
                                  offpeak_minutes, plan_snapshot, public_plan, validate_plan, validate_settings)
from services.vendor_access import require_vendor_permission

memberships = Blueprint("memberships", __name__)

PAYMENT_MODES = {"cash": "cash", "upi": "upi", "card": "card"}
IST = timezone(timedelta(hours=5, minutes=30))
PLAN_COLUMNS = """id, name, price, duration_days, pc_discount_percent, console_discount_percent,
    food_discount_percent, free_offpeak_minutes, perks, is_featured, is_active, archived, sort_order, revision"""


@memberships.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@memberships.errorhandler(MembershipError)
def membership_error(error):
    db.session.rollback()
    return jsonify(success=False, error=str(error)), error.status


@memberships.errorhandler(SQLAlchemyError)
def database_error(error):
    db.session.rollback()
    current_app.logger.exception("Membership database request failed")
    if getattr(getattr(error, "orig", None), "pgcode", None) == "42P01":
        return jsonify(success=False, error="Memberships need the latest booking database migration (20261222_memberships.sql)."), 503
    return jsonify(success=False, error="Could not save. Nothing was charged. Please retry."), 503


def today_ist():
    return datetime.now(IST).date()


def _body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise MembershipError("A JSON object is required.")
    return data


def _plans(vendor_id, include_archived=True):
    rows = db.session.execute(text(f"""SELECT {PLAN_COLUMNS} FROM membership_plans WHERE vendor_id=:v
        {"" if include_archived else "AND archived=false"} ORDER BY archived, sort_order, price, id"""),
        {"v": vendor_id}).mappings().all()
    return [public_plan(row) for row in rows]


def _plan(vendor_id, plan_id, lock=False):
    row = db.session.execute(text(f"""SELECT {PLAN_COLUMNS} FROM membership_plans WHERE vendor_id=:v AND id=:id
        {"FOR UPDATE" if lock else ""}"""), {"v": vendor_id, "id": int(plan_id)}).mappings().first()
    if not row:
        raise MembershipError("Plan not found. Reload and try again.", 404)
    return public_plan(row)


# ---------- plans ----------

@memberships.get("/vendor/<int:vendor_id>/membership-plans")
@require_vendor_permission("passes.manage", "booking.manage")
def list_plans(vendor_id):
    return jsonify(success=True, plans=_plans(vendor_id), settings=get_settings(vendor_id))


@memberships.post("/vendor/<int:vendor_id>/membership-plans")
@require_vendor_permission("passes.manage")
def create_plan(vendor_id):
    plan = validate_plan(_body())
    count = db.session.execute(text("SELECT count(*) FROM membership_plans WHERE vendor_id=:v AND archived=false"),
                               {"v": vendor_id}).scalar()
    if count >= 20:
        raise MembershipError("A cafe can have up to 20 plans. Archive one first.")
    row = db.session.execute(text("""INSERT INTO membership_plans(vendor_id, name, price, duration_days,
        pc_discount_percent, console_discount_percent, food_discount_percent, free_offpeak_minutes, perks,
        is_featured, sort_order) VALUES (:v, :name, :price, :duration_days, :pc_discount_percent,
        :console_discount_percent, :food_discount_percent, :free_offpeak_minutes, CAST(:perks AS jsonb),
        :is_featured, :sort) RETURNING id"""), {**plan, "v": vendor_id, "perks": json.dumps(plan["perks"]),
                                                "sort": int(count)}).scalar()
    db.session.commit()
    return jsonify(success=True, plan=_plan(vendor_id, row)), 201


@memberships.put("/vendor/<int:vendor_id>/membership-plans/<int:plan_id>")
@require_vendor_permission("passes.manage")
def update_plan(vendor_id, plan_id):
    data = _body()
    plan = validate_plan(data)
    current = _plan(vendor_id, plan_id, lock=True)
    if data.get("revision") != current["revision"]:
        raise MembershipError("Someone else changed this plan. Reload it before saving.", 409)
    db.session.execute(text("""UPDATE membership_plans SET name=:name, price=:price, duration_days=:duration_days,
        pc_discount_percent=:pc_discount_percent, console_discount_percent=:console_discount_percent,
        food_discount_percent=:food_discount_percent, free_offpeak_minutes=:free_offpeak_minutes,
        perks=CAST(:perks AS jsonb), is_featured=:is_featured, revision=revision+1, updated_at=now()
        WHERE vendor_id=:v AND id=:id"""), {**plan, "v": vendor_id, "id": plan_id, "perks": json.dumps(plan["perks"])})
    db.session.commit()
    return jsonify(success=True, plan=_plan(vendor_id, plan_id))


@memberships.patch("/vendor/<int:vendor_id>/membership-plans/<int:plan_id>")
@require_vendor_permission("passes.manage")
def maintain_plan(vendor_id, plan_id):
    data = _body()
    changes = {key: data[key] for key in ("is_active", "archived") if key in data}
    if not changes or any(not isinstance(value, bool) for value in changes.values()):
        raise MembershipError("Choose enable, disable, archive or restore.")
    current = _plan(vendor_id, plan_id, lock=True)
    if data.get("revision") != current["revision"]:
        raise MembershipError("Someone else changed this plan. Reload it before saving.", 409)
    archived = changes.get("archived", current["archived"])
    active = False if archived else changes.get("is_active", current["is_active"] if "archived" not in changes else True)
    db.session.execute(text("""UPDATE membership_plans SET archived=:a, is_active=:act, revision=revision+1,
        updated_at=now() WHERE vendor_id=:v AND id=:id"""), {"a": archived, "act": active, "v": vendor_id, "id": plan_id})
    db.session.commit()
    return jsonify(success=True, plan=_plan(vendor_id, plan_id))


@memberships.put("/vendor/<int:vendor_id>/membership-settings")
@require_vendor_permission("passes.manage")
def save_settings(vendor_id):
    settings = validate_settings(_body())
    db.session.execute(text("""INSERT INTO membership_settings(vendor_id, offpeak_start, offpeak_end, offpeak_weekdays_only)
        VALUES (:v, :s, :e, :w) ON CONFLICT (vendor_id) DO UPDATE SET offpeak_start=excluded.offpeak_start,
        offpeak_end=excluded.offpeak_end, offpeak_weekdays_only=excluded.offpeak_weekdays_only, updated_at=now()"""),
        {"v": vendor_id, "s": settings["offpeak_start"], "e": settings["offpeak_end"], "w": settings["offpeak_weekdays_only"]})
    db.session.commit()
    return jsonify(success=True, settings=get_settings(vendor_id))


# ---------- members ----------

def _customer(user_id):
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        raise MembershipError("Choose a customer first.")
    row = db.session.execute(text("""SELECT u.id, u.name, u.dob,
        (SELECT phone FROM contact_info c WHERE c.parent_type='user' AND c.parent_id=u.id ORDER BY c.id LIMIT 1) AS phone
        FROM users u WHERE u.id=:u"""), {"u": user_id}).mappings().first()
    if not row:
        raise MembershipError("Customer not found. Search again.", 404)
    return row


def _user_by_phone(phone):
    import re
    digits = re.sub(r"\D", "", str(phone or ""))[-10:]
    if len(digits) != 10:
        return None
    return db.session.execute(text("""SELECT parent_id FROM contact_info
        WHERE parent_type='user' AND right(regexp_replace(COALESCE(phone,''), '\\D', '', 'g'), 10)=:d
        ORDER BY parent_id LIMIT 1"""), {"d": digits}).scalar()


def member_view(vendor_id, user_id, on_day=None):
    membership = active_membership(vendor_id, user_id, on_day or today_ist())
    if not membership:
        return None
    customer = _customer(user_id)
    dob = customer["dob"]
    membership["customer_name"] = customer["name"]
    membership["customer_phone"] = customer["phone"]
    membership["birthday_month"] = bool(dob and dob.month == (on_day or today_ist()).month)
    return membership


@memberships.get("/vendor/<int:vendor_id>/memberships/lookup")
@require_vendor_permission("booking.manage", "passes.manage")
def lookup(vendor_id):
    user_id = request.args.get("user_id", type=int) or _user_by_phone(request.args.get("phone"))
    on_day = request.args.get("date")
    try:
        on_day = datetime.strptime(on_day, "%Y-%m-%d").date() if on_day else today_ist()
    except ValueError:
        raise MembershipError("Date must be YYYY-MM-DD.")
    member = member_view(vendor_id, user_id, on_day) if user_id else None
    return jsonify(success=True, user_id=user_id, membership=member, settings=get_settings(vendor_id))


@memberships.get("/vendor/<int:vendor_id>/members")
@require_vendor_permission("passes.manage", "booking.manage")
def list_members(vendor_id):
    rows = db.session.execute(text("""SELECT m.id, m.user_id, m.plan, m.starts_on, m.ends_on, m.price, m.mode_of_payment,
        m.staff_name, m.created_at, u.name AS customer_name,
        (SELECT phone FROM contact_info c WHERE c.parent_type='user' AND c.parent_id=m.user_id ORDER BY c.id LIMIT 1) AS phone
        FROM gamer_memberships m LEFT JOIN users u ON u.id=m.user_id
        WHERE m.vendor_id=:v AND m.status='active' AND m.ends_on >= :d - 7
        ORDER BY m.ends_on DESC, m.id DESC LIMIT 300"""), {"v": vendor_id, "d": today_ist()}).mappings().all()
    today = today_ist()
    return jsonify(success=True, members=[{
        "id": int(r["id"]), "user_id": int(r["user_id"]), "customer_name": r["customer_name"], "phone": r["phone"],
        "plan_name": (r["plan"] or {}).get("name"), "starts_on": r["starts_on"].isoformat(), "ends_on": r["ends_on"].isoformat(),
        "price": int(r["price"]), "mode_of_payment": r["mode_of_payment"], "staff_name": r["staff_name"],
        "status": "upcoming" if r["starts_on"] > today else ("active" if r["ends_on"] >= today else "expired"),
    } for r in rows])


def _spans(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 48:
        raise MembershipError("Choose the session times.")
    spans = []
    for item in raw:
        try:
            start = datetime.fromisoformat(str(item["start"])).replace(tzinfo=None)
            end = datetime.fromisoformat(str(item["end"])).replace(tzinfo=None)
        except (KeyError, TypeError, ValueError):
            raise MembershipError("Session times must be ISO date-times.")
        if end <= start:
            end += timedelta(days=1)
        spans.append((start, end))
    return spans


def console_group(vendor_id, game_id):
    name = db.session.execute(text("SELECT game_name FROM available_games WHERE id=:g AND vendor_id=:v"),
                              {"g": int(game_id), "v": vendor_id}).scalar()
    if name is None:
        raise MembershipError("Choose a device at this cafe.")
    from controllers.booking_controller import _resolve_console_group
    return _resolve_console_group(name, vendor_id=vendor_id)


def quote_for(vendor_id, user_id, group, spans, gaming_net, meals_total, membership=None):
    on_day = min(start for start, _ in spans).date()
    membership = membership if membership is not None else active_membership(vendor_id, user_id, on_day)
    total_minutes = int(sum((end - start).total_seconds() for start, end in spans) // 60)
    offpeak = offpeak_minutes(spans, get_settings(vendor_id)) if membership else 0
    return membership, member_discount(membership, group, gaming_net, meals_total, total_minutes, offpeak)


def _money(value, label):
    try:
        amount = Decimal(str(value or 0))
    except InvalidOperation:
        raise MembershipError(f"{label} must be a number.")
    if not amount.is_finite() or amount < 0:
        raise MembershipError(f"{label} must be a number.")
    return amount


@memberships.post("/vendor/<int:vendor_id>/memberships/quote")
@require_vendor_permission("booking.manage")
def quote(vendor_id):
    """Preview of the member discount for a booking the desk is about to make."""
    data = _body()
    user_id = data.get("user_id")
    if not user_id:
        return jsonify(success=True, membership=None, discount=None)
    group = console_group(vendor_id, data.get("game_id"))
    membership, discount = quote_for(vendor_id, int(user_id), group, _spans(data.get("spans")),
                                     _money(data.get("gaming_net"), "Gaming amount"),
                                     _money(data.get("meals_total"), "Food amount"))
    return jsonify(success=True, console_group=group, membership=membership,
                   discount=discount if membership else None)


# ---------- counter sales ----------

def _sale_input(data):
    mode = PAYMENT_MODES.get(str(data.get("mode_of_payment") or "").strip().lower())
    if not mode:
        raise MembershipError("Choose cash, UPI or card.")
    key = str(data.get("idempotency_key") or "").strip()
    if not 8 <= len(key) <= 80:
        raise MembershipError("Missing request key. Reload the page and try again.")
    return mode, key


def _cash_block(vendor_id, mode):
    from services.cash_shift_guard import cash_shift_block
    return cash_shift_block(vendor_id, mode)


def _expected(data, total):
    expected = data.get("expected_total")
    if expected is None:
        return
    try:
        ok = int(Decimal(str(expected))) == total
    except (InvalidOperation, ValueError):
        raise MembershipError("Invalid bill total.")
    if not ok:
        raise MembershipError(f"The price changed. It is now ₹{total}. Check and confirm again.", 409)


def _sale_transaction(vendor_id, user, amount, mode, kind, reference):
    from controllers.desk_meal_sale import _actor, _gst
    actor = _actor()
    gst = _gst(vendor_id, amount)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return db.session.execute(text("""INSERT INTO transactions(booking_id, vendor_id, user_id, booked_date,
        booking_date, booking_time, user_name, amount, original_amount, discounted_amount, mode_of_payment,
        payment_use_case, booking_type, settlement_status, source_channel, initiated_by_staff_id,
        initiated_by_staff_name, initiated_by_staff_role, base_amount, meals_amount, controller_amount,
        waive_off_amount, app_fee_amount, taxable_amount, gst_rate, cgst_amount, sgst_amount, igst_amount,
        total_with_tax, reference_id, created_at, updated_at)
        VALUES (NULL, :v, :u, :day, :d, :t, :name, :amount, :amount, 0, :mode, :mode, :kind, 'completed',
        'dashboard', :sid, :sname, :srole, :amount, 0, 0, 0, 0, :taxable, :rate, :cgst, :sgst, :igst,
        :twt, :ref, :now, :now) RETURNING id"""), {
        "v": vendor_id, "u": int(user["id"]), "day": today_ist(), "d": now.date(), "t": now.time(),
        "name": user["name"] or "Gamer", "amount": float(amount), "mode": mode, "kind": kind,
        "sid": actor["staff_id"], "sname": actor["staff_name"], "srole": actor["staff_role"],
        "taxable": gst["taxable_amount"], "rate": gst["gst_rate"], "cgst": gst["cgst_amount"],
        "sgst": gst["sgst_amount"], "igst": gst["igst_amount"], "twt": gst["total_with_tax"],
        "ref": reference[:100], "now": now,
    }).scalar(), actor, gst


def _collect(amount, gst):
    return max(int(amount), int(Decimal(str(gst["total_with_tax"] or amount)).quantize(Decimal("1"))))


def _membership_sale(vendor_id, key):
    row = db.session.execute(text("""SELECT m.id, m.user_id, m.plan, m.starts_on, m.ends_on, m.price, m.transaction_id,
        m.mode_of_payment, t.total_with_tax FROM gamer_memberships m JOIN transactions t ON t.id=m.transaction_id
        WHERE m.vendor_id=:v AND m.idempotency_key=:k"""), {"v": vendor_id, "k": key}).mappings().first()
    if not row:
        return None
    return {"id": int(row["id"]), "user_id": int(row["user_id"]), "plan_name": row["plan"]["name"],
            "starts_on": row["starts_on"].isoformat(), "ends_on": row["ends_on"].isoformat(),
            "price": int(row["price"]), "transaction_id": int(row["transaction_id"]),
            "mode_of_payment": row["mode_of_payment"],
            "collect": max(int(row["price"]), int(round(float(row["total_with_tax"] or row["price"]))))}


@memberships.post("/vendor/<int:vendor_id>/memberships/sell")
@require_vendor_permission("booking.manage", "passes.manage")
def sell_membership(vendor_id):
    data = _body()
    mode, key = _sale_input(data)
    blocked = _cash_block(vendor_id, mode)
    if blocked:
        return blocked
    sale = _membership_sale(vendor_id, key)
    if sale:
        return jsonify(success=True, membership=sale, created=False)
    try:
        plan = _plan(vendor_id, data.get("plan_id"))
    except (TypeError, ValueError):
        raise MembershipError("Choose a plan.")
    if not plan["is_active"] or plan["archived"]:
        raise MembershipError("This plan is not on sale. Enable it first.", 409)
    _expected(data, plan["price"])
    user = _customer(data.get("user_id"))
    # Serialize sales for one member, so a renewal starts the day after the current plan ends.
    db.session.execute(text("SELECT pg_advisory_xact_lock(:k)"),
                       {"k": int(hashlib.sha256(f"membership:{vendor_id}:{user['id']}".encode()).hexdigest()[:15], 16)})
    today = today_ist()
    last = db.session.execute(text("""SELECT max(ends_on) FROM gamer_memberships WHERE vendor_id=:v AND user_id=:u
        AND status='active' AND ends_on >= :d"""), {"v": vendor_id, "u": int(user["id"]), "d": today}).scalar()
    starts = (last + timedelta(days=1)) if last else today
    ends = starts + timedelta(days=plan["duration_days"] - 1)
    tx_id, actor, gst = _sale_transaction(vendor_id, user, plan["price"], mode, "membership", f"membership:{key}")
    try:
        with db.session.begin_nested():
            db.session.execute(text("""INSERT INTO gamer_memberships(vendor_id, user_id, plan_id, plan, starts_on, ends_on,
                price, transaction_id, mode_of_payment, idempotency_key, staff_id, staff_name)
                VALUES (:v, :u, :p, CAST(:plan AS jsonb), :s, :e, :price, :tx, :mode, :key, :sid, :sname)"""), {
                "v": vendor_id, "u": int(user["id"]), "p": plan["id"], "plan": json.dumps(plan_snapshot(plan)),
                "s": starts, "e": ends, "price": plan["price"], "tx": tx_id, "mode": mode, "key": key,
                "sid": actor["staff_id"], "sname": actor["staff_name"]})
    except IntegrityError:
        db.session.rollback()
        sale = _membership_sale(vendor_id, key)
        if sale:
            return jsonify(success=True, membership=sale, created=False)
        raise
    db.session.commit()
    _emit(vendor_id, "membership_sold", tx_id, plan["price"])
    return jsonify(success=True, membership=_membership_sale(vendor_id, key), created=True), 201


@memberships.post("/vendor/<int:vendor_id>/passes/sell")
@require_vendor_permission("booking.manage", "passes.manage")
def sell_pass(vendor_id):
    """A cafe pass bought at the counter, paid in cash, UPI or card."""
    from models.passModels import CafePass, UserPass
    from models.passPurchase import PassPurchase
    from services.pass_service import PassService
    data = _body()
    mode, key = _sale_input(data)
    blocked = _cash_block(vendor_id, mode)
    if blocked:
        return blocked
    user = _customer(data.get("user_id"))
    scoped_key = f"desk:{vendor_id}:{key}"[:100]
    fingerprint = hashlib.sha256(json.dumps([data.get("cafe_pass_id"), mode, "desk"], sort_keys=True).encode()).hexdigest()
    previous = PassPurchase.query.filter_by(user_id=int(user["id"]), idempotency_key=scoped_key).first()
    if previous:
        if previous.fingerprint != fingerprint:
            raise MembershipError("This request was already used for another sale. Reload and try again.", 409)
        owned = db.session.get(UserPass, previous.user_pass_id)
        return jsonify(success=True, created=False, transaction_id=previous.transaction_id, user_pass=owned.to_dict())
    try:
        catalog = db.session.get(CafePass, int(data.get("cafe_pass_id")))
    except (TypeError, ValueError):
        catalog = None
    if not catalog or catalog.vendor_id != vendor_id or not catalog.is_active:
        raise MembershipError("This pass is not on sale at this cafe.", 404)
    price = Decimal(str(catalog.price))
    if not price.is_finite() or price <= 0 or price != price.to_integral_value():
        raise MembershipError("Set a whole-rupee price on this pass before selling it.")
    _expected(data, int(price))
    if catalog.pass_mode == "hour_based":
        owned = PassService.create_hour_based_pass(int(user["id"]), catalog.id)
    else:
        today = today_ist()
        owned = UserPass(user_id=int(user["id"]), cafe_pass_id=catalog.id, pass_mode="date_based",
                         valid_from=today, valid_to=today + timedelta(days=catalog.days_valid or 30), is_active=True,
                         purchased_at=datetime.utcnow())
        db.session.add(owned)
        db.session.flush()
    tx_id, _, gst = _sale_transaction(vendor_id, user, int(price), mode, "pass_purchase", f"pass:{owned.id}")
    db.session.add(PassPurchase(user_id=int(user["id"]), idempotency_key=scoped_key, fingerprint=fingerprint,
                                user_pass_id=owned.id, transaction_id=tx_id))
    db.session.commit()
    _emit(vendor_id, "pass_sold", tx_id, int(price))
    return jsonify(success=True, created=True, transaction_id=tx_id, collect=_collect(int(price), gst),
                   user_pass=owned.to_dict()), 201


def _emit(vendor_id, event, transaction_id, amount):
    socketio = current_app.extensions.get("socketio")
    if not socketio:
        return
    try:
        socketio.emit("desk_sale", {"vendorId": int(vendor_id), "event": event, "transaction_id": int(transaction_id),
                                    "amount": int(amount)}, to=f"vendor_{int(vendor_id)}")
    except Exception:
        current_app.logger.warning("memberships: socket emit failed for vendor %s", vendor_id)
