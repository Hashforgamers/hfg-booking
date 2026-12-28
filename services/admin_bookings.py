"""Super admin view of one cafe's bookings: list, options for a change, and discard checks.

Read side of controllers/admin_bookings_controller.py. The changes themselves go through
the same functions the cafe's own dashboard uses (move_slot, move_booking,
cancel_bookings_with_refund), so slots, passes, wallets and refunds stay consistent.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import text

from db.extensions import db
from services import flex_timing as ft
from services.booking_details import payment_label, payment_state, source_label

VIEWS = ("upcoming", "live", "past", "discarded")
PAGE_SIZE = 25
LIVE = ("checked_in", "current", "started", "running", "in_progress")
GONE = ("cancelled", "canceled", "rejected", "discarded", "no_show", "verification_failed")
DISCARDABLE = ("confirmed", "pending_verified", "pending_acceptance")
UNPAID = ("pending", "unpaid", "due")
MAIN_TYPES = ("booking", "regular", "pay_at_cafe", "direct", "")
STATUS_LABELS = {
    "confirmed": "Confirmed", "pending_verified": "Payment pending", "pending_acceptance": "Waiting for cafe",
    "completed": "Completed", "cancelled": "Discarded", "canceled": "Discarded", "rejected": "Rejected",
    "discarded": "Discarded", "no_show": "No-show", "verification_failed": "Payment failed", "extra": "Overtime",
}


class AdminBookingError(Exception):
    def __init__(self, message, status=409, code="not_allowed"):
        super().__init__(message)
        self.status, self.code = status, code


def now_ist():
    return datetime.now(ft.IST).replace(tzinfo=None)


def _in(values):
    return ",".join(f"'{v}'" for v in values)


def _rows_cte(vendor_id, only=False):
    """One row per booking of the cafe, with the window the cafe's dashboard shows. only=True reads just the ids in :only."""
    vendor_id = int(vendor_id)
    has_dashboard = db.session.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"vendor_{vendor_id}_dashboard"}).scalar()
    desk = (f"LEFT JOIN LATERAL (SELECT date,start_time,end_time,console_id,book_status FROM VENDOR_{vendor_id}_DASHBOARD "
            "WHERE book_id=b.id LIMIT 1) d ON true") if has_dashboard else (
            "LEFT JOIN (SELECT NULL::date AS date,NULL::time AS start_time,NULL::time AS end_time,"
            "NULL::integer AS console_id,NULL::text AS book_status) d ON true")
    # to_jsonb: timing_mode only exists once the flex migration has run.
    return f"""WITH base AS (
        SELECT b.id,b.user_id,b.game_id,b.slot_id,b.access_code_id,lower(COALESCE(b.status,'')) AS status,
            b.created_at,b.squad_details,to_jsonb(b)->>'timing_mode' AS timing_mode,g.game_name,
            d.console_id,lower(COALESCE(d.book_status,'')) AS desk_status,
            COALESCE(d.date,(SELECT MIN(t.booked_date) FROM transactions t WHERE t.booking_id=b.id)) AS day,
            COALESCE(d.start_time,s.start_time,b.custom_start_time) AS start_time,
            COALESCE(d.end_time,s.end_time,b.custom_end_time) AS end_time
        FROM bookings b JOIN available_games g ON g.id=b.game_id AND g.vendor_id=:vendor
        LEFT JOIN slots s ON s.id=b.slot_id {desk}{" WHERE b.id=ANY(:only)" if only else ""}
      ), timed AS (
        SELECT base.*,day+start_time AS starts,
            day+end_time+CASE WHEN end_time<=start_time THEN interval '1 day' ELSE interval '0' END AS ends FROM base
      ), rows AS (
        SELECT timed.*,CASE
            WHEN status IN ({_in(GONE)}) THEN 'discarded'
            WHEN status='completed' OR desk_status='completed' THEN 'past'
            WHEN desk_status='current' OR status IN ({_in(LIVE)}) THEN 'live'
            WHEN desk_status IN ('cancelled','discarded') THEN 'discarded'
            WHEN status='extra' OR ends IS NULL OR ends<=:now THEN 'past'
            ELSE 'upcoming' END AS view FROM timed)"""


def _transactions(vendor_id, booking_ids):
    out = {bid: [] for bid in booking_ids}
    for row in db.session.execute(text("""SELECT id,booking_id,amount,total_with_tax,settlement_status,payment_use_case,
            mode_of_payment,booking_type,reference_id,source_channel,initiated_by_staff_name,initiated_by_staff_role,user_name,created_at
        FROM transactions WHERE booking_id=ANY(:ids) AND vendor_id=:v ORDER BY id"""),
            {"ids": list(booking_ids), "v": int(vendor_id)}).mappings():
        out[row["booking_id"]].append(dict(row))
    return out


