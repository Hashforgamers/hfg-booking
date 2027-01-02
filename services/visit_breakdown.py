"""What a visit's total is made of: each player's check-in, check-out and price.

A visit is a session and the bookings that extended it. Read only: nothing here
changes a price. Play charges are shared equally by the players they were made for:

* the charge of friends who joined part-way (squad_details["player_joins"]) is theirs;
* any other play charge belongs to everyone who was playing when it was recorded,
  so a friend does not pay for a part booked before they came;
* food ordered for one player is theirs, any other food is shared the same way.

Discounts and refunds are for the whole table and are listed apart.

A player who checked out before the others (squad_details["player_leaves"], see
services.player_checkout) is not charged for anything recorded after they left. What
they paid is taken off their own share, and a share a friend took over is due from the friend.
Extra time is theirs by the minutes each one stayed (squad_details["extra_shares"]).
"""
from datetime import datetime, timedelta

from sqlalchemy import text

from db.extensions import db
from services.player_joins import details_of, extra_shares, joins_of, leaves_of

FOOD = {"additional_meals", "meals_only"}
PLAY = {"direct", "booking", "pay_at_cafe", "squad", "private", "extra", "kiosk_extension", "extra_controller"}
EXTRA_TIME = {"extra", "kiosk_extension"}
DEAD = {"cancelled", "canceled", "refunded", "reversed", "rejected"}
# Money already handed back; the charge it undoes is not counted either.
IGNORED = {"refund", "no_show_refund"}
DUE = {"", "pending", "unpaid", "due"}
SPLIT = "split:"
# Bookings this close together are one sitting (hfg-dashboard: playtime_report.SAME_SITTING).
SAME_SITTING = timedelta(minutes=10)


def _paise(row):
    total = float(row["total_with_tax"] or 0)
    return int(round((total if total > 0 else float(row["amount"] or 0)) * 100))


def _root(row):
    """A payment split by cash and UPI keeps the first row's id, so both halves are one charge."""
    ref = str(row["reference_id"] or "")
    return int(ref[len(SPLIT):]) if ref.startswith(SPLIT) and ref[len(SPLIT):].isdigit() else int(row["id"])


def _equal(paise, people):
    if not people:
        return {}
    each, left = divmod(paise, len(people))
    return {p: each + (1 if i < left else 0) for i, p in enumerate(people)}


def _moment(value):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.replace(tzinfo=None)


def _clock(moment):
    return moment.isoformat(timespec="minutes") if moment else None


def _food_orders(bookings, transactions, everyone):
    """{charge: player} of food ordered for one player; any other food was for everyone."""
    found, unnamed = {}, []
    for booking in bookings:
        ledger = booking["details"].get("member_meal_ledger")
        for entry in ledger if isinstance(ledger, list) else []:
            if not isinstance(entry, dict) or entry.get("member_position") not in everyone:
                continue
            if entry.get("transaction_id"):
                found[int(entry["transaction_id"])] = entry["member_position"]
            else:
                unnamed.append((booking["id"], entry))
    # Recorded before orders named their charge: the same amount, saved in the same moment.
    for booking_id, entry in unnamed:
        at, total = _moment(entry.get("added_at")), float(entry.get("meals_total") or 0)
        near = [(abs((row["created_at"] - at).total_seconds()), row["id"]) for row in transactions
                if at and row["created_at"] and row["booking_id"] == booking_id and _root(row) not in found
                and str(row["booking_type"] or "").lower() in FOOD and abs(total - float(row["meals_amount"] or 0)) < 0.01]
        if near and min(near)[0] <= 10:
            found[min(near)[1]] = entry["member_position"]
    return found


def _joins(all_details):
    """Joins in the order they were recorded; a copied booking may repeat them."""
    found = {}
    for details in all_details:
        for join in joins_of(details):
            found.setdefault(join.get("request_id") or str(join.get("recorded_at")), join)
    return sorted(found.values(), key=lambda j: str(j.get("recorded_at") or ""))


