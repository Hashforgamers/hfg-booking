"""Super admin > Bookings (all cafes, one cafe) and Refunds: list, change time or station, discard, mark refunds sent.

Called by hfg-onboard with the shared SUPER_ADMIN_API_KEY; the console's role checks and
its audit log live there. Nothing here is reachable with a cafe or gamer token.
"""
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import text

from controllers.whatsapp_payments import admin
from db.extensions import db
from services import admin_bookings as service
from services import admin_refunds, hash_offers
from services.admin_bookings import AdminBookingError

admin_bookings = Blueprint("admin_bookings", __name__)
BASE = "/admin/cafes/<int:vendor_id>/bookings"
REFUNDS = {"none", "refund", "credit"}
MAX_DISCARD = 24


@admin_bookings.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@admin_bookings.errorhandler(AdminBookingError)
def refused(error):
    db.session.rollback()
    return jsonify(success=False, code=error.code, message=str(error)), error.status


@admin_bookings.errorhandler(Exception)
def failed(error):
    db.session.rollback()
    if getattr(getattr(error, "orig", None), "pgcode", None) == "23514":  # desk_guard_assignment
        return jsonify(success=False, code="station_busy",
                       message="The booking's station is taken at that time. Pick another time or change the station first."), 409
    current_app.logger.exception("Admin booking request failed")
    return jsonify(success=False, code="failed", message="Could not complete this. Refresh the list to see the booking's current state."), 500


def _day(value):
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError:
        raise AdminBookingError("Choose a valid date.", 400, "invalid")


def _body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise AdminBookingError("Supply a JSON object.", 400, "invalid")
    return data, " ".join(str(data.get("actor") or "Hash admin").split())[:80]


def _start_change():
    """The default console catalog is seeded with its own commit on first use, which would end our
    transaction (and drop its locks) half way through a change. Do it before one starts."""
    from services.console_catalog_service import ensure_default_console_catalog_seed
    ensure_default_console_catalog_seed()


def _int(value, message):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise AdminBookingError(message, 400, "invalid")
    return value


def _line(value, low, high, message):
    value = " ".join(str(value or "").split())
    if not low <= len(value) <= high:
        raise AdminBookingError(message, 400, "invalid")
    return value


@admin_bookings.get("/admin/bookings")
@admin
def search_bookings():
    """Every cafe: ?date=2026-12-25 (today by default) or ?search=name, phone, email, booking ID or code."""
    day = request.args.get("date")
    return jsonify(success=True, **service.search_bookings(
        request.args.get("search"), _day(day) if day else None, request.args.get("state") or "all", request.args.get("page", 1, type=int) or 1))


@admin_bookings.get("/admin/booking-refunds")
@admin
def list_refunds():
    return jsonify(success=True, **admin_refunds.list_refunds(
        request.args.get("status") or "pending", request.args.get("holder") or "hash",
        request.args.get("search"), request.args.get("page", 1, type=int) or 1))


@admin_bookings.post("/admin/booking-refunds/<int:refund_id>/sent")
@admin
def refund_sent(refund_id):
    """{"reference": "UTR or Razorpay refund ID"} once the money has gone back."""
    data, actor = _body()
    admin_refunds.mark_sent(refund_id, _line(data.get("reference"), 4, 100, "Enter the refund's reference (4 to 100 characters)."), actor)
    db.session.commit()
    return jsonify(success=True)


@admin_bookings.post("/admin/booking-refunds/<int:refund_id>/reopen")
@admin
def refund_reopen(refund_id):
    data, actor = _body()
    admin_refunds.reopen(refund_id, _line(data.get("reason"), 3, 200, "Say why this refund is pending again."), actor)
    db.session.commit()
    return jsonify(success=True)


@admin_bookings.get("/admin/app-offers")
@admin
def app_offer_runs():
    return jsonify(success=True, **hash_offers.overview())


@admin_bookings.post("/admin/app-offers")
@admin
def create_app_offer_run():
    """{"vendor_ids": [1, 2], "name": "...", "percent_off": 30, "starts_at": "...", "ends_at": "..."} (India time)."""
    data, actor = _body()
    result = hash_offers.create_run(data, actor)
    db.session.commit()
    return jsonify(success=True, **result), 201


