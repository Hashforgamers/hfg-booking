"""Players of a running session: who is playing, and friends who join part-way.

Pricing rule for friends who join (one place, used by the quote and the charge):

* The join costs price(group after) - price(group before) for the whole visit,
  on the rate card the visit was booked with. A visit is the back-to-back run
  of bookings shown as one session on the floor.
* "whole" charges that difference in full. "remaining" charges the share of it
  for the minutes left when they joined, in whole rupees (half up).
* Extra controllers are added when the rate does not already include them.

Every join is kept in squad_details["player_joins"] with its transactions and
the window it paid for, so an early end or a pay-later bill counts only that
window (services.early_release, services.played_time).
"""
import json
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import text

from db.extensions import db
from services.player_joins import REMAINING, WHOLE, details_of, gone, join_windows, joins_of

CHARGE_MODES = (WHOLE, REMAINING)
PAYMENTS = ("pay_at_cafe", "cash", "upi", "card", "monthly_credit")
MAX_CUSTOM_AMOUNT = 100000
RUPEE = Decimal("1")


class PlayersError(Exception):
    def __init__(self, message, status=400, code="invalid", **details):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details


# --------------------------------------------------------------------- pure


def rupees(value):
    return int(Decimal(str(value)).quantize(RUPEE, rounding=ROUND_HALF_UP))


def player_count(details):
    details = details_of(details)
    try:
        return max(1, int(details.get("player_count") or details.get("playerCount") or 1))
    except (TypeError, ValueError):
        return 1


def clean_friends(raw):
    """Names (required) and phones (optional) of the friends joining."""
    if not isinstance(raw, list) or not raw:
        raise PlayersError("Add at least one player.")
    friends = []
    for row in raw:
        row = row if isinstance(row, dict) else {}
        name = " ".join(str(row.get("name") or "").split())[:120]
        if not name:
            raise PlayersError("Enter a name for every player who joined.", code="name_required")
        friends.append({"name": name, "phone": clean_phone(row.get("phone"))})
    return friends


def clean_phone(value):
    phone = str(value or "").strip()[:32]
    if phone and not 10 <= sum(c.isdigit() for c in phone) <= 15:
        raise PlayersError("Enter a 10-digit mobile number, or leave it empty.", code="invalid_phone")
    return phone


def player_slots(count, rows, captain=None):
    """One entry per player. name is None where nobody recorded it."""
    captain = captain or {}
    known = {int(r["member_position"]): r for r in rows}
    slots = []
    for position in range(1, max(count, max(known, default=1)) + 1):
        row = known.get(position) or {}
        name = str(row.get("name_snapshot") or "").strip() or None
        phone = str(row.get("phone_snapshot") or "").strip() or None
        if position == 1:
            name, phone = name or captain.get("name"), phone or captain.get("phone")
        slots.append({"position": position, "name": name, "phone": phone, "is_captain": position == 1,
                      "user_id": row.get("member_user_id") or (captain.get("user_id") if position == 1 else None)})
    return slots


