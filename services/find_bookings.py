"""Front Desk > Find booking: one cafe's bookings by booking ID, player name or phone.

Read only. Every row says exactly what the super admin's list of the same cafe says
(services.admin_bookings), so state, station, time and payment labels never disagree.
"""
import re

from sqlalchemy import text

from db.extensions import db
from services.admin_bookings import _payload, _rows_cte, now_ist
from services.walkin_contact import is_placeholder_phone

LIMIT = 30
# Newest matches read before they are sorted by state; a common name can match years of visits.
CANDIDATES = 300
MIN_TEXT = 2
MIN_PHONE_DIGITS = 4
MAX_ID = 2 ** 31 - 1
_ID = re.compile(r"^#?\s*(?:BK\s*-?\s*)?#?\s*(\d+)$", re.IGNORECASE)
_PHONE = re.compile(r"^\+?[\d\s().-]+$")
_ORDER = {"live": 0, "upcoming": 1, "past": 2, "discarded": 3}


def parse_query(query):
    """{"id", "digits", "like"} of what the desk typed; each is None when it can't be that."""
    typed = " ".join(str(query or "").split())[:80]
    match = _ID.match(typed)
    booking_id = int(match.group(1)) if match else None
    digits = None
    if _PHONE.match(typed):
        digits = re.sub(r"\D", "", typed)
        # +91 98765 43210 and 098765 43210 are saved as 9876543210 too.
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        elif len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
    has_letter = any(c.isalpha() for c in typed)
    is_text = has_letter and booking_id is None and len(typed) >= MIN_TEXT
    escaped = typed.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return {
        "id": booking_id if booking_id and booking_id <= MAX_ID else None,
        "digits": digits if digits and len(digits) >= MIN_PHONE_DIGITS else None,
        "like": f"%{escaped}%" if is_text else None,
    }


def _matches(vendor_id, wanted):
    """Newest matching booking ids, the exact booking ID first."""
    has_desk = db.session.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"vendor_{vendor_id}_dashboard"}).scalar()
    tests, params = [], {"vendor": vendor_id, "id": wanted["id"] or 0, "limit": CANDIDATES}
    if wanted["id"]:
        tests.append("b.id=:id")
    if wanted["digits"]:
        params["digits"] = f"%{wanted['digits']}%"
        # Gamers saved without a phone carry a made-up one with random digits.
        tests += ["""b.user_id IN (SELECT c.parent_id FROM contact_info c WHERE c.parent_type='user'
                AND c.phone NOT LIKE 'nophone-%' AND regexp_replace(c.phone,'\\D','','g') LIKE :digits)""",
                  """b.id IN (SELECT m.booking_id FROM booking_squad_members m
                WHERE regexp_replace(m.phone_snapshot,'\\D','','g') LIKE :digits)"""]
    if wanted["like"]:
        params["like"] = wanted["like"]
        tests += ["b.user_id IN (SELECT u.id FROM users u WHERE u.name ILIKE :like)",
                  "b.id IN (SELECT t.booking_id FROM transactions t WHERE t.vendor_id=:vendor AND t.user_name ILIKE :like)",
                  "b.id IN (SELECT m.booking_id FROM booking_squad_members m WHERE m.name_snapshot ILIKE :like)"]
        if has_desk:
            tests.append(f"b.id IN (SELECT d.book_id FROM VENDOR_{vendor_id}_DASHBOARD d WHERE d.username ILIKE :like)")
    if not tests:
        return [], has_desk
    ids = db.session.execute(text(f"""SELECT b.id FROM bookings b JOIN available_games g ON g.id=b.game_id
        WHERE g.vendor_id=:vendor AND ({' OR '.join(tests)}) ORDER BY (b.id=:id) DESC,b.id DESC LIMIT :limit"""), params).scalars().all()
    return list(ids), has_desk


def _sort_key(row, booking_id):
    # Live, then the next to arrive, then the latest visits.
    stamp = row["starts"].timestamp() if row["starts"] else 0
    return (row["id"] != booking_id, _ORDER[row["view"]], stamp if row["view"] in ("live", "upcoming") else -stamp, -row["id"])


def find_bookings(vendor_id, query, now=None):
    vendor_id, now = int(vendor_id), now or now_ist()
    wanted = parse_query(query)
    ids, has_desk = _matches(vendor_id, wanted)
    if not ids:
        return {"bookings": [], "more": False}
    rows = [dict(r) for r in db.session.execute(
        text(f"{_rows_cte(vendor_id, only=True)} SELECT * FROM rows"), {"vendor": vendor_id, "now": now, "only": ids}).mappings()]
    rows.sort(key=lambda r: _sort_key(r, wanted["id"]))
    shown = rows[:LIMIT]
    shown_ids = [r["id"] for r in shown]
    # The floor shows the name the desk typed, which can differ from the Hash account's.
    names = dict(db.session.execute(text(f"SELECT book_id,username FROM VENDOR_{vendor_id}_DASHBOARD WHERE book_id=ANY(:ids)"),
                                    {"ids": shown_ids}).all()) if has_desk else {}
    friends = {}
    for m in db.session.execute(text("""SELECT booking_id,name_snapshot AS name,phone_snapshot AS phone FROM booking_squad_members
            WHERE booking_id=ANY(:ids) AND member_position>1 ORDER BY booking_id,member_position"""), {"ids": shown_ids}).mappings():
        if m["name"]:
            friends.setdefault(m["booking_id"], []).append({"name": m["name"], "phone": m["phone"] or None})
    out = []
    for row, full in zip(shown, _payload(shown, vendor_id, now)):
        customer = full["customer"]
        phone = customer["phone"]
        out.append({
            **{key: full[key] for key in ("booking_id", "view", "status", "status_label", "device", "stations", "station_ids", "date",
                                          "start_time", "end_time", "slot_id", "players", "source", "payment")},
            "customer": {"name": names.get(row["id"]) or customer["name"], "phone": None if is_placeholder_phone(phone) else phone},
            "friends": friends.get(row["id"], []),
            "user_id": row["user_id"], "game_id": row["game_id"],
            "squad_details": row["squad_details"] if isinstance(row["squad_details"], dict) else {},
        })
    return {"bookings": out, "more": len(rows) > LIMIT}
