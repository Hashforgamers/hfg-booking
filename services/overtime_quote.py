"""Server-side overtime pricing for desk check out.

The dashboard used to work out overtime from the browser clock and send the
amount. The server now prices it from the booking's own slot chain, so the
charge does not depend on which device or clock the desk uses.
"""
import math
from datetime import datetime, timedelta

import pytz
from sqlalchemy.sql import text

from services.player_joins import everyone, extra_shares, gone, playing_count, present

IST = pytz.timezone("Asia/Kolkata")

# "slot": overtime costs the booked slot price per slot length (same rate as
# the booking). "hour": the slot price is charged per hour (the old rule).
RATE_BASIS = "slot"

# Past this much overtime the desk must say when play really ended, so a
# session nobody checked out cannot quietly bill days of play.
STALE_OVERTIME_SECONDS = 3 * 3600


class OvertimeError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def ist_now():
    return datetime.now(IST).replace(tzinfo=None)


def _span(day, start, end):
    begin = datetime.combine(day, start)
    finish = datetime.combine(day, end)
    if finish <= begin:
        finish += timedelta(days=1)
    return begin, finish


def rate_per_hour(slot_price, slot_seconds, basis=None):
    basis = basis or RATE_BASIS
    price = float(slot_price or 0)
    if basis == "hour" or not slot_seconds:
        return price
    return price * 3600.0 / float(slot_seconds)


def price_overtime(overtime_seconds, hourly_rate):
    """Same rounding the desk always used: whole rupees, rounded up."""
    if overtime_seconds <= 0 or hourly_rate <= 0:
        return 0.0
    return float(math.ceil(overtime_seconds / 3600.0 * hourly_rate))


def chain_bounds(rows, booking_id):
    """(start, end, booked_seconds) of the run of back-to-back slots that
    contains this booking, or None.

    rows: dicts with book_id, date, start_time, end_time for one gamer on one
    console. Consecutive bookings are merged on the dashboard, so overtime
    only starts after the last of them, and the whole run is the booked play.
    """
    spans = sorted(set(_span(r["date"], r["start_time"], r["end_time"]) + (int(r["book_id"]),) for r in rows),
                   key=lambda s: s[0])
    own = [s for s in spans if s[2] == int(booking_id)]
    if not own:
        return None
    start = min(s[0] for s in own)
    end = max(s[1] for s in own)
    changed = True
    while changed:
        changed = False
        for begin, finish, _ in spans:
            if begin <= end < finish or begin == end:
                if finish > end:
                    end = finish
                    changed = True
            if begin < start <= finish:
                start = begin
                changed = True
    covered, cursor = 0.0, start
    for begin, finish, _ in spans:
        if finish <= start or begin >= end:
            continue
        begin, finish = max(begin, cursor), min(finish, end)
        if finish > begin:
            covered += (finish - begin).total_seconds()
            cursor = finish
    return start, end, covered


def chain_end(rows, booking_id):
    bounds = chain_bounds(rows, booking_id)
    return bounds[1] if bounds else None


def load_rate_cards(session, vendor_id, game_id):
    """(pricing_mode, cards) for this device from the desk rate-card tables."""
    mode = session.execute(text("""SELECT mode FROM desk_pricing_settings
        WHERE vendor_id=:v AND game_id=:g"""), {"v": vendor_id, "g": game_id}).scalar() or "slot"
    cards = session.execute(text("""SELECT profile,revision,definition,rates,is_active,archived
        FROM desk_rate_cards WHERE vendor_id=:v AND game_id=:g
          AND is_active=true AND archived=false ORDER BY profile"""),
        {"v": vendor_id, "g": game_id}).mappings().all()
    return mode, [dict(c) for c in cards]


def load_offers(session, vendor_id, game_id, start, end):
    """Active console offers that overlap start..end (naive IST)."""
    from types import SimpleNamespace
    try:
        rows = session.execute(text("""SELECT start_date,start_time,end_date,end_time,offered_price,is_active
            FROM console_pricing_offers WHERE vendor_id=:v AND available_game_id=:g AND is_active=true
              AND start_date <= :last AND end_date >= :first"""),
            {"v": vendor_id, "g": game_id, "first": start.date(), "last": end.date()}).mappings().all()
        return [SimpleNamespace(**dict(r)) for r in rows]
    except Exception:
        return []


def booking_players(booking):
    """Everyone still playing; a player who checked out early pays no extra time."""
    return playing_count(getattr(booking, "squad_details", None))