def refundable(txs):
    """What a discard could give back: the same payment cancel_bookings_with_refund refunds."""
    main = next((t for t in txs if str(t["booking_type"] or "").strip().lower() in MAIN_TYPES), txs[0] if txs else None)
    if not main:
        return 0.0
    if str(main["mode_of_payment"] or "").lower() == "cafe_wallet":
        return round(sum(max(float(t["amount"] or 0), 0) for t in txs
                         if t["mode_of_payment"] == "cafe_wallet" and t["settlement_status"] == "paid"), 2)
    if str(main["settlement_status"] or "").strip().lower() in UNPAID:
        return 0.0
    # A payment split between cash, UPI and card (or between players) is one row per part.
    from services.desk_payments import split_rows
    rows = [SimpleNamespace(**t) for t in txs]
    main = next(r for r in rows if r.id == main["id"])
    return round(sum(max(float(r.amount or 0), 0) for r in split_rows(rows, main)), 2)


def payment(txs):
    """Payment label as the cafe's booking details show it, plus what was given back."""
    first = txs[0] if txs else {}
    out = {**payment_state(txs), "method": first.get("payment_use_case") or first.get("mode_of_payment"),
           "method_label": payment_label(first.get("payment_use_case"), first.get("mode_of_payment"))}
    back = [t for t in txs if float(t["amount"] or 0) < 0 and t["booking_type"] in ("refund", "credit", "no_show_refund")]
    if back:
        total = -sum(float(t["amount"]) for t in back)
        waiting = any(str(t["settlement_status"] or "").lower() in UNPAID for t in back)
        out.update(status="refund_pending" if waiting else "refunded",
                   label=f"Refund of ₹{total:,.0f} pending" if waiting else
                   f"₹{total:,.0f} to Hash wallet" if back[-1]["booking_type"] == "credit" else f"Refunded ₹{total:,.0f}")
    return out


def _why_no_discard(row):
    if row["view"] == "live":
        return "The session is running. Ask the cafe to end it first."
    if row["view"] == "discarded":
        return "Already discarded."
    if row["status"] not in DISCARDABLE or row["desk_status"] == "completed":
        return "This session is finished."
    if row["slot_id"] is None:
        return "This booking has no time slot, so it can only be changed from the cafe's dashboard."
    return None


def _why_no_time_change(row, now):
    if row["view"] != "upcoming" or row["status"] != "confirmed" or row["starts"] is None or row["starts"] <= now:
        return "Only a confirmed booking that has not started can change time."
    if row["timing_mode"] == "flex" or row["slot_id"] is None:
        return "This booking has a custom start time. Discard it and book again to change the time."
    if row["desk_status"] != "upcoming":
        return "The cafe's dashboard does not list this booking as upcoming, so its time can't change."
    return None


def _why_no_station_change(row):
    if row["view"] != "upcoming" or row["desk_status"] != "upcoming" or row["status"] != "confirmed":
        return "Only a confirmed booking that has not started can change station."
    details = row["squad_details"] if isinstance(row["squad_details"], dict) else {}
    if details.get("enabled") and int(details.get("player_count") or 1) > 1:
        return "A squad booking holds several stations. The cafe picks them at check-in."
    return None


def _payload(rows, vendor_id, now):
    ids = [r["id"] for r in rows]
    if not ids:
        return []
    txs = _transactions(vendor_id, ids)
    people = {r["id"]: r for r in db.session.execute(text("""SELECT DISTINCT ON (u.id) u.id,u.name,c.phone,c.email FROM users u
        LEFT JOIN contact_info c ON c.parent_id=u.id AND c.parent_type='user' WHERE u.id=ANY(:ids) ORDER BY u.id,c.id"""),
        {"ids": [r["user_id"] for r in rows if r["user_id"]]}).mappings()}
    stations = dict(db.session.execute(text("SELECT id,model_number FROM consoles WHERE vendor_id=:v"), {"v": int(vendor_id)}).all())
    out = []
    for r in rows:
        mine = txs[r["id"]]
        first = mine[0] if mine else {}
        person = people.get(r["user_id"]) or {}
        details = r["squad_details"] if isinstance(r["squad_details"], dict) else {}
        held = [int(x) for x in details.get("assigned_console_ids") or [] if str(x).isdigit() and int(x) > 0]
        if not held and r["console_id"] and r["console_id"] > 0:
            held = [r["console_id"]]
        no_discard, no_time, no_station = _why_no_discard(r), _why_no_time_change(r, now), _why_no_station_change(r)
        out.append({
            "booking_id": r["id"], "view": r["view"], "status": r["status"],
            "status_label": "Playing now" if r["view"] == "live" else "Completed" if r["desk_status"] == "completed" and r["view"] == "past"
                else "Not checked in" if r["view"] == "past" and r["status"] == "confirmed"
                else STATUS_LABELS.get(r["status"], r["status"].replace("_", " ").capitalize() or "Unknown"),
            "customer": {"name": person.get("name") or first.get("user_name") or "Unknown", "phone": person.get("phone"), "email": person.get("email")},
            "device": r["game_name"], "stations": [stations.get(c) or f"Station {c}" for c in held], "station_ids": held,
            "date": r["day"].isoformat() if r["day"] else None,
            "start_time": r["start_time"].strftime("%H:%M") if r["start_time"] else None,
            "end_time": r["end_time"].strftime("%H:%M") if r["end_time"] else None,
            "slot_id": r["slot_id"], "players": int(details.get("player_count") or 1),
            "source": source_label(first.get("source_channel"), first.get("payment_use_case")),
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            "payment": payment(mine),
            "refundable": refundable(mine) if not no_discard else 0.0,
            "session_booking_ids": r.get("session_ids") or [r["id"]],
            "can_discard": not no_discard, "discard_block": no_discard,
            "can_change_time": not no_time, "time_block": no_time,
            "can_change_station": not no_station, "station_block": no_station,
        })
    return out


