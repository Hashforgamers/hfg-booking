"""App offers: a percentage off gaming slots booked with Hash, in the mobile app or on hashforgamers.com.

Console pricing offers lower the price on every channel. These never change desk,
walk-in or kiosk prices, and cover every device of the cafe, rate-card devices included. A slot gets the
offer when all of it is played inside the offer's window (India time), the same
rule as services.pricing_math.effective_price.

A booking keeps the offers that were live when it was held, so ending an offer
never changes the price of a checkout that is already being paid.
"""
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal
from types import SimpleNamespace

from flask import has_request_context, request
from sqlalchemy import text

from db.extensions import db

HELD_AT = "app_held_at"   # key in bookings.squad_details: when the app or website held the slot (UTC)
IST = timezone(timedelta(hours=5, minutes=30))
_table_ready = False


class AppOfferError(ValueError):
    pass


def booked_with_hash():
    """True for the mobile app and for hashforgamers.com.

    The website's server sends X-HFG-Channel: web. The dashboard and kiosk name
    themselves in X-Client-Source and other browsers send Origin; the app sends none of these.
    """
    if not has_request_context():
        return False
    if (request.headers.get("X-Client-Source") or "").strip().lower() not in ("", "app"):
        return False
    channel = (request.headers.get("X-HFG-Channel") or "").strip().lower()
    return channel == "web" if channel else not request.headers.get("Origin")


def _ready():
    """False until sql/20261226_app_booking_offers.sql is applied, so prices keep working before it."""
    global _table_ready
    if not _table_ready:
        _table_ready = db.session.execute(text("SELECT to_regclass('app_booking_offers')")).scalar() is not None
    return _table_ready


def live_offers(vendor_id, at=None):
    """Offers a gamer could use at this moment (now by default), whatever day they play."""
    if vendor_id is None or not _ready():
        return []
    rows = db.session.execute(text("""
        SELECT id, name, percent_off, starts_at, ends_at FROM app_booking_offers
        WHERE vendor_id=:v AND created_at <= :at AND (ended_at IS NULL OR ended_at > :at)
        ORDER BY starts_at, id
    """), {"v": int(vendor_id), "at": at or datetime.now(timezone.utc)}).mappings().all()
    return [SimpleNamespace(**row) for row in rows]


def request_offers(vendor_id):
    """Offers for the caller: none unless it is the app or the website."""
    return live_offers(vendor_id) if booked_with_hash() else []


def hold_stamp():
    return datetime.now(timezone.utc).isoformat()


def booking_offers(vendor_id, details):
    """Offers a booking keeps: those live when it was held, none for other channels."""
    stamp = details.get(HELD_AT) if isinstance(details, dict) else None
    if not stamp:
        return []
    try:
        return live_offers(vendor_id, datetime.fromisoformat(str(stamp)))
    except ValueError:
        return []


def running(offers, at=None):
    """The offers whose window covers this moment (now by default)."""
    moment = (at or datetime.now(timezone.utc)).astimezone(IST).replace(tzinfo=None)
    return [o for o in offers if o.starts_at <= moment < o.ends_at]


def on_every_slot(offers, details):
    """The offers running when the app held the booking, valid for any play time."""
    held_at = datetime.fromisoformat(details[HELD_AT])
    return [SimpleNamespace(percent_off=o.percent_off, starts_at=datetime.min, ends_at=datetime.max)
            for o in running(offers, held_at)]


def discounted(base, percent):
    """Whole rupees, rounded down: the gamer always gets at least the advertised percentage."""
    price = (Decimal(str(base)) * (100 - int(percent)) / 100).to_integral_value(rounding=ROUND_FLOOR)
    return max(price, Decimal(1)) if base else Decimal(0)


def app_price(price, base, offers, start=None, end=None):
    """`price` lowered by the best offer covering start..end (every given offer when no window is given).

    The percentage is off `base`, the price without any offer, so it never adds up
    with a console pricing offer: the gamer pays the lower of the two.
    """
    best = Decimal(str(price or 0))
    for offer in offers or ():
        if start is None or (offer.starts_at <= start and end <= offer.ends_at):
            best = min(best, discounted(base or 0, offer.percent_off))
    return best


# ---------- what the dashboard manages ----------

