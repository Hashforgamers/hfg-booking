"""Rules of the mobile app's hold -> pay -> confirm checkout that outlive one request.

The app holds slots with POST /api/bookings, collects the money, then calls
/api/bookings/confirm. Replies get lost and UPI is slow, so the same call can
arrive twice and a payment can arrive after its hold ended.
"""
from datetime import date, datetime, timedelta

import pytz
from flask import current_app
from sqlalchemy import text

from db.extensions import db
from services.slot_capacity import booking_units, release_slot, reserve_slot

IST = pytz.timezone("Asia/Kolkata")
HOLD_SECONDS = 360           # how long an unpaid hold keeps its console
HOLD_GRACE_SECONDS = 240     # a release job may run late; until then the hold still counts
REPEAT_REQUEST_SECONDS = 120  # the same pay-at-cafe request again within this is a retry


def owned_pass(user_id, user_pass_id):
    from models.passModels import UserPass
    try:
        return UserPass.query.filter_by(id=int(user_pass_id), user_id=int(user_id)).first()
    except (TypeError, ValueError):
        return None


def lock_bookings(booking_ids):
    """Serialise confirms of the same bookings (and their release job)."""
    db.session.execute(text("SELECT id FROM bookings WHERE id = ANY(:ids) ORDER BY id FOR UPDATE"), {"ids": list(booking_ids)})


def finished_checkout(user_id, booking_ids, book_date, payment_mode, payment_id):
    """The answer of the confirm that already succeeded for these bookings, or None.

    A gateway confirm matches only with the payment that paid for them, so a
    second payment is never mistaken for a retry.
    """
    ids = sorted(set(booking_ids))
    rows = db.session.execute(text("""
        SELECT b.id, b.squad_details, t.amount, t.mode_of_payment, t.reference_id, t.booked_date,
               COALESCE(t.controller_amount, 0) AS controller_amount
        FROM bookings b JOIN transactions t ON t.booking_id = b.id
        WHERE b.id = ANY(:ids) AND b.user_id = :uid AND lower(b.status) IN ('confirmed', 'checked_in')
        ORDER BY b.id, t.id
    """), {"ids": ids, "uid": int(user_id)}).mappings().all()
    modes = {"voucher": {"free"}}.get(payment_mode, {payment_mode, "free"})
    paid = [r for r in rows if r["mode_of_payment"] in modes and r["booked_date"] == book_date
            and (r["mode_of_payment"] != "payment_gateway" or (payment_id and r["reference_id"] == str(payment_id)))]
    if {r["id"] for r in paid} != set(ids):
        return None
    squad = paid[0]["squad_details"] if isinstance(paid[0]["squad_details"], dict) else {}
    squad = squad if squad.get("enabled") else {}
    controller_fare = sum(float(r["controller_amount"]) for r in paid)
    return {
        "message": "Bookings confirmed successfully",
        "confirmed_ids": list(booking_ids),
        "already_confirmed": True,
        "amount_paid": round(sum(float(r["amount"] or 0) for r in paid), 2),
        "squad_enabled": bool(squad),
        "squad_details": squad,
        "extra_controller_qty": max(0, int(squad.get("player_count") or 1) - 1) if controller_fare else 0,
        "extra_controller_fare": round(controller_fare, 2),
    }


def reopen_expired_holds(user_id, bookings):
    """Take the consoles of paid-for expired holds back. False when one is gone.

    The caller owns the transaction and has locked the bookings.
    """
    now = datetime.now(IST).replace(tzinfo=None)
    for booking in bookings:
        if booking.status != "verification_failed":
            continue
        details = booking.squad_details if isinstance(booking.squad_details, dict) else {}
        try:
            day = date.fromisoformat(str(details.get("booked_date"))[:10])
        except ValueError:
            return False
        if not booking.slot or not booking.game:
            return False
        ends = datetime.combine(day, booking.slot.end_time)
        if booking.slot.end_time <= booking.slot.start_time:
            ends += timedelta(days=1)
        if ends <= now:
            return False
        rebooked = db.session.execute(text("""
            SELECT 1 FROM bookings WHERE user_id=:uid AND game_id=:gid AND slot_id=:sid AND id<>:bid
              AND lower(COALESCE(status, '')) IN ('pending_acceptance', 'confirmed', 'checked_in')
              AND (CAST(squad_details AS jsonb)->>'booked_date') = :day LIMIT 1
        """), {"uid": int(user_id), "gid": booking.game_id, "sid": booking.slot_id, "bid": booking.id,
               "day": day.isoformat()}).first()
        if rebooked:
            return False
        try:
            reserve_slot(db.session, booking.game.vendor_id, booking.slot_id, day, booking_units(details))
        except ValueError:
            return False
        booking.status = "pending_verified"
        current_app.logger.info("booking.expired_hold_reopened booking_id=%s", booking.id)
    return True


