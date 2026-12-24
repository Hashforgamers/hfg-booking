"""Transactions: correct how a desk payment was collected, or discard a whole bill (owner only)."""
from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from db.extensions import db
from services import desk_payments as payments
from services import player_payments
from services import transaction_discard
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
    return jsonify(success=False, error="Could not save. Nothing was changed. Please retry."), 503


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
        " ".join(str(data.get("reason") or "").split())[:200] or None, player_payments.parse(data.get("payments")))
    db.session.commit()
    if changed:
        from utils.realtime import emit_vendor_event
        try:
            emit_vendor_event(current_app.extensions.get("socketio"), "booking_payment_update",
                              {"transaction_id": bill["transaction_ids"][0], "payment_use_case": "payment_edited", "status": "paid"}, vendor_id)
        except Exception:
            current_app.logger.warning("desk payment edit: socket emit failed for vendor %s", vendor_id)
    return jsonify(success=True, payment=bill, changed=changed)


def _is_owner():
    """Signed in as the owner. The shared cafe login is not enough: staff use it too."""
    staff = (getattr(g, "vendor_claims", None) or {}).get("staff")
    return isinstance(staff, dict) and str(staff.get("role") or "").lower() == "owner"


def _owner(what="discard a transaction"):
    if not _is_owner():
        raise payments.PaymentError(f"Only the owner can {what}.", 403)
    staff = g.vendor_claims["staff"]
    return {"staff_id": staff.get("id") or staff.get("staff_id") or "owner", "staff_name": staff.get("name") or "Owner"}


@desk_payments.get("/vendor/<int:vendor_id>/desk-payments/discard")
@require_vendor_permission("wallet.refund")
def preview_discard(vendor_id):
    _owner()
    bill = transaction_discard.preview(vendor_id, _ids(str(request.args.get("ids") or "").split(",")))
    db.session.rollback()  # read-only: free the row locks
    return jsonify(success=True, bill=bill)


@desk_payments.post("/vendor/<int:vendor_id>/desk-payments/discard")
@require_vendor_permission("wallet.refund")
def discard_transaction(vendor_id):
    actor = _owner()
    data = request.get_json(silent=True) or {}
    reason = " ".join(str(data.get("reason") or "").split())[:200]
    if len(reason) < 3:
        raise payments.PaymentError("Say why this transaction is being discarded.")
    try:
        expected = int(round(float(data["expected_amount"]) * 100))
    except (KeyError, TypeError, ValueError, OverflowError):
        raise payments.PaymentError("Refresh Transactions and try again.")
    bill = transaction_discard.discard(vendor_id, _ids(data.get("transaction_ids") or []), reason, expected, actor)
    db.session.commit()
    _announce(vendor_id, bill, "discarded")
    return jsonify(success=True, bill=bill)


def _announce(vendor_id, bill, status):
    from utils.realtime import emit_vendor_event
    try:
        emit_vendor_event(current_app.extensions.get("socketio"), "booking_payment_update",
                          {"transaction_id": bill["transaction_ids"][0], "payment_use_case": f"payment_{status}", "status": status}, vendor_id)
    except Exception:
        current_app.logger.warning("transaction %s: socket emit failed for vendor %s", status, vendor_id)


@desk_payments.get("/vendor/<int:vendor_id>/desk-payments/discarded")
@require_vendor_permission("wallet.refund")
def discarded_transactions(vendor_id):
    if not _is_owner():
        raise payments.PaymentError("Only the owner can see discarded transactions.", 403)
    page = max(1, min(request.args.get("page", 1, type=int) or 1, 100000))
    result = transaction_discard.discarded(vendor_id, " ".join(str(request.args.get("q") or "").lstrip("#").split())[:80], page)
    db.session.rollback()
    return jsonify(success=True, **result)


@desk_payments.post("/vendor/<int:vendor_id>/desk-payments/discarded/<int:discard_id>/restore")
@require_vendor_permission("wallet.refund")
def restore_transaction(vendor_id, discard_id):
    bill = transaction_discard.restore(vendor_id, discard_id, _owner("add back a discarded transaction"))
    db.session.commit()
    _announce(vendor_id, bill, "restored")
    return jsonify(success=True, bill=bill)
