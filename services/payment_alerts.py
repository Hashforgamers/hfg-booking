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


def alert_if_not_booked(payment_id, user_id, booking_ids):
    """RQ job: email support unless the payment was used or already refunded."""
    if not has_app_context():
        from app import create_app
        with create_app().app_context():
            return alert_if_not_booked(payment_id, user_id, booking_ids)
    try:
        if db.session.execute(text("SELECT 1 FROM booking_gateway_payments WHERE payment_id=:p"), {"p": payment_id}).first():
            return False
        import razorpay
        config = current_app.config
        payment = razorpay.Client(auth=(config.get("RAZORPAY_KEY_ID"), config.get("RAZORPAY_KEY_SECRET"))).payment.fetch(payment_id)
        amount, refunded = int(payment.get("amount") or 0), int(payment.get("amount_refunded") or 0)
        if payment.get("status") != "captured" or refunded >= amount:
            return False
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
        rows = [("Payment ID", payment_id), ("Order ID", payment.get("order_id")),
                ("Amount to refund", f"\u20b9{(amount - refunded) / 100:.2f}"), ("Gamer", gamer.get("name")),
                ("Phone", gamer.get("phone")), ("Email", gamer.get("email"))]
        rows += [(f"Booking #{b['id']}", f"{b['cafe_name']}, {b['game_name']}, {b['day']} "
                                         f"{str(b['start_time'])[:5]}-{str(b['end_time'])[:5]} ({b['status']})") for b in bookings]
        current_app.logger.error("payment_alert.paid_not_booked payment_id=%s user_id=%s booking_ids=%s",
                                 payment_id, user_id, booking_ids)
        from services.hash_mail import load_settings
        from services.mail_service import send_email
        intro = "This payment was taken but no booking was confirmed. Refund it in Razorpay, or book the gamer in by hand."
        send_email(
            f"Refund needed: {payment_id} paid but not booked",
            [e.strip() for e in (os.getenv("PAYMENT_ALERT_EMAIL") or load_settings()["support_email"]).split(",")],
            intro,
            html_fragment=f"<p>{intro}</p>" + "".join(
                f"<p><strong>{escape(str(k))}:</strong> {escape(str(v or 'Not known'))}</p>" for k, v in rows),
        )
        return True
    finally:
        db.session.rollback()
