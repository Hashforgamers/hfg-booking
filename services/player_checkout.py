"""One or two players leave while the rest of the group keeps playing on the same station.

The session itself goes on. A player who checks out:

* owes what the breakdown shows under their name (services.visit_breakdown): their part of the
  booked time, their food, and extra time up to the minute they left. Booked time is not refunded;
* pays it now (cash, UPI, card, or a mix), a friend who is still playing takes it over, or it
  stays on the bill under their name until the end;
* is not charged for extra time, extensions or shared food recorded after that.

Kept in squad_details["player_leaves"] of every booking of the visit, one entry per player:
{request_id, position, name, left_at, billed_until, through, paid_by, settles, amount, modes, ...}.
``through`` is the visit's last charge when they left; ``settles`` the players whose share of the
charges up to it is now paid. ``returned_at`` is set when staff put the player back.

Only their own extra time goes on the bill when they leave. What it came to for each player is kept
in squad_details["extra_shares"], so the bill is the same in whatever order staff check people out,
and also when everyone is ended together with the time each one left (note_left).

Each player of a PC group has their own station, which is ended on its own. Nothing here commits.
"""
from datetime import datetime, timedelta

from sqlalchemy import text

from db.extensions import db
from services import desk_payments, player_payments
from services.player_joins import details_of, extra_shares, leaves_of
from services.session_players import PlayersError, _iso, _transaction, _write_details, load, roster

KEY = "player_leaves"
SHARES = "extra_shares"


def gone_from(booking_id):
    from services.player_joins import gone
    return gone(db.session.execute(text("SELECT squad_details FROM bookings WHERE id=:b"), {"b": int(booking_id)}).scalar())


def copy_leaves(from_id, to_id):
    """An extension keeps the group as it was, including who already left."""
    source = details_of(db.session.execute(text("SELECT squad_details FROM bookings WHERE id=:b"), {"b": from_id}).scalar())
    if not leaves_of(source):
        return

    def change(_id, details):
        details.update(enabled=True, player_count=source.get("player_count"), **{KEY: leaves_of(source)})
        if source.get(SHARES):
            details[SHARES] = source[SHARES]
        if int(details.get("applied_extra_controller_qty") or 0):
            details["applied_extra_controller_qty"] = max(0, int(source.get("player_count") or 1) - 1)
    _write_details([to_id], change)
    db.session.expire_all()


def _blocked(vendor_id, visit):
    from controllers.booking_controller import _requires_multi_console_units
    if visit["status"] != "current":
        return "Only a running session has players to check out."
    if visit["count"] > 1 and _requires_multi_console_units(visit["game"].game_name or "", vendor_id=vendor_id):
        return "Each player has their own PC. End the session on that PC instead."
    if visit["playing"] < 2:
        return "This is the last player. End the session instead."
    return None


def _left_at(visit, value, now):
    from services.overtime_quote import OvertimeError, parse_played_until
    try:
        moment = parse_played_until(value) or now
    except OvertimeError:
        raise PlayersError("Choose the time they left.")
    if moment > now + timedelta(minutes=1):
        raise PlayersError("The time they left can't be in the future.", code="invalid_left_at")
    return max(visit["start"], min(moment, now))


def _priced(vendor_id, visit, until, now):
    """The quote for extra time up to ``until``. None when there is none or the station meters it."""
    from controllers import booking_controller as bc
    from services.overtime_quote import OvertimeError, quote
    if until <= visit["end"]:
        return None
    if db.session.execute(text("SELECT to_regclass('kiosk_runtime_sessions')")).scalar() and db.session.execute(text(
            """SELECT 1 FROM kiosk_runtime_sessions WHERE vendor_id=:v AND source_kind='booking' AND console_id=:c
               AND booking_ids::jsonb @> to_jsonb(CAST(:b AS integer)) LIMIT 1"""),
            {"v": int(vendor_id), "c": visit["console_id"], "b": visit["booking"].id}).scalar():
        return None  # metered by the station itself
    try:
        return quote(db.session, vendor_id, visit["booking"], console_id=visit["console_id"], played_until=until, now=now,
                     controllers_per_hour=bc._overtime_controllers_per_hour(visit["booking"], vendor_id))
    except OvertimeError as error:
        raise PlayersError(error.message, error.status)