def release_replaced_holds(user_id, vendor_id, game_id, slot_ids, book_date):
    """Free this gamer's earlier unpaid holds of the same slots and day."""
    try:
        ids = [int(s) for s in (slot_ids if isinstance(slot_ids, list) else [slot_ids])]
        rows = db.session.execute(text("""
            SELECT id, slot_id, squad_details FROM bookings
            WHERE user_id=:uid AND game_id=:gid AND slot_id = ANY(:slots) AND status='pending_verified'
              AND (CAST(squad_details AS jsonb)->>'booked_date') = :day
              AND NOT EXISTS (SELECT 1 FROM transactions t WHERE t.booking_id = bookings.id)
            ORDER BY id FOR UPDATE
        """), {"uid": int(user_id), "gid": int(game_id), "slots": ids, "day": book_date.isoformat()}).mappings().all()
        for row in rows:
            release_slot(db.session, vendor_id, row["slot_id"], book_date, booking_units(row["squad_details"]))
            db.session.execute(text("UPDATE bookings SET status='verification_failed', updated_at=now() WHERE id=:id"), {"id": row["id"]})
        db.session.commit()
        if rows:
            current_app.logger.info("booking.holds_replaced booking_ids=%s", [r["id"] for r in rows])
    except Exception:
        # Only tidying up: the old hold still ends by itself.
        db.session.rollback()
        current_app.logger.exception("booking.replace_hold_failed user_id=%s", user_id)


def recent_cafe_request(user_id, game_id, slot_id, book_date, slot_units=1):
    """The pay-at-cafe request this one repeats, in the shape POST /bookings returns it."""
    row = db.session.execute(text("""
        SELECT id, squad_details FROM bookings
        WHERE user_id=:uid AND game_id=:gid AND slot_id=:sid
          AND (status='pending_acceptance'
               OR (status='confirmed' AND CAST(squad_details AS jsonb)->>'payment_use_case'='pay_at_cafe'))
          AND (CAST(squad_details AS jsonb)->>'booked_date') = :day
          AND created_at > now() - make_interval(secs => :secs)
        ORDER BY id DESC LIMIT 1
    """), {"uid": int(user_id), "gid": int(game_id), "sid": int(slot_id), "day": book_date.isoformat(),
           "secs": REPEAT_REQUEST_SECONDS}).mappings().first()
    if not row:
        return None
    details = row["squad_details"] or {}
    if booking_units(details) != slot_units:
        return None  # a different squad size is a new request
    return {"slot_id": slot_id, "booking_id": int(row["id"]), "slot_units": booking_units(details),
            "squad_details": details if details.get("enabled") else {}}


def held_slot_id(booking_id, slot_id):
    """The booking's own slot when the caller named another slot of the same console type.

    A squad is one booking per slot, but the app pairs its bookings with a list
    that repeats each slot per PC, so later bookings arrive with the wrong slot.
    """
    try:
        own = db.session.execute(text("""
            SELECT b.slot_id FROM bookings b JOIN slots mine ON mine.id=b.slot_id
            JOIN slots named ON named.id=:sid AND named.gaming_type_id=mine.gaming_type_id
            WHERE b.id=:bid
        """), {"sid": int(slot_id), "bid": int(booking_id)}).scalar()
    except (TypeError, ValueError):
        return slot_id
    return own or slot_id


def price_depends_on_slot(vendor_id, game_id):
    """True when two slots of this console type can cost different amounts."""
    from services.variant_pricing import load_variant_definitions
    offer = db.session.execute(text("""
        SELECT 1 FROM console_pricing_offers
        WHERE vendor_id=:v AND available_game_id=:g AND is_active=true AND end_date >= :today LIMIT 1
    """), {"v": int(vendor_id), "g": int(game_id), "today": datetime.now(IST).date()}).first()
    return bool(offer) or bool(load_variant_definitions(vendor_id, game_id))