def _moment(value, label):
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        raise AppOfferError(f"Choose when the offer {label}.")
    if moment.tzinfo is not None:
        moment = moment.astimezone(IST).replace(tzinfo=None)
    return moment.replace(second=0, microsecond=0)


def validate(raw):
    if not isinstance(raw, dict):
        raise AppOfferError("Enter the offer details.")
    percent = raw.get("percent_off")
    if type(percent) is not int or not 1 <= percent <= 90:
        raise AppOfferError("Discount must be a whole number from 1 to 90.")
    name = " ".join(str(raw.get("name") or "").split())
    if not 1 <= len(name) <= 60:
        raise AppOfferError("Enter an offer name of up to 60 characters.")
    starts, ends = _moment(raw.get("starts_at"), "starts"), _moment(raw.get("ends_at"), "ends")
    if ends <= starts:
        raise AppOfferError("The offer must end after it starts.")
    if ends <= datetime.now(IST).replace(tzinfo=None):
        raise AppOfferError("The offer must end in the future.")
    return {"percent_off": percent, "name": name, "starts_at": starts, "ends_at": ends}


def _public(row):
    now = datetime.now(IST).replace(tzinfo=None)
    status = "scheduled" if row["starts_at"] > now else "running"
    return {"id": row["id"], "name": row["name"], "percent_off": row["percent_off"], "status": status,
            "starts_at": row["starts_at"].isoformat(timespec="minutes"),
            "ends_at": row["ends_at"].isoformat(timespec="minutes")}


def current(vendor_id):
    """Running and scheduled offers, soonest first."""
    rows = db.session.execute(text("""
        SELECT id, name, percent_off, starts_at, ends_at FROM app_booking_offers
        WHERE vendor_id=:v AND ended_at IS NULL AND ends_at > :now ORDER BY starts_at, id
    """), {"v": int(vendor_id), "now": datetime.now(IST).replace(tzinfo=None)}).mappings().all()
    return [_public(row) for row in rows]


def create(vendor_id, raw):
    values = validate(raw)
    # One create at a time per cafe, so two staff cannot save overlapping offers.
    db.session.execute(text("SELECT id FROM vendors WHERE id=:v FOR UPDATE"), {"v": int(vendor_id)})
    clash = db.session.execute(text("""
        SELECT name FROM app_booking_offers WHERE vendor_id=:v AND ended_at IS NULL
          AND starts_at < :ends_at AND ends_at > :starts_at LIMIT 1
    """), {"v": int(vendor_id), **values}).scalar()
    if clash:
        raise AppOfferError(f"“{clash}” already covers part of this time. End it first or choose other dates.")
    row = db.session.execute(text("""
        INSERT INTO app_booking_offers(vendor_id, name, percent_off, starts_at, ends_at)
        VALUES(:v, :name, :percent_off, :starts_at, :ends_at)
        RETURNING id, name, percent_off, starts_at, ends_at
    """), {"v": int(vendor_id), **values}).mappings().one()
    return _public(row)


def end(vendor_id, offer_id):
    """Stop an offer now. False when this cafe has no such live offer."""
    return db.session.execute(text("""
        UPDATE app_booking_offers SET ended_at=now() WHERE id=:id AND vendor_id=:v AND ended_at IS NULL RETURNING id
    """), {"id": int(offer_id), "v": int(vendor_id)}).first() is not None


def device_prices(vendor_id):
    """What a gamer pays per slot on each device before any app offer."""
    from services.variant_pricing import variant_slot_price
    rows = db.session.execute(text("""
        SELECT g.id, g.game_name, g.single_slot_price,
               (SELECT mode() WITHIN GROUP (ORDER BY (EXTRACT(EPOCH FROM s.end_time - s.start_time)::int + 86400) % 86400 / 60)
                FROM slots s WHERE s.gaming_type_id = g.id) AS minutes
        FROM available_games g WHERE g.vendor_id=:v ORDER BY g.id
    """), {"v": int(vendor_id)}).mappings().all()
    devices = []
    for row in rows:
        variant = variant_slot_price(vendor_id, row["id"], int(row["minutes"] or 0))
        devices.append({"game_id": row["id"], "device": row["game_name"],
                        "price": float(variant if variant is not None else row["single_slot_price"] or 0)})
    return devices