def _extra_time(vendor_id, visit, positions, left_at, now):
    """These players' own extra time up to left_at, as far as it is not on the bill yet."""
    from services.extra_time_setting import can_round_off
    priced = _priced(vendor_id, visit, left_at, now)
    parts = {one["position"]: round(one["amount"], 2) for one in (priced or {}).get("by_player", [])
             if one["position"] in positions and one["amount"] >= 0.01}
    if not parts:
        return None
    return {"amount": round(sum(parts.values()), 2), "minutes": (priced["overtime_seconds"] + 30) // 60, "parts": parts,
            "can_round_off": can_round_off(priced["overtime_seconds"], priced["round_off_limit_minutes"])}


def running_extra(vendor_id, visit, now):
    """Extra time so far, to show on a running session. None when there is none or it can't be priced."""
    try:
        priced = _priced(vendor_id, visit, now, now)
    except PlayersError:
        return None
    return priced if priced and priced["amount"] > 0 else None


def _shares(vendor_id, visit, extra=None):
    """The visit's shares. ``extra``: extra time about to be added, as if it were on the bill."""
    from controllers.booking_controller import calculate_gst_breakdown
    from models.booking import Booking
    from services import visit_breakdown as vb
    rows = vb.charges_of(vendor_id, visit["ids"])
    for row in rows:
        # Already on the main gamer's credit: not something to collect at the desk.
        if desk_payments.mode_of(row) == desk_payments.CREDIT:
            row["settlement_status"] = "completed"
    if extra:
        rows.append({"id": max([r["id"] for r in rows], default=0) + 1, "booking_id": visit["booking"].id, "booking_type": "extra",
                     "settlement_status": "pending", "amount": extra["amount"], "meals_amount": 0, "reference_id": None,
                     "total_with_tax": calculate_gst_breakdown(vendor_id, extra["amount"])["total_with_tax"], "created_at": datetime.utcnow()})
    bookings = [{"id": b.id, "start": visit["start"], "end": visit["end"], "details": details_of(b.squad_details)}
                for b in Booking.query.filter(Booking.id.in_(visit["ids"])).order_by(Booking.id)]
    if extra:
        bookings[0]["details"][SHARES] = {**(bookings[0]["details"].get(SHARES) or {}), str(rows[-1]["id"]): {"parts": extra["parts"]}}
    return vb.shares(bookings, rows, roster(visit))


def _positions(raw):
    if not isinstance(raw, list) or not raw or any(isinstance(p, bool) or not isinstance(p, int) for p in raw):
        raise PlayersError("Choose who is leaving.")
    return sorted(set(raw))


def _check(vendor_id, visit, positions):
    blocked = _blocked(vendor_id, visit)
    if blocked:
        raise PlayersError(blocked, 409, "cannot_check_out")
    for place in positions:
        if not 1 <= place <= visit["count"]:
            raise PlayersError("Choose one of the players in this session.", 404, "not_found")
        if place in visit["gone"]:
            raise PlayersError("That player has already checked out. Refresh and try again.", 409, "already_left")
    if len(positions) >= visit["playing"]:
        raise PlayersError("That is everyone. End the session instead.", 409, "last_player")


def _extra_for(vendor_id, visit, positions, left_at, now, round_off):
    extra = _extra_time(vendor_id, visit, positions, left_at, now)
    if extra and round_off:
        if not extra["can_round_off"]:
            raise PlayersError("This extra time is over your round off limit. Refresh and try again.", 409, "round_off_not_allowed")
        return extra, None
    return extra, extra


def _to_pay(bill, positions):
    """Whole rupees to collect: a share like 171.84 is paid as 172, and the rest owe 16 paise less."""
    due = sum(bill["left"][p] for p in positions)
    whole = (due + 50) // 100 * 100
    return whole if 0 < whole <= sum(one["unpaid"] for one in bill["lines"] if one.get("positions")) else due


