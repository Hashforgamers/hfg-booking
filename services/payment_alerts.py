"""Tell Hash support when a gamer's payment did not become a booking.

Refunds are made by hand (Bhanu, 2026-12-24), so someone has to hear about it.
Each booking payment is looked at once, a while after it was taken: the app may
still be repeating its confirm before that.
"""
import os
from datetime import timedelta
from html import escape

from flask import current_app, has_app_context
from sqlalchemy import text

from db.extensions import db

CHECK_AFTER_SECONDS = 600
FOOD_CHECK_AFTER_SECONDS = 1200   # counted from opening the order, so it includes paying


def watch(payment_id, user_id, booking_ids):
    """Schedule the check. Asking again for the same payment moves the one check."""
    try:
        ids = [int(b) for b in (booking_ids if isinstance(booking_ids, list) else [booking_ids]) if b]
        scheduler = current_app.extensions.get("scheduler")
        if not ids or not scheduler:
            return
        scheduler.enqueue_in(timedelta(seconds=CHECK_AFTER_SECONDS), alert_if_not_booked,
                             str(payment_id), int(user_id), ids, job_id=f"paid-not-booked-{payment_id}")
    except Exception:
        # The checkout matters more than its safety net.
        current_app.logger.exception("payment_alert.schedule_failed payment_id=%s", payment_id)


def watch_food_order(order_id):
    """Schedule the check of a food order that was just opened."""
    try:
        scheduler = current_app.extensions.get("scheduler")
        if scheduler:
            scheduler.enqueue_in(timedelta(seconds=FOOD_CHECK_AFTER_SECONDS), alert_if_food_not_added,
                                 str(order_id), job_id=f"paid-no-food-{order_id}")
    except Exception:
        current_app.logger.exception("payment_alert.schedule_failed order_id=%s", order_id)


def alert_if_food_not_added(order_id):
    """RQ job: email support when a food order was paid but its food never reached the booking."""
    if not has_app_context():
        from app import create_app
        with create_app().app_context():
            return alert_if_food_not_added(order_id)
    try:
        row = db.session.execute(text("SELECT user_id, status FROM booking_gateway_payments WHERE order_id=:o"),
                                 {"o": order_id}).first()
        if not row or not row.status.startswith("meal:"):
            return False
        from services.gamer_food_orders import captured_payment
        payment = captured_payment(_gateway(), order_id)
        if not payment or not _held(payment):
            return False
        _tell_support(payment, row.user_id, [int(row.status[5:])], "paid but food not added",
                      "This payment was taken for food but the food was not added to the booking. "
                      "Refund it in Razorpay, or add the food by hand.")
        return True
    finally:
        db.session.rollback()


def _gateway():
    import razorpay
    config = current_app.config
    return razorpay.Client(auth=(config.get("RAZORPAY_KEY_ID"), config.get("RAZORPAY_KEY_SECRET")))


def _held(payment):
    """Paise still with us."""
    if payment.get("status") != "captured":
        return 0
    return max(int(payment.get("amount") or 0) - int(payment.get("amount_refunded") or 0), 0)


def alert_if_not_booked(payment_id, user_id, booking_ids):
    """RQ job: email support unless the payment was used or already refunded."""
    if not has_app_context():
        from app import create_app
        with create_app().app_context():
            return alert_if_not_booked(payment_id, user_id, booking_ids)
    try:
        if db.session.execute(text("SELECT 1 FROM booking_gateway_payments WHERE payment_id=:p"), {"p": payment_id}).first():
            return False
        payment = _gateway().payment.fetch(payment_id)
        if not _held(payment):
            return False
        _tell_support(payment, user_id, booking_ids, "paid but not booked",
                      "This payment was taken but no booking was confirmed. Refund it in Razorpay, or book the gamer in by hand.")
        return True
    finally:
        db.session.rollback()


def _tell_support(payment, user_id, booking_ids, problem, intro):
    gamer = db.session.execute(text("""
        SELECT u.name, c.phone, c.email FROM users u
        LEFT JOIN contact_info c ON c.parent_id=u.id AND c.parent_type='user' WHERE u.id=:u LIMIT 1
    """), {"u": user_id}).mappings().first() or {}
    bookings = db.session.execute(text("""
        SELECT b.id, b.status, v.cafe_name, g.game_name, s.start_time, s.end_time,
               CAST(b.squad_details AS jsonb)->>'booked_date' AS day
        FROM bookings b JOIN available_games g ON g.id=b.game_id JOIN vendors v ON v.id=g.vendor_id
        LEFT JOIN slots s ON s.id=b.slot_id WHERE b.id = ANY(:ids) ORDER BY b.id
    """), {"ids": booking_ids}).mappings().all()
    rows = [("Payment ID", payment.get("id")), ("Order ID", payment.get("order_id")),
            ("Amount to refund", f"\u20b9{_held(payment) / 100:.2f}"), ("Gamer", gamer.get("name")),
            ("Phone", gamer.get("phone")), ("Email", gamer.get("email"))]
    rows += [(f"Booking #{b['id']}", f"{b['cafe_name']}, {b['game_name']}, {b['day']} "
                                     f"{str(b['start_time'])[:5]}-{str(b['end_time'])[:5]} ({b['status']})") for b in bookings]
    current_app.logger.error("payment_alert.%s payment_id=%s user_id=%s booking_ids=%s", problem.replace(" ", "_"),
                             payment.get("id"), user_id, booking_ids)
    from services.hash_mail import load_settings
    from services.mail_service import send_email
    send_email(
        f"Refund needed: {payment.get('id')} {problem}",
        [e.strip() for e in (os.getenv("PAYMENT_ALERT_EMAIL") or load_settings()["support_email"]).split(",")],
        intro,
        html_fragment=f"<p>{intro}</p>" + "".join(
            f"<p><strong>{escape(str(k))}:</strong> {escape(str(v or 'Not known'))}</p>" for k, v in rows),
    )
