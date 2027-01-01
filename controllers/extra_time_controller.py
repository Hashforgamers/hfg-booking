"""Settings: charge for play past the booked end, and round off a few extra minutes (rules in services.extra_time_setting)."""
from flask import Blueprint, jsonify, request

from db.extensions import db
from services import extra_time_setting
from services.vendor_access import require_vendor_permission

extra_time_blueprint = Blueprint("extra_time", __name__)


@extra_time_blueprint.errorhandler(extra_time_setting.ExtraTimeSettingError)
def _handle(error):
    db.session.rollback()
    return jsonify(success=False, message=str(error)), error.status


@extra_time_blueprint.route("/vendor/<int:vendor_id>/extra-time/settings", methods=["GET"])
@require_vendor_permission("booking.manage")
def get_settings(vendor_id):
    response = jsonify(success=True,
                       settings=extra_time_setting.read(db.session, vendor_id),
                       schema_ready=extra_time_setting.schema_ready(db.session),
                       round_off_ready=extra_time_setting.round_off_ready(db.session))
    response.headers["Cache-Control"] = "no-store"
    return response


@extra_time_blueprint.route("/vendor/<int:vendor_id>/extra-time/settings", methods=["PUT"])
@require_vendor_permission("account.manage")
def put_settings(vendor_id):
    settings = extra_time_setting.save(db.session, vendor_id, request.get_json(silent=True) or {})
    db.session.commit()
    return jsonify(success=True, settings=settings)