def quote_checkout(vendor_id, booking_id, positions, left_at=None, round_off=False, now=None):
    """What each of them owes if they leave at left_at. Changes nothing."""
    from services.overtime_quote import ist_now
    now = now or ist_now()
    positions = _positions(positions)
    visit = load(vendor_id, booking_id)
    _check(vendor_id, visit, positions)
    moment = _left_at(visit, left_at, now)
    found, extra = _extra_for(vendor_id, visit, positions, moment, now, round_off)
    bill = _shares(vendor_id, visit, extra)
    people = {p["position"]: p for p in roster(visit)}
    return {"left_at": _iso(moment), "booked_start": _iso(visit["start"]), "booked_end": _iso(visit["end"]), "server_time": _iso(now),
            "extra_time": {k: found[k] for k in ("amount", "minutes", "can_round_off")} if found else None,
            "players": [{"position": p, "name": people[p]["name"], "amount": bill["owed"][p] / 100, "food": bill["ate"][p] / 100,
                         "due": bill["left"][p] / 100,
                         "paying_for": [{"position": q, "amount": a / 100} for q, a in bill["covering"].get(p, {}).items()]}
                        for p in positions],
            "total": _to_pay(bill, positions) / 100,
            "staying": [{"position": p, "name": one["name"]} for p, one in people.items() if p not in positions and p not in visit["gone"]]}


def _collect(vendor_id, bill, covered, actor, due):
    """Take the shares of ``covered``, ``due`` paise in all, out of the unpaid charges. Returns the rows now theirs."""
    need, room = {}, {}
    for line in bill["lines"]:
        want = sum(line["left"].get(p, 0) for p in covered)
        for row_id, paise in line["rows"]:
            room[row_id] = room.get(row_id, 0) + paise
            take = min(want, paise)
            if take > 0:
                need[row_id] = need.get(row_id, 0) + take
                want -= take
    odd = due - sum(need.values())  # paise, from rounding to whole rupees
    for row_id in room:
        change = max(-need.get(row_id, 0), min(odd, room[row_id] - need.get(row_id, 0)))
        need[row_id] = need.get(row_id, 0) + change
        odd -= change
    need = {row_id: paise for row_id, paise in need.items() if paise}
    now = datetime.utcnow()
    # The money is taken now, so it belongs to this shift and this member of staff.
    stamp = {"booking_date": now.date(), "booking_time": now.time(), "created_at": now, "source_channel": actor["source_channel"],
             "initiated_by_staff_id": actor["staff_id"], "initiated_by_staff_name": actor["staff_name"],
             "initiated_by_staff_role": actor["staff_role"]}
    taken = []
    for row in desk_payments._load("vendor_id=:v AND id = ANY(:ids)", v=int(vendor_id), ids=sorted(need)):
        paise = need[row["id"]]
        if str(row["settlement_status"] or "").lower() in desk_payments.PAID or paise > desk_payments.line_paise(row):
            raise PlayersError("The bill just changed. Refresh and try again.", 409, "changed")
        if paise == desk_payments.line_paise(row):
            desk_payments._update(row, **stamp)
            taken.append(row)
            continue
        part, rest = desk_payments._share(row, paise)
        how = {k: row[k] for k in ("mode_of_payment", "payment_use_case", "settlement_status")}
        taken.append(desk_payments._insert(row, **{**part, **how, **stamp}, reference_id=desk_payments._root(row)))
        desk_payments._update(row, **rest)
    return taken