def remaining_minutes(start, end, joined):
    """Whole minutes left from joined; a started minute is not charged to the gamer."""
    return max(0, int((end - max(joined, start)).total_seconds() // 60))


def share(amount, minutes, total_minutes):
    if total_minutes <= 0 or minutes <= 0:
        return 0
    return rupees(Decimal(str(amount)) * min(minutes, total_minutes) / total_minutes)


def pick_card(cards, minutes, before, after, charged, stored):
    """(card, price_before, price_after) of the rate the visit was booked on.

    The stored card wins. Without one (older squad bookings did not keep it), the
    card whose price for the current group is what the visit was charged, else
    the cheapest card that prices both group sizes.
    """
    from services.extra_play_pricing import card_quote
    priced = []
    for card in cards:
        old, new = (card_quote(card["definition"], minutes, n) for n in (before, after))
        if new is None:
            continue
        if old is None:
            # A group size the card has no rule for: the visit's own charge is its price.
            if not stored or charged is None:
                continue
            old = Decimal(str(charged))
        priced.append((card, old, new))
    if not priced:
        return None
    if not stored and charged is not None:
        same = [p for p in priced if abs(p[1] - Decimal(str(charged))) <= 1]
        priced = same or priced
    return min(priced, key=lambda p: p[2] - p[1])


def members_payload(rows):
    """squad_details["members"]: the named players besides the captain."""
    return [{"name": r["name_snapshot"], "phone": r["phone_snapshot"] or ""}
            for r in sorted(rows, key=lambda r: r["member_position"])
            if int(r["member_position"]) > 1 and r["name_snapshot"]]


# ----------------------------------------------------------------- database


def _iso(moment):
    return moment.isoformat()


def load(vendor_id, booking_id, lock=False):
    """Everything about the visit a join needs. lock=True holds its bookings."""
    from models.booking import Booking
    from models.availableGame import AvailableGame
    from services.early_release import EarlyReleaseError, _chain
    booking = (Booking.query.join(AvailableGame, AvailableGame.id == Booking.game_id)
               .filter(Booking.id == int(booking_id), AvailableGame.vendor_id == int(vendor_id)).first())
    if not booking:
        raise PlayersError("Booking not found for this cafe.", 404, "not_found")
    row = db.session.execute(text(f"""SELECT console_id,book_status FROM VENDOR_{int(vendor_id)}_DASHBOARD
        WHERE book_id=:b ORDER BY CASE WHEN book_status='current' THEN 0 ELSE 1 END LIMIT 1"""),
        {"b": booking.id}).mappings().first()
    if not row:
        raise PlayersError("Booking not found for this cafe.", 404, "not_found")
    try:
        start, end, seconds, ids = _chain(db.session, vendor_id, booking, row["console_id"])
    except EarlyReleaseError as error:
        raise PlayersError(str(error), error.status, "not_found")
    if lock:
        db.session.execute(text("SELECT id FROM bookings WHERE id = ANY(:ids) ORDER BY id FOR UPDATE"), {"ids": ids}).all()
        db.session.refresh(booking)
        if db.session.execute(text(f"""SELECT book_status FROM VENDOR_{int(vendor_id)}_DASHBOARD WHERE book_id=:b
                ORDER BY CASE WHEN book_status='current' THEN 0 ELSE 1 END LIMIT 1"""), {"b": booking.id}).scalar() != row["book_status"]:
            raise PlayersError("This session just changed. Refresh and try again.", 409, "changed")
    all_details = [details_of(d) for d in db.session.execute(
        text("SELECT squad_details FROM bookings WHERE id = ANY(:ids)"), {"ids": ids}).scalars()]
    game = db.session.get(AvailableGame, booking.game_id)
    left = set().union(*(gone(d) for d in all_details)) if all_details else set()
    count = max([player_count(d) for d in all_details] + [int(r["member_position"]) for r in member_rows(ids, booking.id)] + [1])
    return {"booking": booking, "game": game, "status": row["book_status"], "console_id": row["console_id"],
            "start": start, "end": end, "minutes": int(round(seconds / 60.0)), "ids": ids,
            "details": details_of(booking.squad_details), "all_details": all_details,
            # Everyone who ever played, who of them checked out early, and how many are playing now.
            "count": count, "gone": left, "playing": max(1, count - len(left))}


def member_rows(booking_ids, preferred=None):
    """The visit's players. Its bookings hold the same list, except parts extended before
    extensions carried the group, so the booking that names the most players is read."""
    by_booking = {}
    for row in db.session.execute(text("""SELECT booking_id,member_position,member_user_id,name_snapshot,phone_snapshot
            FROM booking_squad_members WHERE booking_id = ANY(:ids) ORDER BY booking_id,member_position,id"""),
            {"ids": list(booking_ids)}).mappings():
        by_booking.setdefault(int(row["booking_id"]), {})[int(row["member_position"])] = dict(row)
    if not by_booking:
        return []
    best = max(by_booking, key=lambda b: (sum(bool(r["name_snapshot"]) for r in by_booking[b].values()), b == preferred, -b))
    return list(by_booking[best].values())


def copy_members(vendor_id, from_ids, booking_id, to_id):
    """Give an extension the same players, at the same positions, edited names included."""
    from models.bookingSquadMember import BookingSquadMember
    rows = member_rows([i for i in from_ids if i != to_id], booking_id)
    if rows:
        BookingSquadMember.query.filter_by(booking_id=to_id).delete()
        for row in rows:
            _save_member([to_id], int(row["member_position"]), row["name_snapshot"], row["phone_snapshot"], row["member_user_id"])
        main = next((r["name_snapshot"] for r in rows if int(r["member_position"]) == 1), None)
        if main:
            _show_name(vendor_id, [to_id], main)


def captain_of(user_id):
    row = db.session.execute(text("""SELECT u.id user_id,u.name,
            (SELECT c.phone FROM contact_info c WHERE c.parent_id=u.id AND c.parent_type='user' ORDER BY c.id DESC LIMIT 1) phone
        FROM users u WHERE u.id=:u"""), {"u": user_id}).mappings().first()
    if not row:
        return {}
    from services.walkin_contact import is_placeholder_phone
    return dict(row, phone=None if is_placeholder_phone(row["phone"]) else row["phone"])


def roster(visit):
    return player_slots(visit["count"], member_rows(visit["ids"], visit["booking"].id), captain_of(visit["booking"].user_id))


def session_players(vendor_id, booking):
    """Player slots for the booking details card; never raises for an ended booking."""
    return player_slots(player_count(booking.squad_details), member_rows([booking.id]), captain_of(booking.user_id))


def _limits(vendor_id, visit):
    """(most players this station takes, why nobody can be added)."""
    from controllers import booking_controller as bc
    name = visit["game"].game_name or ""
    caps = bc._resolve_console_capabilities(name, vendor_id=vendor_id)
    if visit["status"] not in ("current", "upcoming"):
        return visit["count"], "This session has ended."
    if not caps.get("supports_multiplayer"):
        return visit["count"], f"{name} is for one player at a time."
    if bc._requires_multi_console_units(name, vendor_id=vendor_id):
        return visit["count"], "Each player needs their own PC. Start a new session for the friend."
    most = bc._max_players_for_console(name, policy=bc._load_squad_pricing_policy(vendor_id), vendor_id=vendor_id)
    return most, None if visit["playing"] < most else f"This station takes up to {most} players."


def _charged_base(visit, vendor_id):
    """What the visit's gaming was charged before discounts, without earlier joins."""
    joined = sorted({t for d in visit["all_details"] for t in join_windows(d)})
    rows = db.session.execute(text("""SELECT id,base_amount FROM transactions WHERE booking_id = ANY(:ids) AND vendor_id=:v
          AND lower(COALESCE(booking_type,'')) NOT IN ('extra','additional_meals','extra_controller','settlement_waive_off',
              'early_release_credit','early_release_refund')
          AND lower(COALESCE(settlement_status,'')) NOT IN ('cancelled','canceled','refunded','reversed','rejected')"""),
        {"ids": visit["ids"], "v": int(vendor_id)}).mappings().all()
    base = sum((Decimal(str(r["base_amount"] or 0)) for r in rows if r["id"] not in joined), Decimal(0))
    # Earlier joins at their full price: the group as it stands now.
    return base + sum((Decimal(str(j.get("group_price") or 0)) for d in visit["all_details"] for j in joins_of(d)), Decimal(0))


def _cards(vendor_id, visit):
    """(cards that may price the visit, whether they are the one it was booked on)."""
    from services import extra_play_pricing as epp
    from services.overtime_quote import load_rate_cards
    desk = next((d["desk_pricing"] for d in [visit["details"], *visit["all_details"]]
                 if isinstance(d.get("desk_pricing"), dict) and d["desk_pricing"].get("profile")), {})
    if desk.get("profile"):
        # The visit keeps its own card, even when the cafe has since switched it off.
        row = db.session.execute(text("""SELECT profile,revision,definition,rates FROM desk_rate_cards
            WHERE vendor_id=:v AND game_id=:g AND profile=:p"""),
            {"v": vendor_id, "g": visit["game"].id, "p": desk["profile"]}).mappings().first()
        if row:
            return [dict(row, definition=epp.resolve_definition(row))], True
    mode, cards = load_rate_cards(db.session, vendor_id, visit["game"].id)
    return epp.candidate_cards(cards, pricing_mode=mode, game_title=desk.get("selected_game") or "",
                               console_id=visit["console_id"]), False


def _controller_part(vendor_id, visit, before, after, minutes):
    from controllers import booking_controller as bc
    first = bc.calculate_extra_controller_fare(vendor_id, visit["game"].id, max(0, before - 1), minutes)
    then = bc.calculate_extra_controller_fare(vendor_id, visit["game"].id, max(0, after - 1), minutes)
    if then is None:
        return None
    return max(0, rupees(Decimal(str(then)) - Decimal(str(first or 0))))


def price(vendor_id, visit, add, joined):
    """Both ways to charge `add` friends who joined at `joined`."""
    from controllers import booking_controller as bc
    before, after, total = visit["playing"], visit["playing"] + add, visit["minutes"]
    minutes_left = min(total, remaining_minutes(visit["start"], visit["end"], joined))
    gross, rate, missing = Decimal(0), None, None
    cards, stored = _cards(vendor_id, visit)
    if cards:
        picked = pick_card(cards, total, before, after, _charged_base(visit, vendor_id), stored)
        if picked:
            card, old, new = picked
            gross = max(Decimal(0), new - old)
            rate = {"name": card["definition"].get("name"), "profile": card.get("profile"),
                    "price_before": float(old), "price_after": float(new)}
        else:
            missing = f"No rate covers {after} players for {total} minutes. Enter the amount to charge."
    included = bool(rate and next(c for c in cards if c.get("profile") == rate["profile"])["definition"].get("controllers_included"))
    controllers = {WHOLE: 0, REMAINING: 0}
    if not missing and not included and bc.is_controller_pricing_supported(visit["game"].game_name, vendor_id=vendor_id):
        parts = {WHOLE: _controller_part(vendor_id, visit, before, after, total),
                 REMAINING: _controller_part(vendor_id, visit, before, after, minutes_left) if minutes_left else 0}
        if None in parts.values():
            # With a rate card the group price is known; without one nothing prices the extra player.
            if not rate:
                missing = "No price is set for more players on this device. Enter the amount to charge."
        else:
            controllers = parts
    percent = 0
    for details in visit["all_details"]:
        member = details.get("membership")
        if isinstance(member, dict):
            percent = max(percent, int(member.get("gaming_percent") or 0))

    def option(mode):
        minutes = total if mode == WHOLE else minutes_left
        gaming = rupees(gross) if mode == WHOLE else share(gross, minutes, total)
        discount = min(gaming, rupees(Decimal(gaming) * percent / 100))
        start = visit["start"] if mode == WHOLE else visit["end"] - timedelta(minutes=minutes)
        return {"charge_mode": mode, "gaming": gaming, "controllers": controllers[mode], "discount": discount,
                "amount": gaming - discount + controllers[mode], "minutes": minutes,
                "from": _iso(start), "until": _iso(visit["end"])}

    options = {WHOLE: option(WHOLE)}
    if visit["status"] == "current" and 0 < minutes_left < total:
        options[REMAINING] = option(REMAINING)
    return {"add": add, "players_before": before, "players_after": after, "joined_at": _iso(joined),
            "rate": rate, "price_missing": missing, "member_discount_percent": percent,
            "group_price": float(gross), "options": options}


def joined_moment(visit, value, now):
    """When the friends joined: now, or an earlier minute of this visit."""
    from services.overtime_quote import OvertimeError, parse_played_until
    if visit["status"] != "current":
        return visit["start"]
    try:
        moment = parse_played_until(value) or now
    except OvertimeError:
        raise PlayersError("Choose the time they joined.")
    if moment > now + timedelta(minutes=1):
        raise PlayersError("The joining time can't be in the future.", code="invalid_joined_at")
    return max(visit["start"], min(moment, now))


def overview(vendor_id, booking_id, add=None, joined_at=None, now=None):
    from services.overtime_quote import ist_now
    now = now or ist_now()
    visit = load(vendor_id, booking_id)
    most, blocked = _limits(vendor_id, visit)
    result = {"booking_id": visit["booking"].id, "booking_ids": visit["ids"], "status": visit["status"],
              "player_count": visit["count"], "players": roster(visit), "max_players": most,
              "can_add": blocked is None, "blocked_reason": blocked,
              "booked_start": _iso(visit["start"]), "booked_end": _iso(visit["end"]), "server_time": _iso(now),
              "joins": [_public_join(j) for d in visit["all_details"] for j in joins_of(d)], "quote": None}
    if add and blocked is None:
        if visit["playing"] + add > most:
            raise PlayersError(f"This station takes up to {most} players.", 409, "too_many_players", max_players=most)
        result["quote"] = price(vendor_id, visit, add, joined_moment(visit, joined_at, now))
    return result


def _public_join(join):
    return {k: join.get(k) for k in ("names", "charge_mode", "amount", "payment", "joined_at", "from", "until", "staff_name")}


def _write_details(booking_ids, change):
    for row in db.session.execute(text("SELECT id,squad_details FROM bookings WHERE id = ANY(:ids) ORDER BY id"),
                                  {"ids": list(booking_ids)}).mappings().all():
        details = details_of(row["squad_details"])
        change(int(row["id"]), details)
        db.session.execute(text("UPDATE bookings SET squad_details=CAST(:d AS json) WHERE id=:id"),
                           {"d": json.dumps(details, default=str), "id": row["id"]})


def _save_member(booking_ids, position, name, phone, user_id):
    from models.bookingSquadMember import BookingSquadMember
    for booking_id in booking_ids:
        row = BookingSquadMember.query.filter_by(booking_id=booking_id, member_position=position).first()
        if not row:
            row = BookingSquadMember(booking_id=booking_id, member_position=position, is_captain=position == 1)
            db.session.add(row)
        row.name_snapshot, row.phone_snapshot, row.member_user_id = name[:255], (phone or "")[:50], user_id


def _transaction(vendor_id, visit, user, actor, payment, kind, gaming=0, discount=0, controllers=0):
    from controllers import booking_controller as bc
    from models.transaction import Transaction
    amount = float(gaming - discount + controllers)
    use_case = bc.normalize_payment_use_case(payment, actor["source_channel"])
    gst = bc.calculate_gst_breakdown(vendor_id, amount)
    now = datetime.utcnow()
    row = Transaction(
        booking_id=visit["booking"].id, vendor_id=vendor_id, user_id=visit["booking"].user_id,
        booked_date=bc.resolve_booking_booked_date(visit["booking"]), booking_date=now.date(), booking_time=now.time(),
        user_name=user.name if user else "Gamer", original_amount=float(gaming + controllers),
        discounted_amount=float(discount), amount=amount, mode_of_payment=payment, payment_use_case=use_case,
        booking_type=kind, settlement_status=bc.resolve_settlement_status(use_case),
        source_channel=actor["source_channel"], initiated_by_staff_id=actor["staff_id"],
        initiated_by_staff_name=actor["staff_name"], initiated_by_staff_role=actor["staff_role"],
        base_amount=float(gaming), meals_amount=0.0, controller_amount=float(controllers), waive_off_amount=float(discount),
        app_fee_amount=float(bc.resolve_app_fee_amount(amount, {}, source_channel=actor["source_channel"]) or 0.0),
        taxable_amount=gst["taxable_amount"], gst_rate=gst["gst_rate"], cgst_amount=gst["cgst_amount"],
        sgst_amount=gst["sgst_amount"], igst_amount=gst["igst_amount"], total_with_tax=gst["total_with_tax"])
    db.session.add(row)
    db.session.flush()
    return row


def _charge_credit(vendor_id, visit, actor, transactions, amount):
    from controllers import booking_controller as bc
    from models.monthlyCredit import MonthlyCreditAccount, MonthlyCreditLedger
    from services.staff_family import credit_note, for_booking
    family = for_booking(vendor_id, visit["booking"].id)
    account = MonthlyCreditAccount.query.filter_by(
        vendor_id=vendor_id, user_id=family["credit_user_id"] if family else visit["booking"].user_id,
        is_active=True).with_for_update().first()
    if not account:
        raise PlayersError(f"{family['staff_name'] if family else 'This gamer'} has no active credit account. "
                           "Open one first, or choose another payment.", 400, "no_credit_account")
    limit = bc.validate_monthly_credit_capacity(account, amount)
    if limit:
        raise PlayersError(limit["message"], 400, "credit_limit", available_credit=limit["available_credit"])
    for row in transactions:
        db.session.add(MonthlyCreditLedger(
            account_id=account.id, transaction_id=row.id, entry_type="charge", amount=row.amount,
            description=f"Players joined #{visit['booking'].id}{credit_note(family)}"[:255], booked_date=row.booked_date,
            due_date=bc.compute_credit_due_date(row.booked_date, account.billing_cycle_day),
            source_channel=actor["source_channel"], staff_id=actor["staff_id"], staff_name=actor["staff_name"]))
    account.outstanding_amount = float(account.outstanding_amount or 0) + amount


def _custom_amount(value):
    try:
        number = Decimal(str(value))
    except Exception:
        raise PlayersError("Enter the amount to charge.", code="amount_required")
    if isinstance(value, bool) or not number.is_finite() or number != number.to_integral_value() or not 0 <= number <= MAX_CUSTOM_AMOUNT:
        raise PlayersError("Enter the amount in whole rupees.", code="amount_required")
    return int(number)


def add_players(vendor_id, booking_id, data, actor, now=None):
    """Add friends to the visit and record what they pay. The caller commits."""
    from controllers import booking_controller as bc
    from models.user import User
    from services.overtime_quote import ist_now
    now = now or ist_now()
    friends = clean_friends(data.get("players"))
    mode = str(data.get("charge_mode") or "").strip().lower()
    if mode not in CHARGE_MODES:
        raise PlayersError("Choose whole slot or only the time left.", code="charge_mode_required")
    payment = str(data.get("payment") or "").strip().lower()
    if payment not in PAYMENTS:
        raise PlayersError("Choose how they pay.", code="payment_required")
    request_id = str(data.get("request_id") or "").strip()[:80]
    if not request_id:
        raise PlayersError("Refresh the page and try again.", code="request_id_required")

    visit = load(vendor_id, booking_id, lock=True)
    for details in visit["all_details"]:
        for join in joins_of(details):
            if join.get("request_id") == request_id:  # a retried click: already saved and charged once
                return {"join": _public_join(join), "transaction_ids": join.get("transaction_ids") or [],
                        "already_recorded": True, "player_count": visit["count"], "players": roster(visit)}
    most, blocked = _limits(vendor_id, visit)
    if blocked:
        raise PlayersError(blocked, 409, "cannot_add")
    if visit["playing"] + len(friends) > most:
        raise PlayersError(f"This station takes up to {most} players.", 409, "too_many_players", max_players=most)
    joined = joined_moment(visit, data.get("joined_at"), now)
    quote = price(vendor_id, visit, len(friends), joined)
    option = quote["options"].get(mode)
    if not option:
        raise PlayersError("No booked time is left to charge. Extend the session first, or charge the whole slot.",
                           409, "no_time_left")
    option = dict(option)
    if quote["price_missing"]:
        option.update(gaming=_custom_amount(data.get("amount")), controllers=0, discount=0)
        option["amount"] = option["gaming"]
        quote["group_price"] = float(option["gaming"])
    elif data.get("expected_amount") is None or rupees(data["expected_amount"]) != option["amount"]:
        raise PlayersError(f"The amount is now ₹{option['amount']}. Check it and confirm again.", 409, "price_changed", quote=quote)

    user = db.session.get(User, visit["booking"].user_id) if visit["booking"].user_id else None
    kind = "pay_at_cafe" if payment == "pay_at_cafe" else "direct"
    rows = []
    if option["gaming"]:
        rows.append(_transaction(vendor_id, visit, user, actor, payment, kind, gaming=option["gaming"], discount=option["discount"]))
    if option["controllers"]:
        rows.append(_transaction(vendor_id, visit, user, actor, payment, "extra_controller", controllers=option["controllers"]))
    if payment == "monthly_credit" and option["amount"]:
        _charge_credit(vendor_id, visit, actor, rows, option["amount"])

    before, after = visit["count"], visit["count"] + len(friends)  # places on the list, those who left included
    captain = captain_of(visit["booking"].user_id)
    if not any(int(r["member_position"]) == 1 for r in member_rows(visit["ids"], visit["booking"].id)):
        _save_member(visit["ids"], 1, captain.get("name") or "Captain", captain.get("phone"), visit["booking"].user_id)
    for position, friend in enumerate(friends, start=before + 1):
        _save_member(visit["ids"], position, friend["name"], friend["phone"],
                     bc._resolve_or_create_squad_member_user(friend["name"], friend["phone"]))
    db.session.flush()

    members = member_rows(visit["ids"], visit["booking"].id)
    game_name = visit["game"].game_name or ""
    included = bool(quote["rate"]) and not option["controllers"]
    join = {"request_id": request_id, "names": [f["name"] for f in friends],
            "positions": list(range(before + 1, after + 1)), "players_before": before, "players_after": after,
            "charge_mode": mode, "joined_at": _iso(joined), "from": option["from"], "until": option["until"],
            "gaming": option["gaming"], "controllers": option["controllers"], "discount": option["discount"],
            "amount": option["amount"], "group_price": quote["group_price"], "payment": payment,
            "rate_name": (quote["rate"] or {}).get("name"), "transaction_ids": [int(r.id) for r in rows],
            "staff_name": actor.get("staff_name"), "recorded_at": datetime.utcnow().isoformat() + "Z"}

    def change(row_id, details):
        details.update(enabled=True, player_count=after, members=members_payload(members),
                       member_user_ids=[int(m["member_user_id"]) for m in members if m["member_user_id"]])
        details.setdefault("console_group", bc._resolve_console_group(game_name, vendor_id=vendor_id))
        details.setdefault("pricing_mode", bc._resolve_squad_pricing_mode(game_name, vendor_id=vendor_id))
        details.setdefault("max_players_for_console", most)
        if not included:
            details["applied_extra_controller_qty"] = max(int(details.get("applied_extra_controller_qty") or 0), after - 1)
        desk = details.get("desk_pricing")
        if isinstance(desk, dict) and desk.get("slot_base_amount") is not None and len(visit["ids"]) == 1:
            # What this group's booked time costs in full: overtime is priced on top of it.
            details["desk_pricing"] = dict(desk, slot_base_amount=round(float(desk["slot_base_amount"]) + quote["group_price"], 2))
        if row_id == visit["booking"].id:
            details["player_joins"] = joins_of(details) + [join]
            if len(friends) == 1 and payment != "pay_at_cafe" and option["amount"]:
                # The friend's own payment, shown under their name on the bill.
                from services import player_payments
                details[player_payments.KEY] = player_payments.entries(row_id, details) + [{
                    "booking_id": row_id, "player": after, "name": friends[0]["name"], "mode": payment,
                    "amount": round(sum(float(r.total_with_tax or r.amount or 0) for r in rows), 2), "at": join["recorded_at"]}]

    _write_details(visit["ids"], change)
    db.session.flush()
    db.session.expire_all()
    visit["count"] = after
    return {"join": _public_join(join), "transaction_ids": join["transaction_ids"], "already_recorded": False,
            "player_count": after, "players": roster(visit)}


def edit_player(vendor_id, booking_id, position, data):
    """Fill in or correct the name and phone of a player already in the visit.

    The main gamer (position 1) is changed for this visit only: what the floor shows
    for the session. Their Hash account, credit and wallet stay theirs.
    """
    from controllers import booking_controller as bc
    [player] = clean_friends([data])
    visit = load(vendor_id, booking_id, lock=True)
    if not 1 <= position <= visit["count"]:
        raise PlayersError("Choose one of the players in this session.", 404, "not_found")
    main_user = visit["booking"].user_id
    if position > 1 and not any(int(r["member_position"]) == 1 for r in member_rows(visit["ids"], visit["booking"].id)):
        captain = captain_of(main_user)
        _save_member(visit["ids"], 1, captain.get("name") or "Captain", captain.get("phone"), main_user)
    _save_member(visit["ids"], position, player["name"], player["phone"], main_user if position == 1 else
                 bc._resolve_or_create_squad_member_user(player["name"], player["phone"]))
    if position == 1:
        _show_name(vendor_id, visit["ids"], player["name"])
    db.session.flush()
    members = member_rows(visit["ids"], visit["booking"].id)

    def change(_row_id, details):
        if visit["count"] > 1:
            details.update(members=members_payload(members),
                           member_user_ids=[int(m["member_user_id"]) for m in members if m["member_user_id"]])
        # A PC group shows each player's name on their own station.
        stations = details.get("member_console_map")
        if isinstance(stations, list):
            details["member_console_map"] = [dict(row, member_name=player["name"])
                                             if isinstance(row, dict) and row.get("member_position") == position else row for row in stations]

    _write_details(visit["ids"], change)
    db.session.expire_all()
    return {"player_count": visit["count"], "players": roster(visit)}


def _show_name(vendor_id, booking_ids, name):
    db.session.execute(text(f"UPDATE VENDOR_{int(vendor_id)}_DASHBOARD SET username=:n WHERE book_id = ANY(:ids)"),
                       {"n": name, "ids": list(booking_ids)})
