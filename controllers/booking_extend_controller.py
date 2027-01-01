"""POST /api/vendor/<vendor_id>/bookings/<booking_id>/extend (dashboard, additive).

Extends a running (or upcoming) session on the player's own station. The server
derives everything that must not drift: the start (the booking's current end, so
overtime already played is covered), the station (the booking's own), the player,
and the price (the same flex quote / rate card a new booking uses). The extension
is created through newBooking with extendsBookingId, i.e. the established chained-
booking model: End session, overtime, kiosk timers and app history read it as
before, and the usual booking socket events fire.
"""
from datetime import timedelta

from flask import Blueprint, jsonify, request
from sqlalchemy import text

from db.extensions import db
from services import flex_timing as ft
from services.flex_timing import FlexError
from services.vendor_access import require_vendor_permission

booking_extend_blueprint = Blueprint("booking_extend", __name__)

PASS_THROUGH = ("paymentType", "deskProfile", "deskRevision", "pricingGame", "deskPricingMode",
                "waiveOffAmount", "selectedMeals", "payments", "pass_uid", "pass_verification_token")


def _error(status, code, message, **extra):
    return jsonify(success=False, code=code, message=message, **extra), status


def extension_target(vendor_id, booking_id):
    """The booking being extended: its window, station, player and game."""
    row = db.session.execute(text(f"""SELECT d.book_id,d.user_id,d.game_id,d.console_id,d.date,d.start_time,d.end_time,
            d.book_status,b.squad_details,g.game_name
        FROM VENDOR_{int(vendor_id)}_DASHBOARD d JOIN bookings b ON b.id=d.book_id
        JOIN available_games g ON g.id=d.game_id AND g.vendor_id=:v
        WHERE d.book_id=:b"""), {"b": int(booking_id), "v": int(vendor_id)}).mappings().first()
    if not row:
        return None
    console = int(row["console_id"] or -1)
    if console <= 0:
        assigned = (row["squad_details"] or {}).get("assigned_console_ids") or []
        console = int(assigned[0]) if len(assigned) == 1 else -1
    left, right = ft.slot_window(row["date"], row["start_time"], row["end_time"])
    return dict(row, console=console, starts=left, ends=right)


def carried_squad(vendor_id, booking_id, players):
    """The group playing now, for the booking that extends it."""
    if players <= 1:
        return {"enabled": False, "playerCount": 1, "members": []}
    from services.desk_consoles import chain_ids
    from services.player_checkout import gone_from
    from services.session_players import member_rows
    left = gone_from(booking_id)
    rows = [r for r in member_rows(chain_ids(vendor_id, booking_id), booking_id)
            if int(r["member_position"]) > 1 and r["name_snapshot"] and int(r["member_position"]) not in left]
    return {"enabled": True, "playerCount": players,
            "members": [{"name": r["name_snapshot"], "phone": r["phone_snapshot"] or ""} for r in rows]}


def clock12(value):
    return value.strftime("%I:%M %p").lstrip("0")


def conflict_message(station, start, max_minutes, next_at):
    """Plain text for the desk: who holds the station next and the most that still fits."""
    if next_at is None:
        return f"{station} can't be extended from {clock12(start)}. Refresh and try again."
    room = f" — max +{max_minutes}m" if max_minutes > 0 else ""
    return f"{station} is booked by another player from {clock12(next_at)}{room}"