@admin_bookings.post("/admin/app-offers/<int:run_id>/end")
@admin
def end_app_offer_run(run_id):
    """{} ends it at every cafe, {"vendor_id": 1} at one."""
    data, actor = _body()
    vendor_id = _int(data["vendor_id"], "Choose a cafe.") if data.get("vendor_id") is not None else None
    ended = hash_offers.end_run(run_id, actor, vendor_id)
    db.session.commit()
    return jsonify(success=True, ended=ended)


@admin_bookings.get("/admin/vouchers")
@admin
def vouchers():
    return jsonify(success=True, **hash_offers.list_vouchers(
        request.args.get("search"), request.args.get("state") or "all", request.args.get("page", 1, type=int) or 1))


@admin_bookings.get("/admin/vouchers/gamers")
@admin
def voucher_gamers():
    return jsonify(success=True, gamers=hash_offers.find_gamers(request.args.get("search")))


@admin_bookings.post("/admin/vouchers")
@admin
def give_vouchers():
    """{"user_ids": [5], "discount_percentage": 20, "reason": "Sorry for the wait"}"""
    data, actor = _body()
    given = hash_offers.give_vouchers(data, actor)
    db.session.commit()
    return jsonify(success=True, vouchers=given), 201


@admin_bookings.post("/admin/vouchers/<int:voucher_id>/cancel")
@admin
def cancel_voucher(voucher_id):
    _body()
    hash_offers.cancel_voucher(voucher_id)
    db.session.commit()
    return jsonify(success=True)


@admin_bookings.get(BASE)
@admin
def list_bookings(vendor_id):
    day = request.args.get("date")
    result = service.list_bookings(vendor_id, request.args.get("view") or "upcoming", request.args.get("search"),
                                   _day(day) if day else None, request.args.get("page", 1, type=int) or 1)
    return jsonify(success=True, **result)


@admin_bookings.get(BASE + "/<int:booking_id>/options")
@admin
def options(vendor_id, booking_id):
    """Times on one day and stations this booking could change to."""
    now = service.now_ist()
    row = service.get_rows(vendor_id, [booking_id], now)[0]
    day = _day(request.args.get("date") or row["day"] or now.date())
    stations = [] if service._why_no_station_change(row) else service.station_options(vendor_id, row, now)
    slots = []
    if not service._why_no_time_change(row, now):
        from controllers.slot_controller import get_slots_on_game_id
        response = current_app.make_response(get_slots_on_game_id(vendor_id, row["game_id"], day.strftime("%Y%m%d")))
        if response.status_code != 200:
            current_app.logger.error("Slot grid failed vendor_id=%s: %s", vendor_id, response.get_data(as_text=True)[:500])
            raise AdminBookingError("Could not load this day's slots. Try again.", 502, "slots_failed")
        slots = service.slot_options(row, day, (response.get_json() or {}).get("slots") or [], now)
    return jsonify(success=True, date=day.isoformat(), slots=slots, stations=stations)