# Slots booked together (one checkout) that can still be discarded, offered as one choice.
SESSION_IDS = f"""(SELECT array_agg(o.id ORDER BY o.starts,o.id) FROM rows o WHERE o.access_code_id=r.access_code_id
    AND o.user_id=r.user_id AND o.game_id=r.game_id AND o.day=r.day AND o.view IN ('upcoming','past') AND o.desk_status<>'completed'
    AND o.slot_id IS NOT NULL AND o.status IN ({_in(DISCARDABLE)})) AS session_ids"""


def list_bookings(vendor_id, view="upcoming", search="", day=None, page=1, now=None):
    if view not in VIEWS:
        raise AdminBookingError("Unknown booking list.", 400, "invalid")
    now = now or now_ist()
    cte = _rows_cte(vendor_id)
    params = {"vendor": int(vendor_id), "now": now}
    where = []
    if day:
        where.append("r.day=:day"); params["day"] = day
    search = str(search or "").strip().lstrip("#")[:80]
    if search:
        params["like"] = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        params["exact"] = search
        where.append("""(r.id::text=:exact
            OR EXISTS (SELECT 1 FROM users u WHERE u.id=r.user_id AND u.name ILIKE :like)
            OR EXISTS (SELECT 1 FROM contact_info c WHERE c.parent_id=r.user_id AND c.parent_type='user' AND (c.phone ILIKE :like OR c.email ILIKE :like))
            OR EXISTS (SELECT 1 FROM access_booking_codes a WHERE a.id=r.access_code_id AND upper(a.access_code)=upper(:exact)))""")
    clause = " AND ".join(where) or "true"
    counts = {v: 0 for v in VIEWS}
    counts.update(dict(db.session.execute(text(f"{cte} SELECT r.view,count(*) FROM rows r WHERE {clause} GROUP BY r.view"), params).all()))
    total = counts[view]
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    order = "r.starts,r.id" if view in ("upcoming", "live") else "r.starts DESC NULLS LAST,r.id DESC"
    rows = db.session.execute(text(f"""{cte} SELECT r.*,{SESSION_IDS} FROM rows r WHERE {clause} AND r.view=:view
        ORDER BY {order} LIMIT {PAGE_SIZE} OFFSET :off"""), {**params, "view": view, "off": (page - 1) * PAGE_SIZE}).mappings().all()
    return {"bookings": _payload([dict(r) for r in rows], vendor_id, now), "counts": counts,
            "view": view, "page": page, "pages": pages, "total": total}


