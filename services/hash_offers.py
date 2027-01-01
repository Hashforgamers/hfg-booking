"""Super admin > Offers: app offers Hash runs across cafes, and vouchers Hash gives to gamers.

A run is one offer saved at many cafes at once. Each cafe gets an ordinary row in
app_booking_offers, so prices, checkout and the cafe's own dashboard need nothing new, and
the cafe can still see and end it. The cafe earns the discounted price: Hash does not pay the
difference today (hfg-onboard's settlement uses the amount the gamer paid).
"""
import secrets
from datetime import datetime
from pathlib import Path

from sqlalchemy import text

from db.extensions import db
from services import app_offers
from services.admin_bookings import AdminBookingError, record
from utils.demo_mode import not_demo_sql

SQL_FILE = Path(__file__).resolve().parents[1] / "sql/20261229_hash_offers.sql"
CAFE_NAME = "COALESCE(NULLIF(trim(v.display_name), ''), v.cafe_name)"
MAX_CAFES, MAX_GAMERS, PAGE_SIZE = 500, 100, 25
CODE_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I


def _table(name):
    return db.session.execute(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": name}).scalar()


def _ensure_tables():
    if _table("hash_offer_run_cafes") and _table("hash_voucher_grants"):
        return
    if not _table("app_booking_offers"):
        raise AdminBookingError("App offers are not set up yet. Apply sql/20261226_app_booking_offers.sql.", 503, "not_ready")
    db.session.execute(text("SET LOCAL lock_timeout = '3s'"))
    db.session.execute(text(SQL_FILE.read_text()))
    db.session.commit()


def _now():
    return datetime.now(app_offers.IST).replace(tzinfo=None)


def _ids(value, limit, what):
    if (not isinstance(value, list) or not value or
            any(isinstance(i, bool) or not isinstance(i, int) or not 0 < i < 2**31 for i in value)):
        raise AdminBookingError(f"Choose at least one {what}.", 400, "invalid")
    ids = sorted(set(value))
    if len(ids) > limit:
        raise AdminBookingError(f"Choose up to {limit} {what}s at a time.", 400, "invalid")
    return ids


# ---------- app offers ----------

def cafes():
    """Active cafes with something to book: the ones an offer can run at."""
    active = ("""AND (SELECT lower(s.status) FROM vendor_statuses s WHERE s.vendor_id = v.id
                      ORDER BY s.updated_at DESC NULLS LAST, s.id DESC LIMIT 1) = 'active'""" if _table("vendor_statuses") else "")
    rows = db.session.execute(text(f"""
        SELECT v.id AS vendor_id, {CAFE_NAME} AS cafe_name, min(g.single_slot_price) AS from_price, count(*) AS devices
        FROM vendors v JOIN available_games g ON g.vendor_id = v.id
        WHERE {not_demo_sql("v.id")} {active} GROUP BY v.id ORDER BY lower({CAFE_NAME})
    """)).mappings().all()
    return [{**row, "from_price": float(row["from_price"] or 0)} for row in rows]


def _status(row, now):
    if row["ended_at"] is not None or row["ends_at"] <= now:
        return "ended"
    return "scheduled" if row["starts_at"] > now else "running"


def overview():
    """Hash's runs (newest first) and the offers cafes run themselves right now."""
    now = _now()
    if not _table("app_booking_offers"):
        return {"ready": False, "runs": [], "cafe_offers": [], "cafes": cafes()}
    ours = _table("hash_offer_run_cafes")
    runs = {}
    if ours:
        rows = db.session.execute(text(f"""
            SELECT r.id AS run_id, r.name, r.percent_off, r.starts_at, r.ends_at, r.created_by, r.created_at,
                   o.id AS offer_id, o.vendor_id, o.ended_at, {CAFE_NAME} AS cafe_name
            FROM (SELECT * FROM hash_offer_runs ORDER BY id DESC LIMIT 50) r
            JOIN hash_offer_run_cafes c ON c.run_id = r.id JOIN app_booking_offers o ON o.id = c.offer_id
            JOIN vendors v ON v.id = o.vendor_id ORDER BY r.id DESC, lower({CAFE_NAME})
        """)).mappings().all()
        for row in rows:
            run = runs.setdefault(row["run_id"], {
                "id": row["run_id"], "name": row["name"], "percent_off": row["percent_off"], "created_by": row["created_by"],
                "starts_at": row["starts_at"].isoformat(timespec="minutes"), "ends_at": row["ends_at"].isoformat(timespec="minutes"),
                "created_at": row["created_at"].isoformat(), "status": "ended", "cafes": []})
            status = _status(row, now)
            run["cafes"].append({"offer_id": row["offer_id"], "vendor_id": row["vendor_id"], "cafe_name": row["cafe_name"], "status": status})
            if status != "ended":
                run["status"] = status
    own = db.session.execute(text(f"""
        SELECT o.id AS offer_id, o.vendor_id, {CAFE_NAME} AS cafe_name, o.name, o.percent_off, o.starts_at, o.ends_at, o.ended_at
        FROM app_booking_offers o JOIN vendors v ON v.id = o.vendor_id
        WHERE o.ended_at IS NULL AND o.ends_at > :now AND {not_demo_sql("o.vendor_id")}
          {"AND NOT EXISTS (SELECT 1 FROM hash_offer_run_cafes c WHERE c.offer_id = o.id)" if ours else ""}
        ORDER BY o.starts_at, o.id LIMIT 200
    """), {"now": now}).mappings().all()
    return {"ready": True, "runs": list(runs.values()), "cafes": cafes(), "cafe_offers": [
        {"offer_id": o["offer_id"], "vendor_id": o["vendor_id"], "cafe_name": o["cafe_name"], "name": o["name"], "percent_off": o["percent_off"],
         "starts_at": o["starts_at"].isoformat(timespec="minutes"), "ends_at": o["ends_at"].isoformat(timespec="minutes"),
         "status": _status(o, now)} for o in own]}


def create_run(raw, actor):
    """Save one offer at every chosen cafe. Cafes that already have an offer in that time are skipped and reported."""
    try:
        values = app_offers.validate(raw)
    except app_offers.AppOfferError as error:
        raise AdminBookingError(str(error), 400, "invalid")
    chosen = _ids(raw.get("vendor_ids"), MAX_CAFES, "cafe")
    _ensure_tables()
    known = {c["vendor_id"]: c["cafe_name"] for c in cafes()}
    skipped = [{"vendor_id": v, "cafe_name": f"Cafe {v}", "reason": "Not an active cafe"} for v in chosen if v not in known]
    run_id = db.session.execute(text("""
        INSERT INTO hash_offer_runs(name, percent_off, starts_at, ends_at, created_by)
        VALUES(:name, :percent_off, :starts_at, :ends_at, :actor) RETURNING id
    """), {**values, "actor": actor}).scalar()
    created = 0
    for vendor_id in (v for v in chosen if v in known):  # ascending, so two runs lock cafes in the same order
        try:
            offer = app_offers.create(vendor_id, raw)
        except app_offers.AppOfferError as error:
            skipped.append({"vendor_id": vendor_id, "cafe_name": known[vendor_id], "reason": str(error)})
            continue
        db.session.execute(text("INSERT INTO hash_offer_run_cafes(offer_id, run_id) VALUES(:o, :r)"), {"o": offer["id"], "r": run_id})
        record(vendor_id, actor, "hash_admin.app_offer_created", {
            "offer_id": offer["id"], "name": offer["name"], "percent_off": offer["percent_off"],
            "starts_at": offer["starts_at"], "ends_at": offer["ends_at"]})
        created += 1
    if not created:
        raise AdminBookingError(f"No offer was created. {skipped[0]['cafe_name']}: {skipped[0]['reason']}", 409, "nothing_created")
    return {"run_id": run_id, "created": created, "skipped": skipped}


def end_run(run_id, actor, vendor_id=None):
    """End a run everywhere, or at one cafe. Bookings already held keep their price."""
    if not _table("hash_offer_run_cafes"):
        raise AdminBookingError("This offer was not found.", 404, "not_found")
    rows = db.session.execute(text("""
        UPDATE app_booking_offers o SET ended_at = now() FROM hash_offer_run_cafes c
        WHERE c.offer_id = o.id AND c.run_id = :r AND o.ended_at IS NULL AND o.ends_at > :now
          AND (CAST(:v AS integer) IS NULL OR o.vendor_id = :v) RETURNING o.id, o.vendor_id, o.name
    """), {"r": int(run_id), "now": _now(), "v": vendor_id}).mappings().all()
    if not rows:
        raise AdminBookingError("This offer has already ended.", 409, "already_ended")
    for row in rows:
        record(row["vendor_id"], actor, "hash_admin.app_offer_ended", {"offer_id": row["id"], "name": row["name"]})
    return len(rows)


# ---------- gamer vouchers ----------

def _like(search):
    return "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


CONTACT = "SELECT c.phone, c.email FROM contact_info c WHERE c.parent_type = 'user' AND c.parent_id = u.id ORDER BY c.id LIMIT 1"


def find_gamers(search):
    search = " ".join(str(search or "").split())[:80]
    if len(search) < 3:
        return []
    rows = db.session.execute(text(f"""
        SELECT u.id AS user_id, u.name, u.game_username, k.phone, k.email FROM users u LEFT JOIN LATERAL ({CONTACT}) k ON TRUE
        WHERE u.fid IS NOT NULL AND (u.name ILIKE :q OR u.game_username ILIKE :q OR k.phone ILIKE :q OR k.email ILIKE :q)
        ORDER BY u.id DESC LIMIT 20
    """), {"q": _like(search)}).mappings().all()
    return [dict(row) for row in rows]


def list_vouchers(search="", state="all", page=1):
    ours = _table("hash_voucher_grants")
    where, params = ["TRUE"], {}
    if state == "active":
        where.append("x.is_active")
    elif state == "used":
        where.append("NOT x.is_active")
    elif state == "hash":
        where.append("w.voucher_id IS NOT NULL" if ours else "FALSE")
    elif state != "all":
        raise AdminBookingError("Unknown voucher list.", 400, "invalid")
    search = " ".join(str(search or "").split())[:80]
    if search:
        where.append("(x.code ILIKE :q OR u.name ILIKE :q OR u.game_username ILIKE :q)")
        params["q"] = _like(search)
    grants = ("LEFT JOIN hash_voucher_grants w ON w.voucher_id = x.id" if ours else
              "LEFT JOIN (SELECT NULL::int AS voucher_id, NULL::text AS reason, NULL::text AS created_by) w ON FALSE")
    source = f"FROM vouchers x JOIN users u ON u.id = x.user_id {grants} WHERE " + " AND ".join(where)
    total = db.session.execute(text(f"SELECT count(*) {source}"), params).scalar()
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    rows = db.session.execute(text(f"""
        SELECT x.id, x.code, x.discount_percentage, x.is_active, x.created_at, u.id AS user_id, u.name AS gamer,
               w.reason, w.created_by, (SELECT max(l.redeemed_at) FROM voucher_redemption_logs l WHERE l.voucher_id = x.id) AS redeemed_at
        {source} ORDER BY x.id DESC LIMIT {PAGE_SIZE} OFFSET :off
    """), {**params, "off": (page - 1) * PAGE_SIZE}).mappings().all()
    counts = db.session.execute(text("""SELECT count(*) FILTER (WHERE is_active) AS active, count(*) AS total,
        (SELECT count(DISTINCT voucher_id) FROM voucher_redemption_logs) AS redeemed FROM vouchers""")).mappings().one()
    return {"vouchers": [{
        **row, "created_at": row["created_at"].isoformat() + "Z" if row["created_at"] else None,
        "redeemed_at": row["redeemed_at"].isoformat() + "Z" if row["redeemed_at"] else None,
        "source": "hash" if row["created_by"] else "referral",
        "state": "active" if row["is_active"] else "used" if row["redeemed_at"] else "cancelled",
    } for row in rows], "counts": dict(counts), "page": page, "pages": pages, "total": total, "per_page": PAGE_SIZE}


def give_vouchers(raw, actor):
    """One single-use voucher per gamer. The app lists it under their vouchers at checkout."""
    percent = raw.get("discount_percentage")
    if type(percent) is not int or not 1 <= percent <= 100:
        raise AdminBookingError("Discount must be a whole number from 1 to 100.", 400, "invalid")
    reason = " ".join(str(raw.get("reason") or "").split())
    if not 3 <= len(reason) <= 120:
        raise AdminBookingError("Say what the voucher is for (3 to 120 characters).", 400, "invalid")
    gamers = _ids(raw.get("user_ids"), MAX_GAMERS, "gamer")
    _ensure_tables()
    found = db.session.execute(text("SELECT id FROM users WHERE id = ANY(:ids) AND fid IS NOT NULL"), {"ids": gamers}).scalars().all()
    if len(found) != len(gamers):
        raise AdminBookingError("Some of these gamers have no Hash app account. Search for them again.", 400, "invalid")
    given = []
    for user_id in gamers:
        code = "HASH" + "".join(secrets.choice(CODE_LETTERS) for _ in range(8))
        voucher_id = db.session.execute(text("""
            INSERT INTO vouchers(code, user_id, discount_percentage, is_active, created_at)
            VALUES(:c, :u, :p, true, now() AT TIME ZONE 'UTC') RETURNING id
        """), {"c": code, "u": user_id, "p": percent}).scalar()
        db.session.execute(text("INSERT INTO hash_voucher_grants(voucher_id, reason, created_by) VALUES(:v, :r, :a)"),
                           {"v": voucher_id, "r": reason, "a": actor})
        given.append({"id": voucher_id, "code": code, "user_id": user_id})
    return given


def cancel_voucher(voucher_id):
    """Only vouchers Hash gave: a gamer paid referral points for the others."""
    done = _table("hash_voucher_grants") and db.session.execute(text("""
        UPDATE vouchers x SET is_active = false FROM hash_voucher_grants w
        WHERE w.voucher_id = x.id AND x.id = :v AND x.is_active RETURNING x.id
    """), {"v": int(voucher_id)}).scalar()
    if not done:
        raise AdminBookingError("Only an unused voucher given by Hash can be cancelled.", 409, "not_cancellable")
