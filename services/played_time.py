"""Bill a pay-later booking for the time actually played.

A gamer who books 13:00-15:00, chooses to pay later and leaves at 13:45 pays
for 45 minutes, not two hours. Each slot booking is charged for the part of
its own slot that fell before play ended: a slot that was fully played costs
its price, a slot that had not started costs nothing, and a slot cut short
costs its price for the minutes played, in whole rupees.

Only unpaid desk "pay later" rows are repriced. Anything already paid, and
meals or extra time, stay as they are.
"""
import math
from datetime import datetime, timedelta

from sqlalchemy.sql import text

from services.overtime_quote import IST, OvertimeError, ist_now

# Unpaid desk bookings whose time is collected when play ends.
PAY_LATER_TYPES = {"pay_at_cafe", "direct"}
PENDING_STATUSES = {"", "pending", "unpaid", "due"}


def slot_span(day, start, end):
    begin = datetime.combine(day, start)
    finish = datetime.combine(day, end)
    if finish <= begin:
        finish += timedelta(days=1)
    return begin, finish


def played_fraction(begin, finish, played_until):
    """Share of the slot [begin, finish) that was played by played_until."""
    length = (finish - begin).total_seconds()
    if length <= 0:
        return 1.0
    played = (min(played_until, finish) - begin).total_seconds()
    return min(max(played / length, 0.0), 1.0)


def _line_total(tx):
    twt = float(tx.total_with_tax or 0)
    return twt if twt > 0 else float(tx.amount or 0)


def price_line(tx, fraction):
    """Whole-rupee charge for one pending row when only `fraction` was played.

    Meals sold with the slot are kept in full; only the time is prorated.
    """
    line = _line_total(tx)
    if fraction >= 1.0 or line <= 0:
        return line
    amount = float(tx.amount or 0)
    meals = float(tx.meals_amount or 0)
    meals_line = min(line, meals * (line / amount)) if amount > 0 and meals > 0 else 0.0
    time_line = max(line - meals_line, 0.0)
    charged = math.ceil(round(time_line * fraction + meals_line, 6))
    return float(min(charged, math.ceil(round(line, 6))))


def _is_pay_later(tx):
    return (str(tx.booking_type or "").lower() in PAY_LATER_TYPES
            and str(tx.settlement_status or "").lower() in PENDING_STATUSES)


def resolve_played_until(booking, played_until=None, now=None):
    """Explicit end of play, else when the console was released, else now."""
    now = now or ist_now()
    if played_until is None:
        details = booking.squad_details if isinstance(booking.squad_details, dict) else {}
        released = details.get("released_at")
        if released:
            try:
                moment = datetime.fromisoformat(str(released).replace("Z", "+00:00"))
                if moment.tzinfo is not None:
                    moment = moment.astimezone(IST).replace(tzinfo=None)
                played_until = moment
            except ValueError:
                played_until = None
    if played_until is None:
        return now
    if played_until > now + timedelta(minutes=1):
        raise OvertimeError("Play cannot end in the future")
    return min(played_until, now)


def booking_span(session, vendor_id, booking_id):
    row = session.execute(text(f"""SELECT date,start_time,end_time FROM VENDOR_{int(vendor_id)}_DASHBOARD
        WHERE book_id=:bid ORDER BY date,start_time LIMIT 1"""), {"bid": int(booking_id)}).mappings().first()
    if not row or not row["date"] or not row["start_time"] or not row["end_time"]:
        return None
    return slot_span(row["date"], row["start_time"], row["end_time"])


def quote(session, vendor_id, booking, transactions, played_until=None, now=None):
    """What the booking's pay-later rows cost for the time played. No writes."""
    until = resolve_played_until(booking, played_until, now)
    details = booking.squad_details if isinstance(booking.squad_details, dict) else {}
    rows = [tx for tx in transactions if _is_pay_later(tx)]
    span = booking_span(session, vendor_id, booking.id) if rows else None
    already = bool(details.get("played_time_billing"))
    fraction = 1.0 if (already or span is None) else played_fraction(span[0], span[1], until)
    # Friends who joined part-way pay for the time played of what they were charged for.
    from services.player_joins import join_windows
    windows = {} if already else join_windows(details)
    items = []
    for tx in rows:
        booked = round(_line_total(tx), 2)
        own = played_fraction(*windows[tx.id], until) if tx.id in windows else fraction
        charge = booked if own >= 1.0 else price_line(tx, own)
        items.append({"transaction_id": tx.id, "booked_amount": booked, "charge": round(charge, 2),
                      "unplayed_credit": round(max(booked - charge, 0.0), 2)})
    booked_seconds = int((span[1] - span[0]).total_seconds()) if span else 0
    return {
        "booking_id": booking.id,
        "played_until": until.isoformat(),
        "slot_start": span[0].isoformat() if span else None,
        "slot_end": span[1].isoformat() if span else None,
        "booked_seconds": booked_seconds,
        "played_seconds": int(round(booked_seconds * fraction)),
        "ended_early": fraction < 1.0 or any(i["unplayed_credit"] for i in items),
        "already_applied": already,
        "booked_amount": round(sum(i["booked_amount"] for i in items), 2),
        "charge": round(sum(i["charge"] for i in items), 2),
        "unplayed_credit": round(sum(i["unplayed_credit"] for i in items), 2),
        "items": items,
    }


def _scale(tx, new_line):
    old_line = _line_total(tx)
    if old_line <= 0 or new_line >= old_line:
        return
    ratio = new_line / old_line
    old_amount = float(tx.amount or 0)
    new_amount = round(old_amount * ratio, 2)
    meals = float(tx.meals_amount or 0)
    base = float(tx.base_amount or 0)
    time_ratio = 0.0
    if old_amount > meals:
        time_ratio = max(new_amount - meals, 0.0) / (old_amount - meals)
    tx.amount = new_amount
    tx.base_amount = round(base * time_ratio, 2)
    tx.discounted_amount = round(float(tx.discounted_amount or 0) + (old_amount - new_amount), 2)
    for field in ("taxable_amount", "cgst_amount", "sgst_amount", "igst_amount", "app_fee_amount"):
        value = getattr(tx, field, None)
        if value:
            setattr(tx, field, round(float(value) * ratio, 2))
    if float(tx.total_with_tax or 0) > 0:
        tx.total_with_tax = round(new_line, 2)


def apply(session, vendor_id, booking, transactions, played_until=None, now=None):
    """Reprice the booking's unpaid pay-later rows to the time played.

    Runs once per booking: the result is kept on the booking so a retried
    settlement does not shrink the bill twice.
    """
    result = quote(session, vendor_id, booking, transactions, played_until, now)
    if result["already_applied"] or not result["ended_early"] or not result["items"]:
        return result
    by_id = {tx.id: tx for tx in transactions}
    for item in result["items"]:
        tx = by_id.get(item["transaction_id"])
        if tx is not None:
            _scale(tx, item["charge"])
    details = dict(booking.squad_details) if isinstance(booking.squad_details, dict) else {}
    details["played_time_billing"] = {k: result[k] for k in (
        "played_until", "slot_start", "slot_end", "booked_seconds", "played_seconds",
        "booked_amount", "charge", "unplayed_credit")}
    booking.squad_details = details
    return result
