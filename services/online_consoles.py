"""Which stations gamers can book in the Hash app and on hashforgamers.com.

A cafe may offer only some stations of a console type online, or none. The limit
counts what is booked online for the same time: with 4 of 10 PCs online, the
fifth online booking is refused while the front desk can still book the other 6.
No saved limit means every station, including ones added later.

A station that is out of service is a separate choice (hfg-dashboard
app/services/station_service.py). It cannot be booked anywhere.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import bindparam, text

from db.extensions import db
from services.app_offers import HELD_AT, booked_with_hash
from services.slot_capacity import booking_units

RELEASED = ("cancelled", "canceled", "rejected", "verification_failed", "discarded",
            "no_show", "expired", "failed", "refunded")


class OnlineConsoleError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def schema_ready():
    return db.session.execute(text("SELECT to_regclass('online_console_limits')")).scalar() is not None


def limits(vendor_id):
    """{game_id: most stations online}. Console types that offer all of them are left out."""
    if not schema_ready():
        return {}
    return {int(game): int(units) for game, units in db.session.execute(text(
        "SELECT available_game_id, max_units FROM online_console_limits WHERE vendor_id=:v"), {"v": int(vendor_id)})}


def held_online(slot_ids, days):
    """{(slot_id, 'YYYY-MM-DD'): units} booked or being paid for in the app and on the website."""
    from services.app_checkout import HOLD_GRACE_SECONDS, HOLD_SECONDS
    if not slot_ids or not days:
        return {}
    since = datetime.now(timezone.utc) - timedelta(seconds=HOLD_SECONDS + HOLD_GRACE_SECONDS)
    rows = db.session.execute(text("""
        SELECT slot_id, squad_details FROM bookings
        WHERE slot_id IN :slots AND CAST(squad_details AS jsonb)->>:mark IS NOT NULL
          AND left(CAST(squad_details AS jsonb)->>'booked_date', 10) IN :days
          AND lower(COALESCE(status, '')) NOT IN :released
          AND (lower(COALESCE(status, '')) <> 'pending_verified' OR created_at >= :since)
    """).bindparams(*(bindparam(name, expanding=True) for name in ("slots", "days", "released"))),
        {"slots": [int(s) for s in slot_ids], "days": [str(d)[:10] for d in days], "released": list(RELEASED),
         "mark": HELD_AT, "since": since}).all()
    held = {}
    for slot_id, details in rows:
        key = (int(slot_id), str(details["booked_date"])[:10])
        held[key] = held.get(key, 0) + booking_units(details)
    return held


def request_room(vendor_id, slots, days):
    """room(game_id, slot_id, day) -> stations this caller may still book, or None for no limit.

    slots: (slot_id, game_id) pairs. Only the app and the website are limited.
    """
    saved = limits(vendor_id) if booked_with_hash() else {}
    held = held_online({slot for slot, game in slots if int(game) in saved}, days) if saved else {}

    def room(game_id, slot_id, day):
        limit = saved.get(int(game_id))
        return None if limit is None else max(limit - held.get((int(slot_id), str(day)[:10]), 0), 0)
    return room


def has_room(vendor_id, game_id, slot_id, day, units, details):
    """False when an app or website booking would go over the cafe's limit.

    Call it while holding the dated slot row's lock, so two gamers cannot both take the last one.
    """
    if not (isinstance(details, dict) and details.get(HELD_AT)):
        return True
    limit = limits(vendor_id).get(int(game_id))
    return limit is None or held_online([slot_id], [day]).get((int(slot_id), str(day)[:10]), 0) + units <= limit


def stations(vendor_id):
    """[{game_id, console_id, name, out_of_service}] for every station of the cafe."""
    from services.live_slot_capacity import out_of_service_sql
    return [dict(row) for row in db.session.execute(text(f"""
        SELECT a.available_game_id AS game_id, c.id AS console_id, c.model_number AS name, {out_of_service_sql()} AS out_of_service
        FROM consoles c JOIN available_game_console a ON a.console_id=c.id
        JOIN available_games g ON g.id=a.available_game_id AND g.vendor_id=c.vendor_id
        WHERE c.vendor_id=:v ORDER BY a.available_game_id, c.console_number, c.id
    """), {"v": int(vendor_id)}).mappings()]


def online_menu(vendor_id, payload):
    """The console list as the app and website should show it: hidden types gone, counts lowered."""
    if not payload.get("games") or not booked_with_hash():
        return payload
    saved = limits(vendor_id)
    working, broken = {}, set()
    for row in stations(vendor_id):
        working[row["game_id"]] = working.get(row["game_id"], 0) + (not row["out_of_service"])
        if row["out_of_service"]:
            broken.add(row["game_id"])
    # Types with no change keep the numbers they always had.
    counts = {game: min(working.get(game, 0), saved.get(game, working.get(game, 0))) for game in set(saved) | broken}
    if not counts:
        return payload
    games = [{**g, "total_slots": min(g["total_slots"], counts.get(g["id"], g["total_slots"]))}
             for g in payload["games"] if counts.get(g["id"], 1) > 0]
    types = [{**t, "inventory_count": min(t["inventory_count"], counts.get(t["available_game_id"], t["inventory_count"]))}
             for t in payload.get("console_types", []) if counts.get(t["available_game_id"], 1) > 0]
    return {**payload, "games": games, "game_count": len(games), "console_types": types}


# ---------- what the dashboard manages ----------

def settings(vendor_id):
    from services.console_catalog_service import resolve_console_capabilities
    saved = limits(vendor_id)
    games = {}
    for game_id, name in db.session.execute(text(
            "SELECT id, game_name FROM available_games WHERE vendor_id=:v ORDER BY id"), {"v": int(vendor_id)}):
        title = resolve_console_capabilities(vendor_id, name).get("display_name") or name
        games[game_id] = {"game_id": game_id, "name": title, "online_limit": saved.get(game_id), "stations": []}
    for row in stations(vendor_id):
        games[row["game_id"]]["stations"].append(
            {"console_id": row["console_id"], "name": row["name"], "out_of_service": bool(row["out_of_service"])})
    return [game for game in games.values() if game["stations"]]


def save_limit(vendor_id, game_id, payload):
    """Set the limit; null, or as many as the cafe has, means all of them. The caller commits."""
    if not isinstance(payload, dict) or "online_limit" not in payload:
        raise OnlineConsoleError("Choose how many to offer online.")
    limit = payload["online_limit"]
    if limit is not None and (type(limit) is not int or limit < 0):
        raise OnlineConsoleError("Choose a whole number, 0 or more.")
    total = sum(1 for row in stations(vendor_id) if row["game_id"] == int(game_id))
    if not total:
        raise OnlineConsoleError("This console type is not at your cafe.", 404)
    if not schema_ready():
        raise OnlineConsoleError("Apply sql/20261229_online_console_limits.sql before changing this setting.", 503)
    keys = {"v": int(vendor_id), "g": int(game_id)}
    if limit is None or limit >= total:
        db.session.execute(text("DELETE FROM online_console_limits WHERE vendor_id=:v AND available_game_id=:g"), keys)
        return None
    db.session.execute(text("""INSERT INTO online_console_limits(vendor_id, available_game_id, max_units) VALUES(:v, :g, :n)
        ON CONFLICT (vendor_id, available_game_id) DO UPDATE SET max_units=excluded.max_units, updated_at=now()"""), {**keys, "n": limit})
    return limit
