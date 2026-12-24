"""Food a gamer orders for their own booking, from the app or the website.

Pay later: it goes on the session bill, like food staff add.
Pay now: create_order opens a Razorpay order tied to the booking, then add-meals
collects it. The app sends no payment id with add-meals, so the order is written
down when it is opened and its payment is looked up at the gateway.
"""
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

import razorpay
from flask import current_app, g
from sqlalchemy import text

from db.extensions import db
from models.bookingGatewayPayment import BookingGatewayPayment
from services.app_checkout import IST
from services.security import auth_required_self

MEAL_PURPOSE = "booking_meal"
LATE_ORDER_HOURS = 2     # a confirmed session that started late may still order

_RECEIPT = re.compile(r"meal_(\d{1,10})_\d{10,16}")


def order_booking_id(body):
    """The booking a create_order request buys food for, or None."""
    receipt = body.get("receipt")
    match = _RECEIPT.fullmatch(receipt) if isinstance(receipt, str) else None
    if match:
        return int(match.group(1))
    if body.get("purpose") == MEAL_PURPOSE and str(body.get("booking_id") or "").isdigit():
        return int(body["booking_id"])
    return None


def signed_in_gamer(claims):
    """(user id, error response) for a gamer's token; (None, None) for staff and services.

    `claims` are unverified: they only decide that the token must now be verified.
    """
    cafe_session = claims.get("staff") or claims.get("scope") or isinstance(claims.get("sub"), dict)
    if cafe_session or not claims.get("uuid"):
        return None, None
    refused = auth_required_self(decrypt_user=True)(lambda: None)()
    return (None, refused) if refused is not None else (int(g.auth_user_id), None)


def refusal(user_id, booking_id):
    """Why this gamer can't order food for this booking: (message, code, status) or None."""
    row = db.session.execute(text("""
        SELECT b.user_id, lower(COALESCE(b.status, '')) AS status, s.start_time, s.end_time,
               COALESCE(CAST(b.squad_details AS jsonb)->>'booked_date',
                        (SELECT min(t.booked_date)::text FROM transactions t WHERE t.booking_id=b.id)) AS day
        FROM bookings b LEFT JOIN slots s ON s.id=b.slot_id WHERE b.id=:id
    """), {"id": int(booking_id)}).mappings().first()
    if not row or row["user_id"] != int(user_id):
        return "You can order food only for your own booking.", "not_your_booking", 403
    if row["status"] == "checked_in":
        return None
    if row["status"] in {"pending_verified", "pending_acceptance"}:
        return "Food can be ordered once this booking is confirmed.", "booking_not_confirmed", 409
    if row["status"] != "confirmed" or _is_over(row):
        return "This booking is over, so food can't be added to it.", "booking_over", 409
    return None


def _is_over(row):
    try:
        day = date.fromisoformat(str(row["day"])[:10])
    except ValueError:
        return False
    if not row["end_time"]:
        return False
    ends = datetime.combine(day, row["end_time"])
    if row["end_time"] <= row["start_time"]:
        ends += timedelta(days=1)
    return ends + timedelta(hours=LATE_ORDER_HOURS) < datetime.now(IST).replace(tzinfo=None)


def cafe_takes_orders(vendor_id):
    row = db.session.execute(text("SELECT settings FROM cafe_payment_policies WHERE vendor_id=:v"), {"v": vendor_id}).first()
    return ((row[0] if row else None) or {}).get("food_ordering", True) is not False


def remember_order(order_id, user_id, booking_id, amount_paise):
    """Write down an opened food order. Its payment id is not known yet."""
    db.session.add(BookingGatewayPayment(
        payment_id=str(order_id), order_id=str(order_id), user_id=int(user_id),
        amount=Decimal(int(amount_paise)) / 100, currency="INR", status=f"meal:{int(booking_id)}"))
    db.session.commit()


def captured_payment(client, order_id):
    """The order's payment that holds the money, or None."""
    payments = (client.order.payments(order_id) or {}).get("items") or []
    paid = next((p for p in payments if p.get("status") == "captured"), None)
    if paid:
        return paid
    waiting = next((p for p in payments if p.get("status") == "authorized"), None)
    return client.payment.capture(waiting["id"], waiting["amount"]) if waiting else None


def claim_payment(user_id, booking_id, total):
    """Use this gamer's paid food order of exactly `total` once. Returns its payment id or None.

    The caller owns the transaction, so food that fails to save leaves the payment unused.
    """
    rows = (BookingGatewayPayment.query
            .filter_by(user_id=int(user_id), status=f"meal:{int(booking_id)}", amount=Decimal(str(round(total, 2))))
            .order_by(BookingGatewayPayment.id.desc()).with_for_update().all())
    config = current_app.config
    client = razorpay.Client(auth=(config.get("RAZORPAY_KEY_ID"), config.get("RAZORPAY_KEY_SECRET"))) if rows else None
    for row in rows:
        payment = captured_payment(client, row.order_id)
        if payment and int(payment.get("amount") or 0) == int(row.amount * 100):
            row.payment_id, row.status = str(payment["id"]), "settled"
            return row.payment_id
    return None
