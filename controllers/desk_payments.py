"""Transactions > edit payment: see and correct how a desk payment was collected."""
from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from db.extensions import db
from services import desk_payments as payments
from services.vendor_access import require_vendor_permission

desk_payments = Blueprint("desk_payments", __name__)


@desk_payments.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@desk_payments.errorhandler(payments.PaymentError)
def refused(error):
    db.session.rollback()
    return jsonify(success=False, error=error.message, message=error.message), error.status


@desk_payments.errorhandler(SQLAlchemyError)
def database_error(error):
    db.session.rollback()
    current_app.logger.exception("Desk payment edit failed")
    return jsonify(success=False, error="Could not save. The payment was not changed. Please retry."), 503


def _ids(raw):
    try:
        ids = [int(i) for i in raw]
    except (TypeError, ValueError):
        ids = []
    if not 1 <= len(ids) <= 100:
        raise payments.PaymentError("Choose a payment.")
    return ids


@desk_payments.get("/vendor/<int:vendor_id>/desk-payments")
@require_vendor_permission("wallet.refund")
def get_payment(vendor_id):
    bill = payments.read(vendor_id, _ids(str(request.args.get("ids") or "").split(",")))
    db.session.rollback()  # read-only: free the row locks
    return jsonify(success=True, payment=bill)


@desk_payments.put("/vendor/<int:vendor_id>/desk-payments")
@require_vendor_permission("wallet.refund")
def put_payment(vendor_id):
    data = request.get_json(silent=True) or {}
    parts = payments.parse_parts(data.get("payments"))
    if parts is None:
        raise payments.PaymentError("Enter how much was paid each way.")
    paise = lambda key: payments.to_paise(data[key]) if data.get(key) is not None else None  # noqa: E731
    staff = (getattr(g, "vendor_claims", None) or {}).get("staff")
    staff = staff if isinstance(staff, dict) else {}
    bill, changed = payments.edit(
        vendor_id, _ids(data.get("transaction_ids") or []), parts, paise("discount"), paise("expected_collected"),
        {"staff_id": staff.get("id") or staff.get("staff_id"), "staff_name": staff.get("name")},
        " ".join(str(data.get("reason") or "").split())[:200] or None)
    db.session.commit()
    if changed:
        from utils.realtime import emit_vendor_event
        try:
            emit_vendor_event(current_app.extensions.get("socketio"), "booking_payment_update",
                              {"transaction_id": bill["transaction_ids"][0], "payment_use_case": "payment_edited", "status": "paid"}, vendor_id)
        except Exception:
            current_app.logger.warning("desk payment edit: socket emit failed for vendor %s", vendor_id)
    return jsonify(success=True, payment=bill, changed=changed)