def rate_card_price(session, vendor_id, booking, console_id, booked_seconds, own_seconds, overtime_seconds, players=None):
    """(price_in_rupees, card, players, booked_rate_price) from the cafe's rate card, or
    (None, None, players, None). booked_rate_price: these minutes at the rate everyone
    together paid for the booked time (None when it was not booked with a card)."""
    from services import extra_play_pricing as epp

    players = players or booking_players(booking)
    details = booking.squad_details if isinstance(getattr(booking, "squad_details", None), dict) else {}
    desk = details.get("desk_pricing") if isinstance(details.get("desk_pricing"), dict) else {}
    mode, cards = load_rate_cards(session, vendor_id, booking.game_id)
    if not cards:
        return None, None, players, None
    physical = details.get("desk_console_ids") or details.get("assigned_console_ids") or []
    console = physical[0] if isinstance(physical, list) and len(physical) == 1 else console_id
    candidates = epp.candidate_cards(cards, pricing_mode=mode, stored_profile=desk.get("profile"),
                                     game_title=desk.get("selected_game") or "", console_id=console)
    # What the booked part actually cost, for a fixed package the card cannot
    # quote by duration. Only known when this booking is the whole run.
    paid_base = desk.get("slot_base_amount") if abs(booked_seconds - own_seconds) < 1 else None
    if paid_base and players < everyone(details):
        paid_base = float(paid_base) * players / everyone(details)
    price, card = epp.best_extra_price(candidates, booked_seconds / 60.0, overtime_seconds / 60.0,
                                       players, paid_base)
    booked_with = [c for c in candidates if desk.get("profile") and c.get("profile") == desk["profile"]]
    same_rate = epp.price_at_booked_rate(booked_with, booked_seconds / 60.0, overtime_seconds / 60.0,
                                         players, paid_base)
    return (None if price is None else float(math.ceil(price))), card, players, (
        None if same_rate is None else float(math.ceil(same_rate)))


def _price(session, vendor_id, booking, console_id, game, hourly, end, own_seconds, booked_seconds,
           seconds, players, squad_multiplier, controllers_per_hour):
    """(gross, per hour, source, card, multiplier) of the first `seconds` of extra time for `players`."""
    offers = load_offers(session, vendor_id, booking.game_id, end, end + timedelta(seconds=seconds)) if seconds else []
    if offers:
        # An offer running during the extra time lowers it, the same lowest
        # price rule slot bookings use (IST wall clock, offer must cover the
        # minutes it discounts). Same whole-rupee round-up as before.
        from services.pricing_math import interval_amount
        slot_seconds = 3600 if (RATE_BASIS == "hour" or not own_seconds) else own_seconds
        exact = interval_amount(game.single_slot_price, offers, end, end + timedelta(seconds=seconds), slot_seconds)
        gross = float(math.ceil(exact)) if exact > 0 else 0.0
        hourly = gross * 3600.0 / seconds
    else:
        gross = price_overtime(seconds, hourly)
    multiplier = max(1, int(squad_multiplier or 1))
    group = everyone(getattr(booking, "squad_details", None))
    if players and players < group:
        # Extra controllers are hired for the players who are still there.
        controllers_per_hour = (controllers_per_hour or 0) * (players - 1) / (group - 1)
    card_price, card, players, booked_price = rate_card_price(session, vendor_id, booking, console_id,
                                                             booked_seconds, own_seconds, seconds, players)
    # Every player pays for extra time. Booked with a rate card: at the rate they
    # booked. Without one: the slot price each, unless the cafe prices the other
    # players by the hour through their controllers (added below).
    booked_rate = booked_price is not None and booked_price > gross * multiplier
    if booked_rate:
        gross, hourly, multiplier = booked_price, booked_price * 3600.0 / seconds, 1
    elif booked_price is None and multiplier == 1 and not controllers_per_hour:
        multiplier = players
    # The rate card is used only when it is no dearer than the old slot-rate
    # charge for the same play (gross x squad multiplier), or than the booking's
    # own rate. Extra time never costs more per minute than that.
    # A card never makes extra time free: a flat "whole session" price or a much
    # cheaper long-session rate gives Rs 0, and the slot rate is billed instead.
    source = "slot_rate"
    card_is_free = card_price is not None and card_price <= 0 < gross * multiplier
    if card_price is not None and not card_is_free and card_price <= gross * multiplier:
        source = "rate_card"
        gross = card_price
        if seconds:
            hourly = gross * 3600.0 / seconds
    else:
        # Price the whole squad here, like the rate card does. Earlier lines in
        # `recorded` are whole-squad amounts, so subtracting them from a
        # per-player gross under-charged the next check out (PC squad of 3 at
        # Rs 60/h: 1h over with Rs 90 already billed came out as Rs 0, not
        # Rs 90), and the desk showed the per-player figure while /extraBooking
        # charged three times it.
        gross = gross * multiplier
        hourly = hourly * multiplier
        if booked_rate:
            source = "booked_rate"
    if seconds and controllers_per_hour > 0:
        controllers = float(math.ceil(round(controllers_per_hour * seconds / 3600.0, 4)))
        gross += controllers
        hourly += controllers_per_hour
    return gross, hourly, source, card, multiplier