def search_bookings(search="", day=None, state="all", page=1, now=None):
    """Bookings of every cafe, newest first: for one day, or matching a player, phone, email, ID or code.

    Each row is then read through its own cafe, so it says exactly what the cafe's list says.
    """
    from utils.demo_mode import not_demo_sql
    if state not in ("all", "active", "discarded"):
        raise AdminBookingError("Unknown booking list.", 400, "invalid")
    now = now or now_ist()
    search = str(search or "").strip().lstrip("#")[:80]
    params, where = {}, [not_demo_sql("g.vendor_id")]
    if search:
        params.update(like="%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%", exact=search)
        where.append("""(b.id::text=:exact
            OR b.user_id IN (SELECT u.id FROM users u WHERE u.name ILIKE :like UNION SELECT c.parent_id FROM contact_info c
                WHERE c.parent_type='user' AND (c.phone ILIKE :like OR c.email ILIKE :like))
            OR b.access_code_id IN (SELECT a.id FROM access_booking_codes a WHERE upper(a.access_code)=upper(:exact)))""")
    elif not day:
        day = now.date()
    if day:
        params.update(day=day, iso=day.isoformat())
        where.append("""(b.id IN (SELECT t.booking_id FROM transactions t WHERE t.booked_date=:day)
            OR CAST(b.squad_details AS jsonb)->>'booked_date'=:iso)""")
    if state != "all":
        where.append(f"lower(COALESCE(b.status,'')) {'IN' if state == 'discarded' else 'NOT IN'} ({_in(GONE)})")
    source = "FROM bookings b JOIN available_games g ON g.id=b.game_id JOIN vendors v ON v.id=g.vendor_id WHERE " + " AND ".join(where)
    total = db.session.execute(text(f"SELECT count(*) {source}"), params).scalar()
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    hits = db.session.execute(text(f"""SELECT b.id,g.vendor_id,COALESCE(NULLIF(trim(v.display_name),''),v.cafe_name) AS cafe_name {source}
        ORDER BY {'b.id::text=:exact DESC,' if search else ''}b.id DESC LIMIT {PAGE_SIZE} OFFSET :off"""), {**params, "off": (page - 1) * PAGE_SIZE}).mappings().all()
    by_cafe = {}
    for hit in hits:
        by_cafe.setdefault((hit["vendor_id"], hit["cafe_name"]), []).append(hit["id"])
    found = {}
    for (vendor_id, cafe_name), ids in by_cafe.items():
        for row in _payload(get_rows(vendor_id, ids, now), vendor_id, now):
            found[row["booking_id"]] = {**row, "vendor_id": vendor_id, "cafe_name": cafe_name}
    return {"bookings": [found[hit["id"]] for hit in hits], "page": page, "pages": pages, "total": total,
            "per_page": PAGE_SIZE, "date": day.isoformat() if day else None}


def get_rows(vendor_id, booking_ids, now=None):
    """The given bookings, all of them the cafe's, or 404."""
    now = now or now_ist()
    rows = [dict(r) for r in db.session.execute(text(f"{_rows_cte(vendor_id)} SELECT r.*,{SESSION_IDS} FROM rows r WHERE r.id=ANY(:ids) ORDER BY r.starts,r.id"),
                                                {"vendor": int(vendor_id), "now": now, "ids": list(booking_ids)}).mappings()]
    if len(rows) != len(set(booking_ids)):
        raise AdminBookingError("Booking not found for this cafe. Refresh the list.", 404, "not_found")
    return rows


def get_payload(vendor_id, booking_id, now=None):
    now = now or now_ist()
    return _payload(get_rows(vendor_id, [booking_id], now), vendor_id, now)[0]


def station_options(vendor_id, row, now):
    from services import flex_booking
    consoles = flex_booking.game_consoles(vendor_id, row["game_id"])
    busy = flex_booking.console_busy(vendor_id, [c["id"] for c in consoles], row["starts"], row["ends"], now, [row["id"]])
    return [{"console_id": c["id"], "name": c["name"] or f"Station {c['id']}",
             "free": not any(ft.overlaps(row["starts"], row["ends"], a, b) for a, b in busy.get(c["id"], []))} for c in consoles]


def slot_options(row, day, slots, now):
    """Future slots of the same length on that day, from the slot grid the dashboard uses."""
    from services.slot_capacity import booking_units
    units = booking_units(row["squad_details"])

    def minutes(start, end):
        return ((end - start).total_seconds() // 60) % 1440
    length = minutes(row["starts"], row["ends"])
    out = []
    for slot in slots:
        start = datetime.combine(day, datetime.strptime(slot["start_time"], "%H:%M:%S").time())
        end = datetime.combine(day, datetime.strptime(slot["end_time"], "%H:%M:%S").time())
        if start <= now or minutes(start, end) != length:
            continue
        current = start == row["starts"]
        out.append({"slot_id": int(slot["slot_id"]), "start_time": start.strftime("%H:%M"), "end_time": end.strftime("%H:%M"),
                    "free": int(slot.get("available_slot") or 0) if slot.get("is_available") else 0,
                    "current": current, "available": bool(not current and slot.get("is_available") and int(slot.get("available_slot") or 0) >= units)})
    return out


def record(vendor_id, actor, action, details):
    """Show the change in the cafe's own activity log too. Caller commits."""
    import json
    if not db.session.execute(text("SELECT to_regclass('cafe_activity_audit') IS NOT NULL")).scalar():
        return
    db.session.execute(text("""INSERT INTO cafe_activity_audit(vendor_id,actor_id,actor_name,action,details,created_at)
        VALUES(:v,'hash-admin',:n,:a,CAST(:d AS json),now() AT TIME ZONE 'UTC')"""),
        {"v": int(vendor_id), "n": f"Hash support ({actor})"[:120], "a": action, "d": json.dumps(details, default=str)})
