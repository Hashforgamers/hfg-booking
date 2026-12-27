"""Gamers > combine: put one gamer's repeated records at a cafe into the record staff keep.

Only a record known by name alone can be folded away: no phone or email, and no credit, wallet,
pass, membership, kid account or staff link. So no balance ever moves. Its bookings, payments and
squad places at this cafe change to the kept gamer; amounts, dates and the name on each bill stay.
The empty record is not deleted. ``cafe_activity_audit`` keeps who did it and every row that moved,
which is what undo reads.

Nothing here commits.
"""
import json
from datetime import datetime

from sqlalchemy import text

from db.extensions import db
from services.desk_payments import _lock, _table
from services.walkin_contact import is_placeholder_email, is_placeholder_phone

COMBINED, UNDONE = "gamer.combined", "gamer.combine_undone"
MAX_REPEATS = 20

# A row in one of these means the record is more than a name, and what to tell staff.
KEEPS_OWN = (
    ("monthly_credit_accounts", "vendor_id=:v", "has a gamer credit account"),
    ("cafe_member_profiles", "vendor_id=:v", "has saved member details"),
    ("gamer_memberships", "vendor_id=:v", "has a membership"),
    ("cafe_managed_accounts", "vendor_id=:v", "is a kid account"),
    ("staff_family_members", "vendor_id=:v", "is saved as staff family"),
    ("staff_family_accounts", "vendor_id=:v", "is linked to a team member"),
    ("cafe_wallets", "vendor_id=:v AND (balance>0 OR reserved>0)", "has money in the cafe wallet"),
    ("time_wallet_accounts", "vendor_id=:v AND (balance_minutes>0 OR balance_amount>0)", "has play time saved"),
    ("hash_wallets", "balance>0", "has money in the Hash wallet"),
    ("user_passes", "true", "has a pass"),
)


class CombineError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _ids(sql, **params):
    return [int(row[0]) for row in db.session.execute(text(sql), params)]


def _gamers(vendor_id, user_ids):
    """The people in ``user_ids`` who have played or are saved at this cafe, locked for this change."""
    saved = "OR EXISTS (SELECT 1 FROM cafe_member_profiles p WHERE p.vendor_id=:v AND p.user_id=u.id)" if _table("cafe_member_profiles") else ""
    rows = db.session.execute(text(f"""SELECT u.id, u.name FROM users u WHERE u.id = ANY(:ids) AND (
        EXISTS (SELECT 1 FROM transactions t WHERE t.vendor_id=:v AND t.user_id=u.id)
        OR EXISTS (SELECT 1 FROM booking_squad_members m JOIN transactions t ON t.booking_id=m.booking_id
            WHERE t.vendor_id=:v AND m.member_user_id=u.id) {saved})
        ORDER BY u.id FOR UPDATE OF u"""), {"v": vendor_id, "ids": user_ids}).mappings().all()
    return {int(row["id"]): row["name"] for row in rows}


def _check_name_only(vendor_id, user_id, name):
    who = f"{name} (#{user_id})"
    contacts = db.session.execute(text("SELECT phone, email FROM contact_info WHERE parent_type='user' AND parent_id=:u"),
                                  {"u": user_id}).all()
    if any(not is_placeholder_phone(phone) or not is_placeholder_email(email) for phone, email in contacts):
        raise CombineError(f"{who} has a phone or email saved. Keep that record and combine the others into it.", 409)
    for table, where, reason in KEEPS_OWN:
        if _table(table) and db.session.execute(text(f"SELECT 1 FROM {table} WHERE user_id=:u AND {where} LIMIT 1"),
                                                {"u": user_id, "v": vendor_id}).first():
            raise CombineError(f"{who} {reason}, so it can't be combined into another record. Keep this one instead.", 409)
    desk = f"vendor_{vendor_id}_dashboard"
    playing = _table(desk) and db.session.execute(text(
        f"SELECT 1 FROM {desk} WHERE user_id=:u AND book_status='current' LIMIT 1"), {"u": user_id}).first()
    if not playing and _table("cafe_play_sessions"):
        playing = db.session.execute(text("""SELECT 1 FROM cafe_play_sessions WHERE vendor_id=:v AND user_id=:u
            AND console_claim IS NOT NULL LIMIT 1"""), {"v": vendor_id, "u": user_id}).first()
    if playing:
        raise CombineError(f"{who} is playing now. End the session first, then combine.", 409)


def _set_user(vendor_id, moved, old, new):
    """Give the rows in ``moved`` that are still ``old``'s to ``new``."""
    for table, column in (("transactions", "user_id"), ("bookings", "user_id"),
                          ("booking_squad_members", "member_user_id"), ("desk_meal_sales", "user_id")):
        if moved.get(table):
            db.session.execute(text(f"UPDATE {table} SET {column}=:new WHERE id = ANY(:ids) AND {column}=:old"),
                               {"new": new, "old": old, "ids": moved[table]})
    desk = f"vendor_{vendor_id}_dashboard"
    if moved.get("desk_bookings") and _table(desk):
        db.session.execute(text(f"UPDATE {desk} SET user_id=:new WHERE book_id = ANY(:ids) AND user_id=:old"),
                           {"new": new, "old": old, "ids": moved["desk_bookings"]})