def quote(session, vendor_id, booking, console_id=None, played_until=None, now=None, squad_multiplier=1,
          controllers_per_hour=0, left=None):
    """squad_multiplier: how many times the desk multiplies a slot-rate amount
    for this squad (PC squads pay per player). A rate-card amount already
    covers the whole squad, so the desk must not multiply it again.
    controllers_per_hour: what the squad's extra controllers cost per hour when the
    cafe charges them by the hour (0 when they are hired once per session).
    left: {position: moment} of players who stopped before the others; each player is
    charged for the extra minutes they stayed, whenever staff record it."""
    from models.availableGame import AvailableGame
    from models.slot import Slot

    vendor_id = int(vendor_id)
    now = now or ist_now()
    table = f"VENDOR_{vendor_id}_DASHBOARD"
    own = session.execute(text(f"""SELECT book_id,user_id,console_id,date,start_time,end_time,book_status
        FROM {table} WHERE book_id=:bid ORDER BY start_time"""), {"bid": booking.id}).mappings().all()
    if console_id is not None:
        own = [r for r in own if r["console_id"] is None or str(r["console_id"]) == str(console_id)] or own
    if not own:
        raise OvertimeError("Booking is not on this cafe's dashboard", 404)
    first = own[0]
    rows = session.execute(text(f"""SELECT book_id,date,start_time,end_time FROM {table}
        WHERE user_id=:uid AND date BETWEEN :day AND :next_day
          AND (CAST(:cid AS integer) IS NULL OR console_id=:cid)
          AND book_status IN ('current','upcoming','extra','completed')"""),
        {"uid": first["user_id"], "day": first["date"], "next_day": first["date"] + timedelta(days=1),
         "cid": first["console_id"]}).mappings().all()
    rows = list(rows) + [dict(r) for r in own]
    _start, end, booked_seconds = chain_bounds(rows, booking.id)

    game = AvailableGame.query.filter_by(id=booking.game_id, vendor_id=vendor_id).first()
    slot = Slot.query.filter_by(id=booking.slot_id).first()
    if not game or not slot:
        raise OvertimeError("Booking price could not be found", 409)
    begin, finish = _span(first["date"], slot.start_time, slot.end_time)
    own_seconds = (finish - begin).total_seconds()
    hourly = rate_per_hour(game.single_slot_price, (finish - begin).total_seconds())

    overtime_until = now
    if played_until is not None:
        if played_until > now + timedelta(minutes=1):
            raise OvertimeError("Play cannot end in the future")
        overtime_until = max(end, played_until)
    seconds = max(0, int((overtime_until - end).total_seconds()))

    details = getattr(booking, "squad_details", None)
    playing = [p for p in range(1, everyone(details) + 1) if p not in gone(details)] or [1]
    left = {p: min(at, overtime_until) for p, at in (left or {}).items() if p in playing}
    if left and len(left) >= len(playing):
        raise OvertimeError("Somebody has to play until the end. Change when play ended instead.")

    # What earlier overtime lines billed for the whole squad, before any waiver
    # (a waived rupee must not be billed again at the next check out).
    # Recorded on any part of this run: the desk may check out on another one of them.
    run = sorted({int(r["book_id"]) for r in rows if _start <= _span(r["date"], r["start_time"], r["end_time"])[0] < end} | {booking.id})
    # Extra time a player paid on leaving, before the session was extended over those minutes, is not part of this.
    whose = extra_shares(details)
    before = [t for t, one in whose.items() if one["until"] and one["until"] <= end]
    whose = {t: one for t, one in whose.items() if t not in before}
    recorded = float(session.execute(text("""SELECT COALESCE(SUM(COALESCE(original_amount,base_amount,amount)),0)
        FROM transactions WHERE booking_id=ANY(:ids) AND booking_type='extra'
          AND NOT (id = ANY(CAST(:before AS integer[])))
          AND COALESCE(settlement_status,'') NOT IN ('cancelled','canceled','refunded','reversed')"""),
        {"ids": run, "before": before}).scalar() or 0)
    parts = present(details, end, overtime_until, left) if seconds else []
    each = {p: 0.0 for p in playing}  # what each player still in the session owes for the minutes they stayed
    price = lambda secs, n: _price(session, vendor_id, booking, console_id, game, hourly, end, own_seconds, booked_seconds,  # noqa: E731
                                   secs, n, squad_multiplier, controllers_per_hour)
    if len(parts) <= 1:
        gross, hourly, source, card, multiplier = price(seconds, len(parts[0][1]) if parts else None)
        for place in parts[0][1] if parts else []:
            each[place] = each.get(place, 0.0) + gross / len(parts[0][1])
    else:
        # Someone checked out during the extra time: each part is charged for who was playing then.
        gross = 0.0
        begin = 0
        for until, places in parts:
            count = len(places)
            upto = max(0, int((until - end).total_seconds()))
            whole, _, source, card, multiplier = price(upto, count)
            piece = max(0.0, whole - (price(begin, count)[0] if begin else 0.0))
            gross += piece
            for place in places:
                each[place] = each.get(place, 0.0) + piece / count
            begin = upto
        hourly = gross * 3600.0 / seconds
    players = len(playing)
    shared = max(0.0, recorded - sum(a for one in whose.values() for a in one["parts"].values())) / players
    each = {p: max(0.0, each[p] - shared - sum(one["parts"].get(p, 0.0) for one in whose.values())) for p in playing}
    from services.extra_time_setting import can_round_off, charges_extra_time, round_off_minutes
    charged = charges_extra_time(session, vendor_id)
    if not charged:
        # Cafe setting "Charge extra time: No": the time is shown, never billed.
        gross, hourly, source = 0.0, 0.0, "slot_rate"
        each = {p: 0.0 for p in playing}
    amount = max(0.0, round(gross - recorded, 2))
    round_off_limit = round_off_minutes(session, vendor_id) if charged else 0
    return {
        "booking_id": booking.id,
        "scheduled_end": end.isoformat(),
        "priced_until": overtime_until.isoformat(),
        "overtime_seconds": seconds,
        "rate_per_hour": round(hourly, 2),
        "rate_basis": RATE_BASIS,
        "gross_amount": gross,
        "already_recorded": round(recorded, 2),
        "amount": amount,
        "pricing_source": source,
        "rate_card": epp_summary(card) if source == "rate_card" else None,
        "booked_minutes": round(booked_seconds / 60.0, 2),
        "players": players,
        # The same for everyone who plays until the end; by_player has each one's own.
        "amount_per_player": round(amount / players, 2),
        "by_player": [{"position": p, "amount": round(a, 4)} for p, a in each.items()],
        "squad_multiplier": multiplier,
        # amount is the whole squad's price (rate card, or slot rate x squad
        # multiplier), so /extraBooking must not multiply it again.
        "amount_covers_squad": source in ("rate_card", "booked_rate") or multiplier > 1,
        "charge_extra_time": charged,
        # Staff may choose not to charge a few extra minutes (/extraBooking round_off).
        "round_off_limit_minutes": round_off_limit,
        "can_round_off": amount > 0 and can_round_off(seconds, round_off_limit),
        "needs_end_time": charged and played_until is None and seconds > STALE_OVERTIME_SECONDS,
        "stale_after_seconds": STALE_OVERTIME_SECONDS,
        "server_time": now.isoformat(),
    }


