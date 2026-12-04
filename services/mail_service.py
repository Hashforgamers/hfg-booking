import html
from typing import Iterable

from flask import current_app
from flask_mail import Message

from db.extensions import mail
from services.email_template import build_hfg_email_html, email_text
from services.hash_mail import money, send_template
from services.walkin_contact import is_placeholder_email, public_email, public_phone


def _to_float(value, default=0.0) -> float:
    try:
        return float(value)
    except Exception:
        return float(default)


def _safe(value) -> str:
    return html.escape(str(value or ""))


def _normalize_recipients(recipients: Iterable[str]) -> list[str]:
    if isinstance(recipients, str):
        recipients = [recipients]
    normalized = []
    for item in recipients or []:
        email = str(item or "").strip()
        # Walk-ins without an email have NULL or a placeholder address.
        if email and not is_placeholder_email(email):
            normalized.append(email)
    return normalized


def send_email(subject, recipients, body, html_fragment=None):
    """Legacy one-off sender: wraps a pre-built fragment in the standard layout."""
    recipient_list = _normalize_recipients(recipients)
    if not recipient_list:
        current_app.logger.warning("Skipping email '%s' because recipient list is empty", subject)
        return

    msg = Message(subject, recipients=recipient_list)
    msg.body = email_text(html_fragment) if html_fragment else body
    msg.html = build_hfg_email_html(
        subject=subject,
        content_html=html_fragment or f"<p>{_safe(body)}</p>",
        preview_text=subject,
    )

    try:
        mail.send(msg)
        current_app.logger.info("Mail sent successfully to %s", recipient_list)
    except Exception as exc:
        current_app.logger.error("Failed to send email '%s' to %s: %s", subject, recipient_list, exc)


def _amount(value):
    value = _to_float(value)
    return money(value) if value > 0 else ""


def _items(rows, total_key="total_price"):
    out = []
    for meal in rows or []:
        qty = _to_float(meal.get("quantity", 1), 1)
        unit_price = _to_float(meal.get("unit_price", 0))
        total_price = _to_float(meal.get(total_key, meal.get("total_price", unit_price * qty)))
        out.append({
            "name": str(meal.get("name") or "Item"),
            "quantity": str(int(qty)),
            "unit_price": money(unit_price),
            "total_price": money(total_price),
            "_total": total_price,
        })
    return out


# Templates: super admin > Email. Defaults: services/hash_mail_templates.py.
def booking_mail(
    gamer_name,
    gamer_phone,
    gamer_email,
    cafe_name,
    booking_date,
    booked_for_date,
    booking_details,
    price_paid,
    extra_meals=None,
    extra_controller_fare=0,
    waive_off_amount=0,
    app_fee_amount=0,
    net_total=None,
):
    meals = _items(extra_meals)
    send_template("gamer.booking_confirmed", _normalize_recipients([gamer_email]), {
        "gamer_name": gamer_name or "there",
        "gamer_phone": public_phone(gamer_phone) or "Not provided",
        "gamer_email": public_email(gamer_email) or "Not provided",
        "cafe_name": cafe_name or "the cafe",
        "booking_date": str(booking_date or ""),
        "booked_for_date": str(booked_for_date or ""),
        "total_paid": money(price_paid),
        "extra_controller_fare": _amount(extra_controller_fare),
        "discount": ("-" + money(waive_off_amount)) if _to_float(waive_off_amount) > 0 else "",
        "sessions": [
            {"booking_id": f"#{item.get('booking_id')}", "slot_time": str(item.get("slot_time") or "")}
            for item in (booking_details or [])
        ],
        "meals": meals,
        "meals_total": money(sum(m["_total"] for m in meals)) if meals else "",
    })


def meals_added_mail(
    gamer_name,
    gamer_email,
    cafe_name,
    booking_id,
    slot_time,
    added_meals,
    meals_total,
    updated_booking_total,
    booking_date=None,
    app_fee_amount=0,
    net_total=None,
):
    send_template("gamer.booking_items_added", _normalize_recipients([gamer_email]), {
        "gamer_name": gamer_name or "there",
        "cafe_name": cafe_name or "the cafe",
        "booking_id": booking_id,
        "slot_time": str(slot_time or ""),
        "booking_date": str(booking_date or ""),
        "items": _items(added_meals),
        "items_total": money(meals_total),
        "booking_total": money(updated_booking_total),
    })


def reject_booking_mail(gamer_name, gamer_email, cafe_name, reason="No reason provided"):
    reason = str(reason or "").strip()
    send_template("gamer.booking_not_confirmed", _normalize_recipients([gamer_email]), {
        "gamer_name": gamer_name or "there",
        "cafe_name": cafe_name or "the cafe",
        "reason": "" if reason.lower() == "no reason provided" else reason,
        "app_url": (current_app.config.get("HASH_APP_URL") or "https://hashforgamers.com"),
    })


def extra_booking_time_mail(
    username,
    user_email,
    booked_date,
    slot_time,
    console_type,
    console_number,
    amount,
    mode_of_payment,
    app_fee_amount=0,
):
    send_template("gamer.extra_time_receipt", _normalize_recipients([user_email]), {
        "gamer_name": username or "there",
        "booked_date": str(booked_date or ""),
        "slot_time": str(slot_time or ""),
        "console": f"{console_type or ''} #{console_number}".strip(),
        "amount": money(amount),
        "payment_method": str(mode_of_payment or ""),
    })


def vendor_booking_notification_mail(
    vendor_email,
    cafe_name,
    booking_date,
    booked_for_date,
    payment_type,
    booking_details,
    total_amount_paid,
    total_app_fee=0,
    net_total_paid=None,
    notification_type="booking_confirmed",
    gamer_name=None,
    accept_action_url=None,
    reject_action_url=None,
    dashboard_url=None,
):
    total_amount_paid = _to_float(total_amount_paid)
    total_app_fee = _to_float(total_app_fee)
    resolved_net_total = _to_float(net_total_paid, max(total_amount_paid - total_app_fee, 0.0))
    normalized_type = str(notification_type or "booking_confirmed").strip().lower()
    is_pending_request = normalized_type in {"booking_requested", "pending", "pending_acceptance"}
    dashboard = dashboard_url or current_app.config.get("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com"
    send_template("cafe.booking_request" if is_pending_request else "cafe.new_booking", [vendor_email], {
        "cafe_name": cafe_name or "there",
        "gamer_name": gamer_name or next((str(i.get("gamer_name")) for i in (booking_details or []) if i.get("gamer_name")), ""),
        "booking_date": str(booking_date or ""),
        "booked_for_date": str(booked_for_date or ""),
        "payment_type": str(payment_type or ""),
        "total_amount": money(total_amount_paid),
        "platform_fee": _amount(total_app_fee),
        "cafe_earnings": money(resolved_net_total) if total_app_fee > 0 else "",
        "sessions": [
            {
                "booking_id": f"#{item.get('booking_id')}",
                "gamer_name": str(item.get("gamer_name") or "Guest"),
                "slot_time": str(item.get("slot_time") or ""),
                "amount": money(item.get("amount_paid")),
            }
            for item in (booking_details or [])
        ],
        "accept_url": accept_action_url or "",
        "reject_url": reject_action_url or "",
        "dashboard_url": dashboard,
    })
