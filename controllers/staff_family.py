"""Staff family: who they are and which employee pays for them (see services/staff_family.py)."""
from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from db.extensions import db
from services import staff_family as family
from services.vendor_access import require_vendor_permission

staff_family = Blueprint("staff_family", __name__)


@staff_family.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@staff_family.errorhandler(family.StaffFamilyError)
def refused(error):
    db.session.rollback()
    return jsonify(success=False, error=str(error), message=str(error)), error.status


@staff_family.errorhandler(SQLAlchemyError)
def database_error(error):
    db.session.rollback()
    current_app.logger.exception("Staff family database request failed")
    message = "Could not reach the staff family list. Please retry."
    return jsonify(success=False, error=message, message=message), 503


@staff_family.get("/vendor/<int:vendor_id>/staff-family")
@require_vendor_permission("booking.manage")
def list_family(vendor_id):
    # Not migrated yet: the dashboard hides the option instead of showing an error.
    if not family.ready():
        return jsonify(success=True, available=False, staff=[], relations=[])
    return jsonify(success=True, available=True, staff=family.directory(vendor_id), relations=family.RELATIONS)


@staff_family.post("/vendor/<int:vendor_id>/staff-family")
@require_vendor_permission("booking.manage")
def add_family(vendor_id):
    data = request.get_json(silent=True) or {}
    try:
        staff_id = int(data.get("staff_id"))
    except (TypeError, ValueError):
        raise family.StaffFamilyError("Choose the team member who pays.")
    claims = getattr(g, "vendor_claims", None) or {}
    actor = claims.get("staff") if isinstance(claims.get("staff"), dict) else {}
    member_id = family.add_member(vendor_id, staff_id, data.get("name"), data.get("relation"),
                                  {"id": str(actor.get("id") or "") or None, "name": actor.get("name")})
    db.session.commit()
    return jsonify(success=True, member_id=member_id, staff=family.directory(vendor_id)), 201


@staff_family.delete("/vendor/<int:vendor_id>/staff-family/<int:member_id>")
@require_vendor_permission("staff.manage")
def remove_family(vendor_id, member_id):
    family.remove_member(vendor_id, member_id)
    db.session.commit()
    return jsonify(success=True, staff=family.directory(vendor_id))


@staff_family.get("/vendor/<int:vendor_id>/bookings/<int:booking_id>/staff-family")
@require_vendor_permission("booking.manage")
def booking_family(vendor_id, booking_id):
    return jsonify(success=True, family=family.for_booking(vendor_id, booking_id))


@staff_family.put("/vendor/<int:vendor_id>/bookings/<int:booking_id>/staff-family")
@require_vendor_permission("booking.manage")
def set_booking_family(vendor_id, booking_id):
    """End session: bill this session to an employee's family, or back to the gamer (member_id null).
    booking_ids: the other bookings on the same bill."""
    data = request.get_json(silent=True) or {}
    if "member_id" not in data:
        raise family.StaffFamilyError("Choose a family member.")
    try:
        ids = [booking_id, *(int(b) for b in data.get("booking_ids") or [])]
    except (TypeError, ValueError):
        raise family.StaffFamilyError("Booking not found for this cafe.", 404)
    family.set_family(vendor_id, ids, data["member_id"])
    db.session.commit()
    return jsonify(success=True, family=family.for_booking(vendor_id, booking_id))