def _rows_of(vendor_id, user_id):
    """Ids of everything this gamer has at this cafe, and nothing from another cafe."""
    at = {"v": vendor_id, "u": user_id}
    here = "SELECT id FROM available_games WHERE vendor_id=:v"
    desk = f"vendor_{vendor_id}_dashboard"
    return {
        "transactions": _ids("SELECT id FROM transactions WHERE vendor_id=:v AND user_id=:u ORDER BY id", **at),
        "bookings": _ids(f"SELECT id FROM bookings WHERE user_id=:u AND game_id IN ({here}) ORDER BY id", **at),
        "booking_squad_members": _ids(f"""SELECT m.id FROM booking_squad_members m JOIN bookings b ON b.id=m.booking_id
            WHERE m.member_user_id=:u AND b.game_id IN ({here}) ORDER BY m.id""", **at),
        "desk_meal_sales": _ids("SELECT id FROM desk_meal_sales WHERE vendor_id=:v AND user_id=:u ORDER BY id", **at)
        if _table("desk_meal_sales") else [],
        "desk_bookings": _ids(f"SELECT DISTINCT book_id FROM {desk} WHERE user_id=:u AND book_id IS NOT NULL", u=user_id)
        if _table(desk) else [],
    }


def _log(vendor_id, actor, action, details):
    return int(db.session.execute(text("""INSERT INTO cafe_activity_audit(vendor_id, actor_id, actor_name, action, details, created_at)
        VALUES (:v, :aid, :an, :a, CAST(:d AS json), :now) RETURNING id"""), {
        "v": vendor_id, "aid": str(actor["staff_id"])[:80], "an": str(actor["staff_name"])[:120], "a": action,
        "now": datetime.utcnow(), "d": json.dumps(details)}).scalar())


def _need_log():
    if not _table("cafe_activity_audit"):
        raise CombineError("Combining needs the cafe activity log. Ask Hash support to set it up.", 503)


def combine(vendor_id, keep_id, repeat_ids, actor):
    vendor_id = int(vendor_id)
    if any(isinstance(i, bool) or not isinstance(i, int) or not 0 < i < 2**31 for i in [keep_id, *repeat_ids]):
        raise CombineError("Choose the gamers to combine.")
    repeats = sorted(set(repeat_ids) - {keep_id})
    if not repeats:
        raise CombineError("Choose at least two gamers to combine.")
    if len(repeats) > MAX_REPEATS:
        raise CombineError(f"Combine at most {MAX_REPEATS} records at a time.")
    _need_log()
    _lock(vendor_id)
    names = _gamers(vendor_id, [keep_id, *repeats])
    if len(names) != len(repeats) + 1:
        raise CombineError("One of these gamers is no longer in your list. Refresh and try again.", 404)
    for user_id in repeats:
        _check_name_only(vendor_id, user_id, names[user_id])
    parts = []
    for user_id in repeats:
        moved = _rows_of(vendor_id, user_id)
        _set_user(vendor_id, moved, user_id, keep_id)
        parts.append({"user_id": user_id, "name": names[user_id], "moved": moved})
    combine_id = _log(vendor_id, actor, COMBINED, {"keep_id": keep_id, "keep_name": names[keep_id], "repeats": parts})
    db.session.expire_all()
    return {"combine_id": combine_id, "gamer": {"id": keep_id, "name": names[keep_id]}, "combined": len(repeats),
            "bookings": sum(len(part["moved"]["bookings"]) for part in parts)}


def undo(vendor_id, combine_id, actor):
    """Give every moved row back. Rows changed to someone else since then are left alone."""
    vendor_id = int(vendor_id)
    _need_log()
    _lock(vendor_id)
    record = db.session.execute(text("SELECT details FROM cafe_activity_audit WHERE id=:i AND vendor_id=:v AND action=:a"),
                                {"i": combine_id, "v": vendor_id, "a": COMBINED}).scalar()
    if not record:
        raise CombineError("This change was not found.", 404)
    if db.session.execute(text("""SELECT 1 FROM cafe_activity_audit WHERE vendor_id=:v AND action=:a
            AND details->>'combine_id'=:i LIMIT 1"""), {"v": vendor_id, "a": UNDONE, "i": str(combine_id)}).first():
        raise CombineError("This was already undone.", 409)
    for part in record["repeats"]:
        _set_user(vendor_id, part["moved"], record["keep_id"], part["user_id"])
    _log(vendor_id, actor, UNDONE, {"combine_id": combine_id, "keep_id": record["keep_id"],
                                    "user_ids": [part["user_id"] for part in record["repeats"]]})
    db.session.expire_all()
    return {"restored": len(record["repeats"]),
            "user_ids": [record["keep_id"], *(part["user_id"] for part in record["repeats"])]}