@admin_bookings.patch(BASE + "/<int:booking_id>")
@admin
def change(vendor_id, booking_id):
    """{"slot_id": 5, "date": "2026-12-24"} or {"console_id": 12}, one change per request."""
    data, actor = _body()
    if ("console_id" in data) == ("slot_id" in data):
        raise AdminBookingError("Change either the time or the station.", 400, "invalid")
    _start_change()
    now = service.now_ist()
    before = service.get_rows(vendor_id, [booking_id], now)[0]
    if "slot_id" in data:
        blocked = service._why_no_time_change(before, now)
        if blocked:
            raise AdminBookingError(blocked)
        from services.upcoming_slots import move_slot
        slot_id, day = _int(data["slot_id"], "Choose a time."), _day(data.get("date"))
        try:
            move_slot(db.session, vendor_id, booking_id, slot_id, day, now)
        except ValueError as error:
            raise AdminBookingError(str(error))
        reason, action = "slot_moved", "hash_admin.booking_time_changed"
    else:
        blocked = service._why_no_station_change(before)
        if blocked:
            raise AdminBookingError(blocked)
        from controllers.booking_move_controller import MoveError, move_booking
        try:
            move_booking(vendor_id, booking_id, _int(data["console_id"], "Choose a station."),
                         {"name": f"Hash support ({actor})", "role": "hash_admin"}, now)
        except MoveError as error:
            raise AdminBookingError(str(error), error.status, error.code)
        reason, action = "station_moved", "hash_admin.booking_station_changed"
    db.session.flush()
    after = service.get_payload(vendor_id, booking_id, now)
    service.record(vendor_id, actor, action, {
        "booking_id": booking_id, "from": {"starts": before["starts"], "console_id": before["console_id"]},
        "to": {"date": after["date"], "start_time": after["start_time"], "stations": after["stations"]}})
    db.session.commit()
    try:
        from utils.realtime import emit_vendor_event
        event = {"booking_id": booking_id, "bookingId": booking_id, "status": "confirmed", "reason": reason,
                 "slot_id": after["slot_id"], "date": after["date"]}
        if after["station_ids"]:
            event["console_id"] = after["station_ids"][0]
        emit_vendor_event(current_app.extensions.get("socketio"), "booking_updated", event, vendor_id)
    except Exception:
        current_app.logger.warning("Admin booking change event failed booking_id=%s", booking_id)
    return jsonify(success=True, booking=after)


@admin_bookings.post(BASE + "/discard")
@admin
def discard(vendor_id):
    """{"booking_ids": [1,2], "refund": "none"|"refund"|"credit", "reason": "..."}. All or nothing."""
    data, actor = _body()
    ids = data.get("booking_ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_DISCARD:
        raise AdminBookingError(f"Choose 1 to {MAX_DISCARD} bookings.", 400, "invalid")
    ids = list(dict.fromkeys(_int(i, "Choose the bookings to discard.") for i in ids))
    if data.get("refund") not in REFUNDS:
        raise AdminBookingError("Choose what happens to the payment.", 400, "invalid")
    reason = " ".join(str(data.get("reason") or "").split())[:200]
    if len(reason) < 3:
        raise AdminBookingError("Give a reason for discarding.", 400, "invalid")
    _start_change()
    # Same locks, same order, as cancel_bookings_with_refund, so the checks below still hold when it runs.
    db.session.execute(text("SELECT pg_advisory_xact_lock(220926,:v)"), {"v": vendor_id})
    db.session.execute(text("SELECT id FROM bookings WHERE id=ANY(:ids) ORDER BY id FOR UPDATE"), {"ids": ids})
    for row in service.get_rows(vendor_id, ids):
        blocked = service._why_no_discard(row)
        if blocked:
            raise AdminBookingError(f"Booking #{row['id']} was not discarded. {blocked}")
    from controllers.booking_controller import _invalidate_pay_at_cafe_vendor_cache, cancel_bookings_with_refund
    # Written first because the cancel commits; both land in that one transaction.
    service.record(vendor_id, actor, "hash_admin.booking_discarded", {"booking_ids": ids, "refund": data["refund"], "reason": reason})
    try:
        result = cancel_bookings_with_refund(
            ids, repayment_type=data["refund"], reason=reason, actor_scope="dashboard",
            actor={"source_channel": "dashboard", "staff_id": "hash-admin", "staff_name": f"Hash support ({actor})", "staff_role": "hash_admin"})
    except ValueError as error:
        if getattr(error, "code", None) == "shift_required":
            raise AdminBookingError("This was paid in cash and the cafe has no open cash shift. Refund to the Hash wallet, "
                                    "discard without a refund, or ask the cafe to open a shift.", 409, "shift_required")
        raise AdminBookingError(str(error))
    try:
        _invalidate_pay_at_cafe_vendor_cache(int(vendor_id))
    except Exception:
        current_app.logger.warning("Pay-at-cafe cache not cleared vendor_id=%s", vendor_id)
    return jsonify(success=True, discarded_ids=result["cancelled_ids"], refund_total=result["refund_total"],
                   pass_hours_restored=result["pass_hours_restored_total"], refund=data["refund"])
