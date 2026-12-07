"""Exact session price from the desk's standard rate cards, for the app and kiosk.

Read only. The app and kiosk add up one price per slot today, so a card with
duration tiers (1h ₹100, 2h ₹180, 3h ₹270) is charged 3 x ₹100 there. This
prices the whole session once, the way the desk does:

* rate cards count only when the device is on rate-card pricing at the desk
  (desk_pricing_settings.mode = 'variants'), like the desk;
* game rates (a card with game_variant) never apply: the app and kiosk can't
  pick a game;
* of the standard cards that price this length and group size, the cheapest
  wins (what the desk preselects, hash-dashboard resolveSessionRate);
* rule matching and rounding are services.desk_pricing.quote;
* with no matching card the total is the sum of today's slot prices.

Nothing here is used by create_order or any other existing endpoint yet.
"""
from datetime import date as date_type, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from services.desk_pricing import game_rate_key, quote

CENT = Decimal("0.01")


def slot_minutes(slot):
    start = datetime.combine(date_type.min, slot.start_time)
    end = datetime.combine(date_type.min, slot.end_time)
    seconds = (end - start).seconds or 86400  # end <= start: the slot runs past midnight
    return seconds // 60


def order_slots(slots, slot_ids):
    """The chosen slots as one back-to-back run, in play order."""
    by_id = {slot.id: slot for slot in slots}
    if len(set(slot_ids)) != len(slot_ids):
        raise ValueError("Each slot can be chosen once.")
    missing = [sid for sid in slot_ids if sid not in by_id]
    if missing:
        raise ValueError("Slot not found for this device: " + ", ".join(str(sid) for sid in missing))
    chosen = [by_id[sid] for sid in slot_ids]
    ends = {slot.end_time for slot in chosen}
    firsts = [slot for slot in chosen if slot.start_time not in ends]
    if len(chosen) > 1 and len(firsts) != 1:
        raise ValueError("Choose slots that follow each other with no gap.")
    run = [firsts[0] if firsts else chosen[0]]
    left = [slot for slot in chosen if slot is not run[0]]
    while left:
        following = [slot for slot in left if slot.start_time == run[-1].end_time]
        if len(following) != 1:
            raise ValueError("Choose slots that follow each other with no gap.")
        run.append(following[0])
        left.remove(following[0])
    return run


def slots_from_start(slots, start_time, count=None, minutes=None):
    """Back-to-back slots from start_time: `count` of them, or enough to cover `minutes` exactly."""
    starting = [slot for slot in slots if slot.start_time == start_time]
    if len(starting) != 1:
        raise ValueError("No slot starts at this time for this device.")
    run, covered = [starting[0]], slot_minutes(starting[0])
    while (count is not None and len(run) < count) or (minutes is not None and covered < minutes):
        following = [slot for slot in slots if slot.start_time == run[-1].end_time and slot not in run]
        if len(following) != 1:
            raise ValueError("Not enough back-to-back slots from this start time.")
        run.append(following[0])
        covered += slot_minutes(following[0])
    if minutes is not None and covered != minutes:
        raise ValueError(f"{minutes} minutes doesn't fit the slots; choose a multiple of the slot length.")
    return run


def slot_dates(run, book_date):
    """Calendar date of each slot: the day moves on after midnight."""
    day, previous, dates = book_date, None, []
    for slot in run:
        if previous is not None and slot.start_time < previous.start_time:
            day = day + timedelta(days=1)
        dates.append(day)
        previous = slot
    return dates


def best_standard_card(cards, minutes, players):
    """(card, total) for the cheapest active standard card that prices this session, else None.

    cards: dicts with 'definition' (validated rate definition), 'profile', 'revision'.
    Ties keep the first card in the given order (profile order), so repeat calls agree.
    """
    best = None
    for card in cards:
        definition = card.get("definition") or {}
        if game_rate_key(str(definition.get("game_variant") or "")):
            continue
        try:
            total = quote(definition, minutes, players)
        except (ValueError, KeyError, TypeError):
            continue
        if best is None or total < best[1]:
            best = (card, total)
    return best


def split_total(total, durations):
    """Share a session total across its slots by time, rounding so the parts add up exactly."""
    whole = sum(durations)
    elapsed, charged, parts = 0, Decimal(0), []
    for duration in durations:
        elapsed += duration
        subtotal = (total * Decimal(elapsed) / Decimal(whole)).quantize(CENT, rounding=ROUND_HALF_UP)
        parts.append(subtotal - charged)
        charged = subtotal
    return parts


def price_session(cards, run, slot_prices, players=1):
    """Quote for a run of slots.

    cards: the device's active rate cards when it uses rate-card pricing, else [].
    slot_prices: today's app price for each slot in run (what create_order sums).
    """
    durations = [slot_minutes(slot) for slot in run]
    minutes = sum(durations)
    slot_total = sum((Decimal(str(price)).quantize(CENT, rounding=ROUND_HALF_UP) for price in slot_prices), Decimal(0))
    best = best_standard_card(cards, minutes, players)
    if best is None:
        total, parts, source, card = slot_total, [Decimal(str(p)).quantize(CENT, rounding=ROUND_HALF_UP) for p in slot_prices], "slot_price", None
    else:
        card, total = best
        parts, source = split_total(total, durations), "rate_card"
    return dict(minutes=minutes, total=total, slot_price_total=slot_total, parts=parts, source=source, card=card)


def checkout_enabled(vendor_id, setting=None):
    """Whether checkout charges the rate-card quote for this cafe.

    Setting DESK_RATE_CHECKOUT_VENDORS (Flask config, else environment):
    empty/unset = off everywhere (default), "*" = every cafe, or a comma list
    of vendor ids, e.g. "12,40" to try it with a few cafes first.
    """
    if setting is None:
        import os
        try:
            from flask import current_app
            setting = current_app.config.get("DESK_RATE_CHECKOUT_VENDORS")
        except RuntimeError:
            setting = None
        if setting is None:
            setting = os.environ.get("DESK_RATE_CHECKOUT_VENDORS", "")
    value = str(setting or "").strip()
    if not value or vendor_id is None:
        return False
    if value == "*":
        return True
    try:
        return int(vendor_id) in {int(part) for part in value.split(",") if part.strip()}
    except (TypeError, ValueError):
        return False


def quoted_line_prices(lines, slot_prices, cards, players=1):
    """{key: price} for checkout lines [(key, slot)] when the rate card changes the total, else {}.

    {} (keep today's slot prices) when the lines are not one back-to-back run of
    distinct slots, no standard card prices the session, or the card total equals
    the slot sum. slot_prices: today's price per line, same order as lines.
    """
    if not lines or not cards:
        return {}
    by_slot = {}
    for (key, slot), price in zip(lines, slot_prices):
        if slot is None or slot.id in by_slot:
            return {}
        by_slot[slot.id] = (key, price)
    try:
        run = order_slots([slot for _, slot in lines], [slot.id for _, slot in lines])
    except ValueError:
        return {}
    result = price_session(cards, run, [by_slot[slot.id][1] for slot in run], players)
    if result["source"] != "rate_card" or result["total"] == result["slot_price_total"]:
        return {}
    return {by_slot[slot.id][0]: part for slot, part in zip(run, result["parts"])}