def player_parts(priced, paise=None):
    """{position: paise} of the quoted amount (or of ``paise``, the same with tax), by the minutes each stayed."""
    from services.visit_breakdown import _in_proportion
    paise = int(round(priced["amount"] * 100)) if paise is None else paise
    weights = {one["position"]: int(round(one["amount"] * 10000)) for one in priced["by_player"]}
    weights = {p: w for p, w in weights.items() if w > 0} or {p: 1 for p in weights}
    return _in_proportion(paise, weights)


def parse_left(raw):
    """"5@2027-01-02T05:14,3@..." or [{"player": 5, "left_at": "..."}] as {position: moment}."""
    if isinstance(raw, str):
        raw = [dict(zip(("player", "left_at"), one.split("@", 1))) for one in raw.split(",") if one]
    left = {}
    for one in raw or []:
        try:
            place, moment = int(one["player"]), parse_played_until(one["left_at"])
        except (KeyError, TypeError, ValueError):
            place, moment = 0, None
        if place < 1 or moment is None:
            raise OvertimeError("Choose the time each player left.")
        left[place] = moment
    return left


def epp_summary(card):
    from services.extra_play_pricing import card_summary
    return card_summary(card)


def parse_played_until(value):
    """Accept an ISO time; naive values are IST, aware values are converted."""
    if value in (None, ""):
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise OvertimeError("played_until must be an ISO date-time")
    if moment.tzinfo is not None:
        moment = moment.astimezone(IST).replace(tzinfo=None)
    return moment