def check_out(vendor_id, booking_id, data, actor, now=None):
    """Record that these players left. Body: {players:[2], left_at, round_off, request_id, expected_total,
    payments:[{mode, amount, player?}]}, {..., paid_by: 1}, or {..., pay_later: true} to leave it on the bill until the end."""
    from services import visit_breakdown as vb
    from services.overtime_quote import ist_now
    from models.user import User
    now = now or ist_now()
    positions = _positions(data.get("players"))
    request_id = str(data.get("request_id") or "").strip()[:80]
    if not request_id:
        raise PlayersError("Refresh the page and try again.", code="request_id_required")
    visit = load(vendor_id, booking_id, lock=True)
    done = [e for d in visit["all_details"] for e in leaves_of(d) if e.get("request_id") == request_id]
    if done:  # a retried click
        return {"already_recorded": True, "collected": 0, "players": roster(visit), "playing": visit["playing"]}
    _check(vendor_id, visit, positions)
    moment = _left_at(visit, data.get("left_at"), now)
    _found, extra = _extra_for(vendor_id, visit, positions, moment, now, data.get("round_off") is True)
    due = _to_pay(_shares(vendor_id, visit, extra), positions)
    try:
        expected = desk_payments.to_paise(data.get("expected_total"))
    except desk_payments.PaymentError:
        raise PlayersError("Refresh the page and try again.", code="expected_total_required")
    if expected != due:
        raise PlayersError(f"The amount is now {desk_payments.rupees(due)}. Check it and confirm again.", 409, "price_changed")

    friend = data.get("paid_by")
    if friend is not None:
        if isinstance(friend, bool) or not isinstance(friend, int) or friend in positions or friend in visit["gone"] or not 1 <= friend <= visit["count"]:
            raise PlayersError("Choose a friend who is still playing.", code="invalid_paid_by")
        parts = None
    elif data.get("pay_later") is True:
        parts = None
    else:
        try:
            parts = desk_payments.parse_parts(data.get("payments")) if due else None
            if due and not parts:
                raise desk_payments.PaymentError("Choose how they pay, or who pays for them.")
            parts = desk_payments.fit(parts, due) if parts else None
            named = player_payments.parse(data.get("payments")) if parts else []
        except desk_payments.PaymentError as error:
            raise PlayersError(error.message, error.status, "payment_required")

    added = {}
    if extra:
        user = db.session.get(User, visit["booking"].user_id) if visit["booking"].user_id else None
        charge = _transaction(vendor_id, visit, user, actor, "pay_at_cafe", "extra", gaming=extra["amount"])
        added = {str(charge.id): {"until": _iso(moment), "parts": {str(p): a for p, a in extra["parts"].items()}}}
        _keep_shares(visit, added)
    through = max([r["id"] for r in vb.charges_of(vendor_id, visit["ids"])], default=0)
    bill = _shares(vendor_id, visit)
    pays = vb.who_pays(bill["leaves"])
    covered = {p: [p] + [q for q, by in pays.items() if by == p] for p in positions}
    if parts:
        # Covered shares were moved to the friend who pays; collect them from the charges they came from.
        rows = _collect(vendor_id, bill, [q for group in covered.values() for q in group], actor, due)
        if sum(desk_payments.line_paise(r) for r in rows) != due:
            raise PlayersError("The bill just changed. Refresh and try again.", 409, "changed")
        desk_payments.allocate(rows, parts)
        _name_payers(rows, named or [{"player": positions[0], "name": None, "mode": m, "paise": p} for m, p in parts.items()], parts)

    names = {p["position"]: p["name"] for p in roster(visit)}
    entries = [{"request_id": request_id, "position": p, "name": names.get(p), "left_at": _iso(moment),
                "billed_until": _iso(min(moment, visit["end"]) if _found and not extra else moment), "through": through,
                "paid_by": friend, "settles": [] if friend or (due and not parts) else covered[p], "amount": bill["left"][p] / 100,
                "modes": sorted(parts) if parts else [], "staff_name": actor.get("staff_name"),
                "recorded_at": datetime.utcnow().isoformat() + "Z"} for p in positions]
    _save(visit, lambda old: old + entries)
    visit["playing"] -= len(positions)
    return {"already_recorded": False, "collected": due / 100 if parts else 0, "paid_by": friend, "left": entries,
            "players": roster(visit), "playing": visit["playing"]}


