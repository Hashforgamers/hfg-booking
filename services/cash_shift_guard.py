"""Cash at the desk needs an open cash-drawer shift.

Shifts live in cafe_staff_shifts (owned by hfg-dashboard-service). UPI and card go to the
cafe's bank account, so only cash is blocked. The 409 body carries code 'shift_required',
which hash-dashboard turns into its Start shift screen.
"""
from flask import current_app, jsonify
from sqlalchemy import text

from db.extensions import db

SHIFT_REQUIRED_CODE = "shift_required"
SHIFT_REQUIRED_MESSAGE = "No shift is open. Start a shift before taking cash."
CASH_MODES = {"cash", "offline", "cash_at_cafe", "desk_cash", "pay_at_cafe_cash"}


class ShiftRequired(ValueError):
    """A ValueError so existing route handlers see it; check .code to answer 409."""
    code = SHIFT_REQUIRED_CODE

    def __init__(self, message=SHIFT_REQUIRED_MESSAGE):
        super().__init__(message)
        self.message = message


def is_cash(mode) -> bool:
    return str(mode or "").strip().lower().replace(" ", "_") in CASH_MODES


def open_shift_id(vendor_id):
    """Id of the cafe's open shift, or None. Fails open (returns 'unknown') if the table is missing."""
    try:
        with db.session.begin_nested():
            row = db.session.execute(
                text("SELECT id FROM cafe_staff_shifts WHERE vendor_id=:vendor AND closed_at IS NULL "
                     "ORDER BY opened_at DESC LIMIT 1"),
                {"vendor": int(vendor_id)},
            ).first()
        return row[0] if row else None
    except Exception as exc:  # table not there (tests, old schema): do not block the desk
        current_app.logger.warning("cash shift check skipped vendor=%s err=%s", vendor_id, exc)
        return "unknown"


def require_cash_shift(vendor_id, mode):
    """Raise ShiftRequired when cash is taken with no open shift."""
    if vendor_id is None or not is_cash(mode):
        return
    if open_shift_id(vendor_id) is None:
        raise ShiftRequired()


def shift_required_response(message=SHIFT_REQUIRED_MESSAGE):
    return jsonify(success=False, code=SHIFT_REQUIRED_CODE, error=message, message=message), 409


def cash_shift_block(vendor_id, mode):
    """Flask-style early return: None when allowed, else the 409 response."""
    try:
        require_cash_shift(vendor_id, mode)
    except ShiftRequired as exc:
        return shift_required_response(exc.message)
    return None