def _in_proportion(paise, needs):
    """Share paise over {player: what they still need to pay}, to the last paisa."""
    whole = sum(needs.values())
    parts = {p: paise * need // whole for p, need in needs.items()}
    spare = paise - sum(parts.values())
    for place in sorted(needs, key=lambda p: -(paise * needs[p] % whole)):
        if spare <= 0:
            break
        parts[place] += 1
        spare -= 1
    return parts


def _leaves(all_details):
    """Early check outs, oldest first. Every booking of the visit holds the same list."""
    found = {}
    for details in all_details:
        for leave in leaves_of(details):
            found[(leave.get("request_id"), leave["position"])] = leave
    return sorted(found.values(), key=lambda e: str(e.get("recorded_at") or ""))


def who_pays(leaves):
    """{player who left: friend who pays their share}, following a friend who passed it on again."""
    pays = {}
    for leave in leaves:
        pays[leave["position"]] = leave.get("paid_by")
    out = {}
    for place, friend in pays.items():
        seen = {place}
        while friend and pays.get(friend) and friend not in seen:
            seen.add(friend)
            friend = pays[friend]
        if friend and friend != place:
            out[place] = friend
    return out


def shares(bookings, transactions, players):
    """Pure. Who owes what of every charge, in paise: what build() shows and a check out collects."""
    everyone = [p["position"] for p in players]
    joins = []
    for join in _joins([b["details"] for b in bookings]):
        before = int(join.get("players_before") or 0)
        places = join.get("positions") or range(before + 1, int(join.get("players_after") or before) + 1)
        places = [int(p) for p in places if int(p) in everyone]
        if places:
            joins.append({"places": places, "ids": {int(t) for t in join.get("transaction_ids") or []},
                          "at": _moment(join.get("joined_at")), "recorded": _moment(join.get("recorded_at"))})

    leaves = _leaves([b["details"] for b in bookings])
    settled = {}  # {player: last charge that was settled for them when they, or the friend paying, checked out}
    for leave in leaves:
        for place in leave.get("settles") or []:
            settled[place] = max(settled.get(place, 0), int(leave["through"]))

    def playing_at(row):
        later = {e["position"] for e in leaves if _root(row) > int(e["through"])
                 and (not e.get("returned_at") or _root(row) <= int(e.get("returned_through") or 0))}
        for join in joins:
            came_later = (_root(row) < min(join["ids"]) if join["ids"] else
                          bool(join["recorded"] and row["created_at"] and row["created_at"] < join["recorded"]))
            if came_later:
                later.update(join["places"])
        return [p for p in everyone if p not in later] or everyone

    timed = {charge: one["parts"] for b in bookings for charge, one in extra_shares(b["details"]).items()}
    spans = {b["id"]: b for b in bookings}
    food_for = _food_orders(bookings, transactions, everyone)
    first = bookings[0]["id"]
    owed, ate, left = ({p: 0 for p in everyone} for _ in range(3))
    lines, total, due, unpaid = {}, 0, 0, False

    def line(key, paise, **fields):
        one = lines.setdefault(key, {**fields, "paise": 0, "unpaid": 0, "rows": [], "done": {}})
        one["paise"] += paise
        for place in fields.get("positions") or []:
            if _root(row) <= settled.get(place, 0):
                one["done"][place] = one["done"].get(place, 0) + paise
        if unpaid:
            one["unpaid"] += paise
            one["rows"].append((row["id"], paise))

    for row in sorted(transactions, key=lambda r: (_root(r), r["id"])):
        kind, status = str(row["booking_type"] or "").lower(), str(row["settlement_status"] or "").lower()
        paise = _paise(row)
        if not paise or status in DEAD or kind in IGNORED:
            continue
        unpaid = status in DUE
        total += paise
        due += paise if unpaid else 0
        if kind in FOOD:
            place = food_for.get(_root(row))
            people = [place] if place else playing_at(row)
            line(("food", tuple(people), bool(place)), paise, kind="food", positions=people, for_player=bool(place))
            continue
        if kind not in PLAY:
            line(("other", kind), paise, kind=kind)
            continue
        amount = float(row["amount"] or 0)
        # Food sold together with the slot is part of the same charge.
        food = min(paise, int(round(paise * float(row["meals_amount"] or 0) / amount))) if amount > 0 else 0
        if food:
            people = playing_at(row)
            line(("food", tuple(people), False), food, kind="food", positions=people, for_player=False)
        paise -= food
        if not paise:
            continue
        join = next((j for j in joins if _root(row) in j["ids"]), None)
        people = join["places"] if join else playing_at(row)
        span = spans[row["booking_id"]]
        if join:
            line(("join", tuple(people)), paise, kind="joined", positions=people, start=_clock(join["at"]), end=None)
        elif kind in EXTRA_TIME and timed.get(_root(row)):
            parts = {p: int(round(a * 100)) for p, a in timed[_root(row)].items() if p in everyone}
            people = sorted(parts)
            if max(parts.values()) - min(parts.values()) <= 1:
                line(("extra", tuple(people)), paise, kind="extra_time", positions=people)
            else:
                line(("extra", _root(row)), paise, kind="extra_time", positions=people, parts=parts)
        elif kind in EXTRA_TIME:
            line(("extra", tuple(people)), paise, kind="extra_time", positions=people)
        else:
            line(("play", span["id"], tuple(people)), paise, kind="play" if span["id"] == first else "extended",
                 positions=people, booking_id=span["id"], start=_clock(span["start"]), end=_clock(span["end"]))

    # Shared per line, not per payment, so a bill paid in parts never moves a paisa between players.
    def split(paise, one):
        if one.get("parts"):
            return _in_proportion(paise, one["parts"])
        return _equal(paise, one.get("positions") or [])

    for one in lines.values():
        for place, part in split(one["paise"], one).items():
            owed[place] += part
            ate[place] += part if one["kind"] == "food" else 0
        people = one.get("positions") or []
        mine = split(one["paise"], one)
        needs = {p: max(0, mine[p] - split(one["done"].get(p, 0), one)[p]) for p in people}
        # Money nobody is named for lowers what everyone still has to pay.
        one["left"] = (_in_proportion(one["unpaid"], needs) if one["done"] and one["unpaid"] > 0 and sum(needs.values()) > 0
                       else split(one["unpaid"], one))
        for place, part in one["left"].items():
            left[place] += part

    friends = {}
    for place, friend in who_pays(leaves).items():
        if friend in left and place in left and left[place] > 0:
            friends.setdefault(friend, {})[place] = left[place]
    for friend, covered in friends.items():
        for place, paise in covered.items():
            left[friend] += paise
            left[place] = 0
    return {"lines": list(lines.values()), "owed": owed, "ate": ate, "left": left, "total": total, "due": due,
            "joins": joins, "leaves": leaves, "covering": friends}


def build(bookings, transactions, players, state, ended_at=None):
    """Pure. bookings: [{id, start, end, details}] in order; players: session_players.player_slots()."""
    bill = shares(bookings, transactions, players)
    owed, ate, left, joins = bill["owed"], bill["ate"], bill["left"], bill["joins"]
    last = {e["position"]: e for e in bill["leaves"]}
    out_early = {p: e for p, e in last.items() if not e.get("returned_at")}
    pays = who_pays(bill["leaves"])
    came = {p: j["at"] for j in joins for p in j["places"] if j["at"]}
    gone = set()
    for booking in bookings:
        released = {str(c) for c in booking["details"].get("released_console_ids") or []}
        for seat in booking["details"].get("member_console_map") or []:
            if isinstance(seat, dict) and str(seat.get("console_id")) in released:
                gone.add(seat.get("member_position"))
    start, booked_end = bookings[0]["start"], max(b["end"] for b in bookings)
    out = None if state != "ended" else max(ended_at or booked_end, start)

    def left_early(place):
        leave = out_early.get(place)
        if not leave:
            return {}
        return {"state": "ended", "check_out": _clock(_moment(leave.get("left_at"))), "left_early": True,
                "paid_by": pays.get(place)}

    return {
        "booking_ids": [b["id"] for b in bookings],
        "state": state,
        "start": _clock(start), "booked_end": _clock(booked_end), "ended_at": _clock(out),
        "players": [{**{k: p.get(k) for k in ("position", "name", "phone", "is_captain")},
                     "check_in": _clock(came.get(p["position"]) or start), "check_out": _clock(out),
                     "joined_later": p["position"] in came,
                     "state": "ended" if state == "playing" and p["position"] in gone else state,
                     "amount": owed[p["position"]] / 100, "food": ate[p["position"]] / 100,
                     "due": left[p["position"]] / 100,
                     "paying_for": [{"position": place, "amount": paise / 100}
                                    for place, paise in bill["covering"].get(p["position"], {}).items()],
                     **left_early(p["position"])} for p in players],
        "lines": [{**{k: v for k, v in one.items() if k not in ("paise", "unpaid", "rows", "done", "left", "parts")}, "amount": one["paise"] / 100,
                   **({"parts": [{"position": p, "amount": a / 100} for p, a in _in_proportion(one["paise"], one["parts"]).items()]}
                      if one.get("parts") else {})}
                  for one in bill["lines"]],
        "total": bill["total"] / 100, "due": bill["due"] / 100,
    }


def charges_of(vendor_id, ids):
    return [dict(row) for row in db.session.execute(text("""SELECT id,booking_id,booking_type,settlement_status,mode_of_payment,
            amount,total_with_tax,meals_amount,reference_id,created_at FROM transactions
        WHERE booking_id = ANY(:ids) AND vendor_id=:v"""), {"ids": list(ids), "v": int(vendor_id)}).mappings()]


def visit_breakdown(vendor_id, booking_id, with_ids=()):
    """The visit of booking_id, or None when it is not this cafe's.

    A running session finds its own extensions; for an ended one the caller names
    the other bookings of the visit (with_ids). Other cafes' and other gamers'
    bookings are left out."""
    from models.booking import Booking
    from services.overtime_quote import _span
    from services.session_players import PlayersError, captain_of, load, member_rows, player_count, player_slots

    ids = {int(booking_id), *[int(i) for i in with_ids]}
    try:
        visit = load(vendor_id, booking_id)
    except PlayersError:
        return None
    user_id = visit["booking"].user_id
    if visit["status"] in ("current", "upcoming"):
        ids.update(visit["ids"])
    rows = db.session.execute(text(f"""SELECT book_id,date,start_time,end_time,book_status FROM VENDOR_{int(vendor_id)}_DASHBOARD
        WHERE book_id = ANY(:ids) AND user_id=:u"""), {"ids": sorted(ids), "u": user_id}).mappings().all()
    spans, status = {}, {}
    for row in rows:
        if not (row["date"] and row["start_time"] and row["end_time"]):
            continue
        start, end = _span(row["date"], row["start_time"], row["end_time"])
        known = spans.get(int(row["book_id"]))
        spans[int(row["book_id"])] = (min(start, known[0]), max(end, known[1])) if known else (start, end)
        known = str(row["book_status"] or "").lower()
        status[int(row["book_id"])] = "current" if status.get(int(row["book_id"])) == "current" else known
    if int(booking_id) not in spans:
        return None
    details = {b.id: details_of(b.squad_details) for b in Booking.query.filter(Booking.id.in_(list(spans))).all()}
    bookings = sorted(({"id": i, "start": s, "end": e, "details": details.get(i) or {}} for i, (s, e) in spans.items()),
                      key=lambda b: (b["start"], b["id"]))
    # Another session of the same gamer that day is not part of this visit.
    at = next(i for i, b in enumerate(bookings) if b["id"] == int(booking_id))
    first = last = at
    while first and bookings[first]["start"] - bookings[first - 1]["end"] <= SAME_SITTING:
        first -= 1
    while last + 1 < len(bookings) and bookings[last + 1]["start"] - bookings[last]["end"] <= SAME_SITTING:
        last += 1
    bookings = bookings[first:last + 1]
    ids = [b["id"] for b in bookings]
    statuses = {status[i] for i in ids}
    state = "playing" if "current" in statuses else "upcoming" if "upcoming" in statuses else "ended"
    stops = []
    for booking in bookings:
        early = booking["details"].get("early_release")
        stop = (early.get("ended_at") if isinstance(early, dict) else None) or booking["details"].get("released_at")
        stops.append(_moment(stop) if stop else None)
    members = member_rows(ids, int(booking_id))
    players = player_slots(max(player_count(b["details"]) for b in bookings), members, captain_of(user_id))
    result = build(bookings, charges_of(vendor_id, ids), players, state, max((s for s in stops if s), default=None))
    result["extra_now"] = _running_extra(vendor_id, visit, result["players"]) if state == "playing" else None
    return result


def _running_extra(vendor_id, visit, players):
    """Extra time played so far and not on the bill yet: {minutes, amount}, with each player's part
    as ``extra`` on their line. Kept out of the totals, because End session is what charges it."""
    from controllers.booking_controller import calculate_gst_breakdown
    from services.overtime_quote import ist_now, player_parts
    from services.player_checkout import running_extra
    extra = running_extra(vendor_id, visit, ist_now())
    if not extra:
        return None
    paise = int(round(calculate_gst_breakdown(vendor_id, extra["amount"])["total_with_tax"] * 100))
    parts = player_parts(extra, paise)
    for player in players:
        player["extra"] = parts.get(player["position"], 0) / 100
    return {"minutes": (extra["overtime_seconds"] + 30) // 60, "amount": paise / 100}