def _name_payers(rows, shares, parts):
    """Who paid, under each booking the money went to."""
    shares = player_payments.fit(shares, parts)
    for booking_id in sorted({r["booking_id"] for r in rows}):
        room = {}
        for row in db.session.execute(text("""SELECT mode_of_payment, total_with_tax, amount FROM transactions
                WHERE booking_id=:b AND (id = ANY(:ids) OR reference_id = ANY(:refs)) AND created_at=:at AND settlement_status='completed'"""),
                {"b": booking_id, "ids": [r["id"] for r in rows], "refs": [desk_payments._root(r) for r in rows],
                 "at": rows[0]["created_at"]}).mappings():
            mode = desk_payments.mode_of(row)
            room[mode] = room.get(mode, 0) + desk_payments.line_paise(row)
        mine = []
        for share in shares:
            use = min(share["paise"], room.get(share["mode"], 0))
            if use > 0:
                mine.append(dict(share, paise=use))
                share["paise"] -= use
                room[share["mode"]] -= use
        player_payments._save(booking_id, mine, lambda e: True)


def _keep_shares(visit, added):
    def change(_id, details):
        details[SHARES] = {**(details.get(SHARES) or {}), **added}
    _write_details(visit["ids"], change)
    db.session.flush()
    db.session.expire_all()


def note_left(vendor_id, booking_id, left, request_id, actor, charge_id=None, priced=None):
    """End session: when each of ``left`` stopped playing, and whose extra time the charge just made was."""
    from services import visit_breakdown as vb
    from services.overtime_quote import player_parts
    visit = load(vendor_id, booking_id)
    left = {p: max(visit["start"], at) for p, at in left.items() if 1 <= p <= visit["count"] and p not in visit["gone"]}
    if charge_id and priced and (left or any(leaves_of(d) for d in visit["all_details"])):
        parts = {str(p): paise / 100 for p, paise in player_parts(priced).items()}
        _keep_shares(visit, {str(charge_id): {"until": priced["priced_until"], "parts": parts}})
    if not left:
        return
    through = max([r["id"] for r in vb.charges_of(vendor_id, visit["ids"])], default=0)
    names = {p["position"]: p["name"] for p in roster(visit)}
    entries = [{"request_id": request_id, "position": p, "name": names.get(p), "left_at": _iso(at), "billed_until": _iso(at),
                "through": through, "paid_by": None, "settles": [], "amount": None, "modes": [], "staff_name": actor.get("staff_name"),
                "recorded_at": datetime.utcnow().isoformat() + "Z"} for p, at in sorted(left.items())]
    _save(visit, lambda old: old + entries)


def _save(visit, change_list):
    merged = {}
    for details in visit["all_details"]:
        for entry in leaves_of(details):
            merged[(entry.get("request_id"), entry["position"])] = entry
    entries = change_list(sorted(merged.values(), key=lambda e: str(e.get("recorded_at") or "")))

    def change(_id, details):
        details.update(enabled=True, player_count=visit["count"], **{KEY: entries})
    _write_details(visit["ids"], change)
    db.session.flush()
    db.session.expire_all()


def bring_back(vendor_id, booking_id, position, now=None):
    """Checked out by mistake, or came back: playing again from now. Money already taken stays
    counted for them; a friend who had agreed to pay no longer does."""
    from services import visit_breakdown as vb
    from services.overtime_quote import ist_now
    now = now or ist_now()
    visit = load(vendor_id, booking_id, lock=True)
    if visit["status"] != "current":
        raise PlayersError("This session has ended.", 409, "ended")
    if position not in visit["gone"]:
        raise PlayersError("That player is already playing.", 409, "not_left")
    through = max([r["id"] for r in vb.charges_of(vendor_id, visit["ids"])], default=0)

    def change(entries):
        last = max(i for i, e in enumerate(entries) if e["position"] == position)
        entries[last] = dict(entries[last], returned_at=_iso(now), returned_through=through, paid_by=None)
        return entries
    _save(visit, change)
    visit["playing"] += 1
    return {"players": roster(visit), "playing": visit["playing"]}
