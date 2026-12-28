"""Settings > Stations open for booking (rules in services.online_consoles)."""
from flask import Blueprint, jsonify, request

from db.extensions import db
from services import online_consoles
from services.vendor_access import require_vendor_permission

online_consoles_blueprint = Blueprint("online_consoles", __name__)


@online_consoles_blueprint.errorhandler(online_consoles.OnlineConsoleError)
def _handle(error):
    db.session.rollback()
    return jsonify(success=False, message=str(error)), error.status


@online_consoles_blueprint.route("/vendor/<int:vendor_id>/online-consoles", methods=["GET"])
@require_vendor_permission("booking.manage", "gaming.manage", "account.manage")
def get_online_consoles(vendor_id):
    response = jsonify(success=True, games=online_consoles.settings(vendor_id), schema_ready=online_consoles.schema_ready())
    response.headers["Cache-Control"] = "no-store"
    return response


@online_consoles_blueprint.route("/vendor/<int:vendor_id>/online-consoles/<int:console_type_id>", methods=["PUT"])
@require_vendor_permission("account.manage")
def put_online_limit(vendor_id, console_type_id):
    limit = online_consoles.save_limit(vendor_id, console_type_id, request.get_json(silent=True))
    db.session.commit()
    return jsonify(success=True, game_id=console_type_id, online_limit=limit)
