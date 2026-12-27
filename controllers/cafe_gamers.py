"""Gamers of a cafe: save one who isn't playing now, and combine repeated records of one person."""
from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from db.extensions import db
from services.cafe_gamers import create_account, find_account, is_cafe_gamer, saved_gamers_ready
from services.combine_gamers import CombineError, combine, undo
from services.credit_workflow import person_name
from services.member_profiles import clean_details, save_details
from services.memberships import MembershipError
from services.vendor_access import require_vendor_permission

cafe_gamers = Blueprint("cafe_gamers", __name__)


@cafe_gamers.post("/vendor/<int:vendor_id>/gamers")
@require_vendor_permission("booking.manage")
def add_gamer(vendor_id):
    """Body: name, phone, email (optional). Links the Hash account with that phone, or creates one.

    201 when newly added to this cafe, 200 with already_added when the cafe had them.
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(success=False, error="A JSON object is required."), 400
    try:
        name = person_name(body.get("name"), "Name")
        if not str(body.get("phone") or "").strip():
            raise ValueError("Enter a mobile number.")
        details = clean_details({"phone": body["phone"], "email": body.get("email")}, None)
    except (ValueError, MembershipError) as error:
        return jsonify(success=False, error=str(error)), 400
    try:
        if not saved_gamers_ready(db.session):
            return jsonify(success=False, error="Run sql/20261223_membership_customers.sql on the booking database first."), 503
        # Two desks adding the same number together must not make two accounts.
        db.session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:p))"), {"p": f"gamer:{details['phone']}"})
        user = find_account(details["phone"], details.get("email"))
        created = user is None
        if created:
            user = create_account(name, details["phone"], details.get("email"))
        already = not created and is_cafe_gamer(db.session, vendor_id, user.id)
        save_details(vendor_id, user.id, details)
        gamer = {"id": user.id, "name": user.name, "phone": details["phone"], "email": details.get("email")}
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("add_gamer failed vendor_id=%s", vendor_id)
        return jsonify(success=False, error="Could not save the gamer. Please retry."), 503
    return jsonify(success=True, created=created, already_added=already, gamer=gamer), 200 if already else 201


def _actor():
    staff = (getattr(g, "vendor_claims", None) or {}).get("staff")
    staff = staff if isinstance(staff, dict) else {}
    return {"staff_id": staff.get("id") or staff.get("staff_id") or "owner", "staff_name": staff.get("name") or "Owner"}


def _change(vendor_id, work):
    """Run ``work``, save it, and drop the cached booking lists of the gamers it touched."""
    from controllers.booking_controller import _invalidate_user_bookings_cache
    try:
        result, user_ids = work()
        db.session.commit()
    except CombineError as error:
        db.session.rollback()
        return jsonify(success=False, error=str(error)), error.status
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("combine gamers failed vendor_id=%s", vendor_id)
        return jsonify(success=False, error="Could not combine these gamers. Nothing was changed; please retry."), 503
    for user_id in user_ids:
        _invalidate_user_bookings_cache(user_id)
    return jsonify(success=True, **result), 200


@cafe_gamers.post("/vendor/<int:vendor_id>/gamers/combine")
@require_vendor_permission("booking.manage")
def combine_gamers(vendor_id):
    """Body: keep_id, combine_ids. Everything the others have at this cafe moves to keep_id."""
    body = request.get_json(silent=True) or {}
    keep_id, others = body.get("keep_id"), body.get("combine_ids")
    if not isinstance(others, list):
        return jsonify(success=False, error="Choose the gamers to combine."), 400
    return _change(vendor_id, lambda: (combine(vendor_id, keep_id, others, _actor()), [keep_id, *others]))


@cafe_gamers.post("/vendor/<int:vendor_id>/gamers/combine/<int:combine_id>/undo")
@require_vendor_permission("booking.manage")
def undo_combine(vendor_id, combine_id):
    def work():
        result = undo(vendor_id, combine_id, _actor())
        return result, result.pop("user_ids")
    return _change(vendor_id, work)
