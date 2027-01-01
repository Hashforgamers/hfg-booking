"""Players of a session: names, and friends who join part-way (rules in services.session_players).

GET  /api/vendor/<v>/bookings/<b>/players[?add=2&joined_at=...]   players, and the price for `add` more
POST /api/vendor/<v>/bookings/<b>/players                         add friends and record their charge
GET  /api/vendor/<v>/bookings/<b>/breakdown[?with=12,13]          each player's times and price (services.visit_breakdown)
GET  /api/vendor/<v>/bookings/<b>/players/checkout?players=2,3    what they owe if they leave now (services.player_checkout)
POST /api/vendor/<v>/bookings/<b>/players/checkout                they leave; the rest play on
DELETE /api/vendor/<v>/bookings/<b>/players/<position>/checkout   they are back
PUT  /api/vendor/<v>/bookings/<b>/players/<position>              fill in or correct a name and phone
"""
from flask import Blueprint, current_app, jsonify, request

from db.extensions import db
from services import session_players
from services.cash_shift_guard import cash_shift_block
from services.session_players import PlayersError
from services.vendor_access import require_vendor_permission

session_players_blueprint = Blueprint("session_players", __name__)


@session_players_blueprint.errorhandler(PlayersError)
def _handle(error):
    db.session.rollback()
    return jsonify(success=False, code=error.code, message=str(error), **error.details), error.status


def _announce(vendor_id, booking_id, event, **fields):
    try:
        from utils.realtime import emit_vendor_event
        emit_vendor_event(current_app.extensions.get("socketio"), "booking_payment_update",
                          {"vendorId": vendor_id, "bookingId": booking_id, "booking_id": booking_id,
                           "event": event, **fields}, vendor_id)
    except Exception:
        current_app.logger.warning("session players emit failed booking=%s", booking_id)


@session_players_blueprint.route("/vendor/<int:vendor_id>/bookings/<int:booking_id>/players", methods=["GET"])
@require_vendor_permission("booking.manage")
def get_players(vendor_id, booking_id):
    add = request.args.get("add", type=int)
    if request.args.get("add") is not None and (add is None or not 1 <= add <= 50):
        raise PlayersError("Choose how many players joined.")
    result = session_players.overview(vendor_id, booking_id, add, request.args.get("joined_at"))
    db.session.rollback()  # read-only
    response = jsonify(success=True, **result)
    response.headers["Cache-Control"] = "no-store"
    return response


@session_players_blueprint.route("/vendor/<int:vendor_id>/bookings/<int:booking_id>/breakdown", methods=["GET"])
@require_vendor_permission("booking.manage")
def get_breakdown(vendor_id, booking_id):
    """Other bookings of an ended visit are named in `with`; a running one finds its own."""
    from services.visit_breakdown import visit_breakdown
    others = [int(i) for i in request.args.get("with", "").split(",") if i.isdecimal() and len(i) < 10][:50]
    result = visit_breakdown(vendor_id, booking_id, others)
    db.session.rollback()  # read-only
    if result is None:
        raise PlayersError("Booking not found for this cafe.", 404, "not_found")
    response = jsonify(success=True, breakdown=result)
    response.headers["Cache-Control"] = "no-store"
    return response


@session_players_blueprint.route("/vendor/<int:vendor_id>/bookings/<int:booking_id>/players", methods=["POST"])
@require_vendor_permission("booking.manage")
def post_players(vendor_id, booking_id):
    from controllers.booking_controller import resolve_transaction_actor
    data = request.get_json(silent=True) or {}
    blocked = cash_shift_block(vendor_id, data.get("payment"))
    if blocked:
        return blocked
    result = session_players.add_players(vendor_id, booking_id, data,
                                         resolve_transaction_actor(request, default_source="dashboard"))
    db.session.commit()
    if not result["already_recorded"]:
        _announce(vendor_id, booking_id, "players_added", amount_added=result["join"]["amount"],
                  player_count=result["player_count"], payment_use_case=result["join"]["payment"])
    return jsonify(success=True, **result)


@session_players_blueprint.route("/vendor/<int:vendor_id>/bookings/<int:booking_id>/players/<int:position>", methods=["PUT"])
@require_vendor_permission("booking.manage")
def put_player(vendor_id, booking_id, position):
    result = session_players.edit_player(vendor_id, booking_id, position, request.get_json(silent=True) or {})
    db.session.commit()
    _announce(vendor_id, booking_id, "players_updated", player_count=result["player_count"])
    return jsonify(success=True, **result)


@session_players_blueprint.route("/vendor/<int:vendor_id>/bookings/<int:booking_id>/players/checkout", methods=["GET"])
@require_vendor_permission("booking.manage")
def get_checkout(vendor_id, booking_id):
    from services.player_checkout import quote_checkout
    places = [int(p) for p in request.args.get("players", "").split(",") if p.isdecimal() and len(p) < 4]
    result = quote_checkout(vendor_id, booking_id, places, request.args.get("left_at"), request.args.get("round_off") == "1")
    db.session.rollback()  # read-only
    response = jsonify(success=True, quote=result)
    response.headers["Cache-Control"] = "no-store"
    return response


@session_players_blueprint.route("/vendor/<int:vendor_id>/bookings/<int:booking_id>/players/checkout", methods=["POST"])
@require_vendor_permission("booking.manage")
def post_checkout(vendor_id, booking_id):
    from controllers.booking_controller import resolve_transaction_actor
    from services.player_checkout import check_out
    data = request.get_json(silent=True) or {}
    if data.get("paid_by") is None and any(isinstance(p, dict) and p.get("mode") == "cash" for p in data.get("payments") or []):
        blocked = cash_shift_block(vendor_id, "cash")
        if blocked:
            return blocked
    result = check_out(vendor_id, booking_id, data, resolve_transaction_actor(request, default_source="dashboard"))
    db.session.commit()
    if not result["already_recorded"]:
        _announce(vendor_id, booking_id, "players_updated", player_count=result["playing"])
    return jsonify(success=True, **result)


@session_players_blueprint.route("/vendor/<int:vendor_id>/bookings/<int:booking_id>/players/<int:position>/checkout", methods=["DELETE"])
@require_vendor_permission("booking.manage")
def delete_checkout(vendor_id, booking_id, position):
    from services.player_checkout import bring_back
    result = bring_back(vendor_id, booking_id, position)
    db.session.commit()
    _announce(vendor_id, booking_id, "players_updated", player_count=result["playing"])
    return jsonify(success=True, **result)