@booking_extend_blueprint.route("/vendor/<int:vendor_id>/bookings/<int:booking_id>/extend", methods=["POST"])
@require_vendor_permission("booking.manage")
def extend_booking(vendor_id, booking_id):
    from controllers.booking_controller import new_booking
    from controllers.flex_booking_controller import build_quote, now_ist
    from services.desk_consoles import blocking_start, chain_ids

    data = request.get_json(silent=True) or {}
    try:
        minutes = int(data.get("minutes"))
    except (TypeError, ValueError):
        return _error(400, "invalid_minutes", "Choose how many minutes to add.")
    if minutes <= 0 or minutes > 12 * 60:
        return _error(400, "invalid_minutes", "Choose between 1 minute and 12 hours to add.")
    target = extension_target(vendor_id, booking_id)
    if not target:
        db.session.rollback()
        return _error(404, "not_found", "Booking not found for this cafe.")
    if target["book_status"] not in ("current", "upcoming"):
        db.session.rollback()
        return _error(409, "not_extendable", "Only a running or upcoming session can be extended.")
    if target["console"] <= 0:
        db.session.rollback()
        return _error(409, "no_station", "Start this session on a station before extending it.")
    station = db.session.execute(text("SELECT model_number FROM consoles WHERE id=:c"),
                                 {"c": target["console"]}).scalar() or f"Station {target['console']}"
    start = target["ends"]
    quote_body = {"gameId": target["game_id"], "startAt": ft.iso(start), "durationMinutes": minutes,
                  "extendsBookingId": int(booking_id), "players": 1,
                  **{k: data.get(k) for k in ("deskProfile", "deskRevision", "pricingGame") if data.get(k)}}
    try:
        quote = build_quote(vendor_id, quote_body)
        own = next((s for s in quote["stations"] if int(s["console_id"]) == target["console"]), None)
        if not own or not own.get("available"):
            skip = chain_ids(vendor_id, booking_id)
            next_at = blocking_start(vendor_id, target["console"], [(start, start + timedelta(minutes=minutes))], skip)
            room = int(own.get("max_minutes_available") or 0) if own else 0
            if next_at is not None:
                room = max(0, int((next_at - start).total_seconds() // 60))
            db.session.rollback()
            return _error(409, "station_booked", conflict_message(station, start, room, next_at),
                          station=station, console_id=target["console"], max_minutes=room,
                          next_booking_at=ft.iso(next_at) if next_at is not None else None, start_at=ft.iso(start))
    except FlexError as error:
        db.session.rollback()
        body = {"success": False, "code": error.code, "message": str(error)}
        body.update(error.details)
        return jsonify(body), error.status
    squad = carried_squad(vendor_id, booking_id, int(quote.get("players") or 1))
    db.session.rollback()  # the quote is read-only; newBooking takes its own locks

    from models.user import User
    from models.contactInfo import ContactInfo
    user = db.session.get(User, target["user_id"]) if target["user_id"] else None
    contact = ContactInfo.query.filter_by(parent_id=user.id, parent_type="user").first() if user else None
    payload = {
        "consoleType": target["game_name"],
        "name": (user.name if user else "") or "",
        "email": (contact.email if contact else "") or "",
        "phone": (contact.phone if contact else "") or "",
        "userId": target["user_id"],
        "bookingType": "direct",
        "bookingMode": "regular",
        "requireFullRange": True,
        "timingMode": "flex",
        "gameId": target["game_id"],
        "startAt": ft.iso(start),
        "durationMinutes": minutes,
        "extendsBookingId": int(booking_id),
        "flexConsoleIds": [target["console"]],
        "squadDetails": squad,
        "extraControllerQty": 0,
        "carriedControllerFare": float(quote.get("extension_controller_fare") or 0.0),
        **{k: data[k] for k in PASS_THROUGH if k in data},
    }
    if payload.get("deskProfile"):
        payload["deskConsoleIds"] = [target["console"]]
        payload["deskSubtotal"] = float(quote["price"]["base_amount"])
    result = new_booking(vendor_id=vendor_id, payload=payload)
    response, status = result if isinstance(result, tuple) else (result, result.status_code)
    body = response.get_json(silent=True) or {}
    if status == 400 and "booked by another player" in str(body.get("message", "")):
        # Lost a race with another booking after the quote.
        body.update(code="station_booked", station=station)
        return jsonify(body), 409
    if status != 200:
        return jsonify(body), status
    # newBooking numbers the named players 2, 3...; keep the positions and names of this session,
    # so a player nobody named yet stays the same player.
    from services.player_checkout import copy_leaves
    from services.session_players import copy_members
    for new_id in body.get("booking_ids") or []:
        copy_members(vendor_id, chain_ids(vendor_id, booking_id), int(booking_id), int(new_id))
        copy_leaves(int(booking_id), int(new_id))
    db.session.commit()
    body["extension"] = {
        "extends_booking_id": int(booking_id),
        "console_id": target["console"],
        "station": station,
        "minutes": minutes,
        "starts_at": ft.iso(start),
        "ends_at": ft.iso(start + timedelta(minutes=minutes)),
        "overtime_covered_minutes": max(0, int((now_ist() - start).total_seconds() // 60)),
        "price": quote["price"],
    }
    return jsonify(body), 200
