"""Front Desk: save a gamer who isn't playing now, with no booking and no charge."""
from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from db.extensions import db
from services.cafe_gamers import create_account, find_account, is_cafe_gamer, saved_gamers_ready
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
