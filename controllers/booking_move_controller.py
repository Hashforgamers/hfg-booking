"""POST /api/vendor/<vendor_id>/bookings/<booking_id>/move (dashboard, additive).

Moves a not-yet-started booking to another station of the same device type, so staff
can check the player in elsewhere. The booking keeps its window and price; a rate-card
booking may only move to a station that card covers (another variant would price
differently, so that is refused with a clear message). The reservation is updated in
the existing data model (squad_details desk/assigned console ids + dashboard console_id,
which the console-assignment guard re-checks), an audit note is kept on the booking,
and the existing `booking_updated` event is emitted so the dashboard, app and kiosk
refresh.
"""
from datetime import datetime

from flask import Blueprint, g, jsonify, request
from sqlalchemy import text

from db.extensions import db
from services import flex_timing as ft
from services.vendor_access import require_vendor_permission

booking_move_blueprint = Blueprint("booking_move", __name__)


class MoveError(Exception):
    def __init__(self, status, code, message, **extra):
        super().__init__(message)
        self.status, self.code, self.extra = status, code, extra


def _clock12(value):
    return value.strftime("%I:%M %p").lstrip("0")


def _details(raw):
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw:
        import json
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
        except ValueError:
            return {}
    return {}


def _ids(value):
    return [int(x) for x in (value or []) if str(x).lstrip("-").isdigit() and int(x) > 0]


def station_name(console_id):
    return db.session.execute(text("SELECT model_number FROM consoles WHERE id=:c"), {"c": int(console_id)}).scalar() or f"Station {console_id}"


def move_booking(vendor_id, booking_id, console_id, actor=None, now=None):
    """Validate and apply the move. Caller commits. Returns the result payload."""
    from services import flex_booking

    vendor_id, booking_id, target = int(vendor_id), int(booking_id), int(console_id)
    now = now or datetime.now(ft.IST).replace(tzinfo=None)
    row = db.session.execute(text(f"""SELECT d.book_id,d.game_id,d.console_id,d.date,d.start_time,d.end_time,d.book_status,
            b.squad_details FROM VENDOR_{vendor_id}_DASHBOARD d JOIN bookings b ON b.id=d.book_id
        WHERE d.book_id=:b FOR UPDATE OF b"""), {"b": booking_id}).mappings().first()
    if not row:
        raise MoveError(404, "not_found", "Booking not found for this cafe.")
    if row["book_status"] != "upcoming":
        raise MoveError(409, "not_movable", "Only a booking that has not started can change station.")
    details = _details(row["squad_details"])
    held = _ids(details.get("desk_console_ids")) or _ids(details.get("assigned_console_ids")) or \
        ([int(row["console_id"])] if row["console_id"] and int(row["console_id"]) > 0 else [])
    if len(held) > 1 or (details.get("enabled") and int(details.get("player_count") or 1) > 1):
        raise MoveError(409, "squad", "Squad bookings hold several stations. Pick the stations when you check them in.")
    if held == [target]:
        raise MoveError(409, "same_station", "The booking is already on this station.")

    consoles = {c["id"]: c for c in flex_booking.game_consoles(vendor_id, row["game_id"])}
    name = station_name(target)
    if target not in consoles:
        other = db.session.execute(text("SELECT 1 FROM consoles WHERE id=:c AND vendor_id=:v"), {"c": target, "v": vendor_id}).first()
        raise MoveError(409, "wrong_type" if other else "not_found",
                        f"{name} is a different device type or under maintenance." if other else "Station not found for this cafe.")

    # A rate-card booking stays within that card's stations: another variant prices differently.
    desk = details.get("desk_pricing") if isinstance(details.get("desk_pricing"), dict) else {}
    if desk.get("profile") and _ids(details.get("desk_console_ids")):
        from controllers.desk_operations import get_desk_card
        try:
            covered = _ids(get_desk_card(vendor_id, row["game_id"], desk["profile"])["definition"].get("console_ids"))
        except ValueError:
            covered = []
        if covered and target not in covered:
            card = desk.get("rate_name") or desk.get("model_name") or "its rate card"
            raise MoveError(409, "variant_mismatch",
                            f"{name} is a different variant from {card} — the price differs. Change the booking's rate to use it.",
                            rate_card=card)

    start, end = ft.slot_window(row["date"], row["start_time"], row["end_time"])
    flex_booking.lock_consoles(vendor_id, sorted({target, *held}))
    busy = flex_booking.console_busy(vendor_id, [target], start, end, now, [booking_id]).get(target, [])
    clash = sorted(left for left, right in busy if ft.overlaps(start, end, left, right))
    if clash:
        raise MoveError(409, "station_busy",
                        f"{name} is busy from {_clock12(max(clash[0], start))} during this booking. Pick another free station.",
                        busy_from=ft.iso(clash[0]))

    if _ids(details.get("desk_console_ids")):
        details["desk_console_ids"] = [target]
    if _ids(details.get("assigned_console_ids")) or row["console_id"] and int(row["console_id"]) > 0:
        details["assigned_console_ids"] = [target]
    moves = list(details.get("station_moves") or [])
    moves.append({"from": held[0] if held else None, "to": target, "at": datetime.now(ft.IST).replace(tzinfo=None).isoformat(timespec="seconds"),
                  "by": (actor or {}).get("name"), "role": (actor or {}).get("role")})
    details["station_moves"] = moves[-10:]
    import json
    # Reservation first, then the dashboard row: the assignment guard checks the row against it.
    db.session.execute(text("UPDATE bookings SET squad_details=CAST(:d AS json) WHERE id=:b"),
                       {"d": json.dumps(details), "b": booking_id})
    db.session.execute(text(f"UPDATE VENDOR_{vendor_id}_DASHBOARD SET console_id=:c WHERE book_id=:b"),
                       {"c": target, "b": booking_id})
    return {"success": True, "booking_id": booking_id, "from_console_id": held[0] if held else None,
            "console_id": target, "station": name, "start_at": ft.iso(start), "end_at": ft.iso(end), "price_change": 0.0}


def _actor():
    claims = getattr(g, "vendor_claims", None) or {}
    staff = claims.get("staff") or {}
    return {"name": staff.get("name") or claims.get("name") or "Owner", "role": staff.get("role") or "owner"}


@booking_move_blueprint.route("/vendor/<int:vendor_id>/bookings/<int:booking_id>/move", methods=["POST"])
@require_vendor_permission("booking.manage")
def move(vendor_id, booking_id):
    body = request.get_json(silent=True) or {}
    try:
        console_id = int(body.get("console_id"))
    except (TypeError, ValueError):
        return jsonify(success=False, code="invalid_station", message="Choose a station."), 400
    try:
        result = move_booking(vendor_id, booking_id, console_id, _actor())
        db.session.commit()
    except MoveError as e:
        db.session.rollback()
        return jsonify(success=False, code=e.code, message=str(e), **e.extra), e.status
    except Exception as e:  # the assignment guard (23514) or a race
        db.session.rollback()
        if "reserved" in str(e).lower() or "23514" in str(e):
            return jsonify(success=False, code="station_busy", message="That station was just taken. Pick another free station."), 409
        raise
    try:
        from flask import current_app
        from utils.realtime import emit_vendor_event
        emit_vendor_event(current_app.extensions.get("socketio"), "booking_updated",
                          {"booking_id": booking_id, "bookingId": booking_id, "status": "confirmed", "reason": "station_moved",
                           "console_id": result["console_id"], "from_console_id": result["from_console_id"]}, vendor_id)
    except Exception:
        pass
    return jsonify(result)
