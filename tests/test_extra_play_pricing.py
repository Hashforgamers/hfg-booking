"""Extra play is priced from the cafe's own rate card (marginal session price),
capped at the old slot-rate charge so it can only help the gamer."""
from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from services import extra_play_pricing as epp
from services import overtime_quote as oq
from tests.test_overtime_quote import fake_session, models, row  # noqa: F401  (fixture)


def rule(amount, low=1, high=None, players_low=1, players_high=1000, unit=60, each=False):
    return dict(amount=str(amount), min_minutes=low, max_minutes=high, min_players=players_low,
                max_players=players_high, unit_minutes=unit, per_player=each)


def card(profile, rules, variant="", consoles=None, name=None, revision=1):
    return dict(profile=profile, revision=revision, is_active=True, archived=False, rates=None,
                definition=dict(name=name or profile, model_name="m", game_variant=variant,
                                console_ids=consoles or [], rules=rules))


TIERED = [rule(60, 1, 119), rule(50, 120, 180), rule(30, 181)]


def test_tier_benefit_is_marginal_price_of_the_whole_session():
    # 60 booked + 60 extra = 120 min at Rs 50/h = Rs 100; booked 60 cost Rs 60.
    assert epp.marginal_extra(card("a", TIERED)["definition"], 60, 60, 1) == Decimal("40.00")


def test_fractional_minutes_do_not_fall_between_tiers():
    assert epp.card_quote(card("a", TIERED)["definition"], Decimal("119.5"), 1) is not None


def test_per_player_rule_prices_the_whole_squad():
    d = card("a", [rule(40, 1, None, each=True)])["definition"]
    assert epp.marginal_extra(d, 60, 30, 3) == Decimal("60.00")  # 3 x Rs 40/h x 0.5h


def test_group_rules_pick_the_squad_size():
    d = card("a", [rule(100, players_low=1, players_high=1), rule(150, players_low=2, players_high=4)])["definition"]
    assert epp.marginal_extra(d, 60, 60, 1) == Decimal("100.00")
    assert epp.marginal_extra(d, 60, 60, 3) == Decimal("150.00")


def test_fixed_package_uses_paid_base_then_extra_alone():
    # Flat 30-min and 60-min packages (racing sim style).
    d = card("r", [rule(200, 30, 30, unit=0), rule(300, 60, 60, unit=0)])["definition"]
    assert epp.marginal_extra(d, 30, 30, 1) == Decimal("100.00")
    # Booked 45 min (not a package) for Rs 250: 60 min costs 300 -> Rs 50 more.
    assert epp.marginal_extra(d, 45, 15, 1, paid_base=250) == Decimal("50.00")
    # Nothing covers 40 min, 10 min or the extra alone -> card cannot price it.
    assert epp.marginal_extra(d, 30, 10, 1) is None


def test_game_variant_override_replaces_standard_cards():
    cards = [card("std", TIERED), card("gta", [rule(120)], variant="GTA6")]
    assert [c["profile"] for c in epp.candidate_cards(cards, pricing_mode="variants", game_title="GTA 6")] == ["gta"]
    assert [c["profile"] for c in epp.candidate_cards(cards, pricing_mode="variants", game_title="")] == ["std"]
    # Slot-priced device: only game-title cards may price it.
    assert epp.candidate_cards(cards, pricing_mode="slot", game_title="") == []


def test_stored_profile_and_console_mapping():
    cards = [card("a", TIERED, consoles=[7]), card("b", TIERED), card("c", TIERED, consoles=[8])]
    assert [c["profile"] for c in epp.candidate_cards(cards, pricing_mode="variants", console_id=7)] == ["a"]
    assert [c["profile"] for c in epp.candidate_cards(cards, pricing_mode="variants", console_id=9)] == ["b"]
    assert [c["profile"] for c in epp.candidate_cards(cards, pricing_mode="variants", stored_profile="c", console_id=7)] == ["c"]
    inactive = [dict(cards[0], archived=True), cards[1]]
    assert [c["profile"] for c in epp.candidate_cards(inactive, pricing_mode="variants", console_id=7)] == ["b"]


def test_cheapest_card_wins_when_several_match():
    cards = epp.candidate_cards([card("a", [rule(80)]), card("b", [rule(60)])], pricing_mode="variants")
    price, chosen = epp.best_extra_price(cards, 60, 60, 1)
    assert price == Decimal("60.00") and chosen["profile"] == "b"


# ---- overtime_quote.quote integration -------------------------------------------------

OWN = [dict(row(5, time(20, 0), time(21, 0)), user_id=1, console_id=3, book_status="current")]


@pytest.fixture
def hourly_models(models, monkeypatch):
    import sys
    sys.modules["models.availableGame"].AvailableGame.query.filter_by.return_value.first.return_value = \
        SimpleNamespace(single_slot_price=60)
    sys.modules["models.slot"].Slot.query.filter_by.return_value.first.return_value = \
        SimpleNamespace(start_time=time(20, 0), end_time=time(21, 0))


def booking(**details):
    return SimpleNamespace(id=5, game_id=2, slot_id=7, squad_details=details)


def priced(monkeypatch, cards, now, recorded=0, mode="variants", b=None, multiplier=1, own=OWN):
    monkeypatch.setattr(oq, "load_rate_cards", lambda *a: (mode, cards))
    return oq.quote(fake_session(own, [], recorded=recorded), 41, b or booking(), console_id=3,
                    now=now, squad_multiplier=multiplier)


def test_quote_uses_rate_card_tier(hourly_models, monkeypatch):
    q = priced(monkeypatch, [card("pc", TIERED, name="PC hours")], datetime(2026, 11, 21, 22, 0))
    assert q["pricing_source"] == "rate_card" and q["gross_amount"] == 40 and q["amount"] == 40
    assert q["rate_card"] == {"name": "PC hours", "profile": "pc", "revision": 1}
    assert q["booked_minutes"] == 60 and q["players"] == 1 and q["rate_per_hour"] == 40
    for field in ("scheduled_end", "priced_until", "overtime_seconds", "rate_basis", "already_recorded",
                  "needs_end_time", "stale_after_seconds", "server_time"):
        assert field in q


def test_rate_card_subtracts_already_recorded(hourly_models, monkeypatch):
    q = priced(monkeypatch, [card("pc", TIERED)], datetime(2026, 11, 21, 22, 0), recorded=25)
    assert q["gross_amount"] == 40 and q["amount"] == 15 and q["already_recorded"] == 25


def test_falls_back_to_slot_rate_without_card_or_rule(hourly_models, monkeypatch):
    q = priced(monkeypatch, [], datetime(2026, 11, 21, 22, 0))
    assert q["pricing_source"] == "slot_rate" and q["gross_amount"] == 60 and q["rate_card"] is None
    packages = [card("r", [rule(200, 30, 30, unit=0)])]
    q = priced(monkeypatch, packages, datetime(2026, 11, 21, 22, 0))
    assert q["pricing_source"] == "slot_rate" and q["gross_amount"] == 60


def test_never_charges_more_than_old_slot_rate(hourly_models, monkeypatch):
    dear = [card("pc", [rule(90)])]  # Rs 90/h is dearer than the Rs 60 slot rate
    q = priced(monkeypatch, dear, datetime(2026, 11, 21, 22, 0))
    assert q["pricing_source"] == "slot_rate" and q["gross_amount"] == 60 and not q["amount_covers_squad"]


def test_pc_squad_compares_against_the_multiplied_old_charge(hourly_models, monkeypatch):
    per_player = [card("pc", [rule(50, each=True)])]
    q = priced(monkeypatch, per_player, datetime(2026, 11, 21, 22, 0),
               b=booking(player_count=3, enabled=True), multiplier=3)
    # Old: Rs 60 x 3 players = Rs 180. Rate card: 3 x Rs 50 = Rs 150, whole squad.
    assert q["pricing_source"] == "rate_card" and q["amount"] == 150 and q["players"] == 3
    assert q["amount_covers_squad"]


def test_stored_profile_and_game_are_used(hourly_models, monkeypatch):
    cards = [card("std", [rule(30)]), card("gta", [rule(45)], variant="GTA6")]
    q = priced(monkeypatch, cards, datetime(2026, 11, 21, 22, 0),
               b=booking(desk_pricing={"profile": "gta", "selected_game": "GTA6"}))
    assert q["rate_card"]["profile"] == "gta" and q["amount"] == 45


def test_back_to_back_bookings_count_as_booked_minutes(hourly_models, monkeypatch):
    chain = [row(4, time(19, 0), time(20, 0))]
    monkeypatch.setattr(oq, "load_rate_cards", lambda *a: ("variants", [card("pc", TIERED)]))
    q = oq.quote(fake_session(OWN, chain), 41, booking(), console_id=3, now=datetime(2026, 11, 21, 22, 0))
    # 120 booked + 60 extra = 180 min at Rs 50/h = 150; 120 booked = 100 -> extra Rs 50.
    assert q["booked_minutes"] == 120 and q["amount"] == 50


def test_large_overtime_is_now_much_lower(hourly_models, monkeypatch):
    """Five hours past a one-hour booking on a card with a cheap 181+ minute tier."""
    played_until = datetime(2026, 11, 22, 2, 0)
    monkeypatch.setattr(oq, "load_rate_cards", lambda *a: ("variants", [card("pc", TIERED)]))
    q = oq.quote(fake_session(OWN, []), 41, booking(), console_id=3,
                   now=datetime(2026, 11, 22, 2, 0), played_until=played_until)
    assert q["overtime_seconds"] == 5 * 3600
    # Slot rate would be 5h x Rs 60 = Rs 300; the card prices 6h at Rs 30/h = 180
    # minus the Rs 60 booked hour = Rs 120.
    assert q["pricing_source"] == "rate_card" and q["amount"] == 120


FREE_CARDS = {
    "flat whole session": [rule(60, unit=0)],
    "much cheaper long sessions": [rule(60, 1, 60), rule(25, 61)],
    "zero price": [rule(0)],
}


@pytest.mark.parametrize("rules", FREE_CARDS.values(), ids=FREE_CARDS.keys())
def test_card_never_makes_extra_time_free(hourly_models, monkeypatch, rules):
    # Booked 8-9 PM, played to 10:21 PM: 1h 21m extra at the Rs 60/h slot rate.
    q = priced(monkeypatch, [card("pc", rules, name="4+")], datetime(2026, 11, 21, 22, 21))
    assert q["pricing_source"] == "slot_rate" and q["rate_card"] is None
    assert q["amount"] == 81 and q["rate_per_hour"] == 60


def test_free_card_bills_the_whole_squad_at_the_slot_rate(hourly_models, monkeypatch):
    q = priced(monkeypatch, [card("pc", [rule(60, unit=0)])], datetime(2026, 11, 21, 22, 0),
               b=booking(player_count=3, enabled=True), multiplier=3)
    assert q["amount"] == 180 and q["amount_covers_squad"]


def test_free_card_still_subtracts_already_recorded(hourly_models, monkeypatch):
    q = priced(monkeypatch, [card("pc", [rule(60, unit=0)])], datetime(2026, 11, 21, 22, 0), recorded=25)
    assert q["gross_amount"] == 60 and q["amount"] == 35


def test_paid_card_is_preferred_over_a_free_one(hourly_models, monkeypatch):
    for cards in ([card("a", [rule(60, unit=0)]), card("b", [rule(40)])],
                  [card("a", [rule(40)]), card("b", [rule(60, unit=0)])]):
        q = priced(monkeypatch, cards, datetime(2026, 11, 21, 22, 0))
        assert q["pricing_source"] == "rate_card" and q["amount"] == 40


def test_no_extra_time_is_still_free(hourly_models, monkeypatch):
    q = priced(monkeypatch, [card("pc", [rule(60, unit=0)])], datetime(2026, 11, 21, 20, 50))
    assert q["overtime_seconds"] == 0 and q["amount"] == 0


def test_cafe_that_does_not_charge_extra_time(hourly_models, monkeypatch):
    from services import extra_time_setting
    monkeypatch.setattr(extra_time_setting, "charges_extra_time", lambda *a: False)
    for cards in ([], [card("pc", [rule(40)])]):
        # 5 hours over: nothing to bill, so the desk is not asked when play ended either.
        q = priced(monkeypatch, cards, datetime(2026, 11, 22, 2, 0))
        assert q["overtime_seconds"] == 5 * 3600 and q["amount"] == 0 and q["rate_per_hour"] == 0
        assert q["charge_extra_time"] is False and not q["needs_end_time"] and q["rate_card"] is None


def test_extra_time_is_charged_by_default(hourly_models, monkeypatch):
    q = priced(monkeypatch, [], datetime(2026, 11, 21, 22, 0))
    assert q["charge_extra_time"] is True and q["amount"] == 60


# ---- every player pays extra time at the rate they booked -------------------------------

AN_HOUR_OVER = datetime(2026, 11, 21, 22, 0)
PER_PLAYER = [card("ps5", [rule(70, each=True)])]                       # Rs 70/h each
GROUP = [card("ps5", [rule(60, players_high=1), rule(140, players_low=2)])]  # 2+ players: Rs 140/h


def on_card(players=1, **details):
    """A desk booking made with the "ps5" rate card."""
    return booking(player_count=players, desk_pricing={"profile": "ps5"}, **details)


@pytest.mark.parametrize("cards", [PER_PLAYER, GROUP], ids=["per player", "group price"])
def test_two_players_on_one_console_pay_for_both(hourly_models, monkeypatch, cards):
    # The Rs 60/h slot price is one player's: it used to cap the pair's extra hour at Rs 60.
    q = priced(monkeypatch, cards, AN_HOUR_OVER, b=on_card(2))
    assert q["pricing_source"] == "rate_card" and q["amount"] == 140 and q["amount_covers_squad"]
    assert q["amount_per_player"] == 70


def test_one_player_pays_the_rate_they_booked(hourly_models, monkeypatch):
    q = priced(monkeypatch, [card("ps5", [rule(90)])], AN_HOUR_OVER, b=on_card())
    assert q["amount"] == 90 and q["amount_per_player"] == 90


def test_pc_squad_pays_the_rate_it_booked(hourly_models, monkeypatch):
    q = priced(monkeypatch, [card("ps5", [rule(90, each=True)])], AN_HOUR_OVER, b=on_card(3), multiplier=3)
    assert q["amount"] == 270 and q["amount_covers_squad"] and q["amount_per_player"] == 90


def test_extra_time_never_costs_more_than_the_booked_rate(hourly_models, monkeypatch):
    # 61+ minutes jumps to Rs 200/h: the extra hour stays at the booked Rs 140/h.
    cards = [card("ps5", [rule(140, 1, 60), rule(200, 61)])]
    q = priced(monkeypatch, cards, AN_HOUR_OVER, b=on_card(2))
    assert q["pricing_source"] == "booked_rate" and q["amount"] == 140 and q["amount_covers_squad"]


def test_card_that_gives_free_extra_time_bills_the_booked_rate(hourly_models, monkeypatch):
    q = priced(monkeypatch, [card("ps5", [rule(140, unit=0)])], AN_HOUR_OVER, b=on_card(2))
    assert q["pricing_source"] == "booked_rate" and q["amount"] == 140


def test_players_without_a_rate_card_each_pay_the_station_price(hourly_models, monkeypatch):
    q = priced(monkeypatch, [], AN_HOUR_OVER, b=booking(player_count=2))
    assert q["pricing_source"] == "slot_rate" and q["amount"] == 120 and q["amount_covers_squad"]
    assert q["rate_per_hour"] == 120 and q["amount_per_player"] == 60
    # Not booked with this card: it can lower the price, never raise it.
    dear, cheap = (priced(monkeypatch, [card("ps5", [rule(r, each=True)])], AN_HOUR_OVER, b=booking(player_count=2)) for r in (90, 40))
    assert dear["amount"] == 120 and cheap["amount"] == 80


def test_hourly_controllers_are_charged_for_extra_time(hourly_models, monkeypatch):
    from services import extra_time_setting
    monkeypatch.setattr(oq, "load_rate_cards", lambda *a: ("slot", []))
    def over(minutes):
        return oq.quote(fake_session(OWN, []), 41, booking(player_count=2), console_id=3, controllers_per_hour=40,
                        now=datetime(2026, 11, 21, 21, minutes))
    assert over(30)["amount"] == 50 and over(30)["rate_per_hour"] == 100  # Rs 30 play + Rs 20 controller
    assert over(0)["amount"] == 0
    monkeypatch.setattr(extra_time_setting, "charges_extra_time", lambda *a: False)
    assert over(30)["amount"] == 0


@pytest.mark.parametrize("mode,details,expected", [
    ("per_hour", {"applied_extra_controller_qty": 1}, 40),
    ("per_session", {"applied_extra_controller_qty": 1}, 0),
    ("per_hour", {"applied_extra_controller_qty": 0, "player_count": 2, "pricing_mode": "controller_pricing"}, 0),
    ("per_hour", {"player_count": 3, "pricing_mode": "controller_pricing"}, 80),
    ("per_hour", None, 0),
])
def test_which_controllers_extra_time_charges(monkeypatch, mode, details, expected):
    import ast
    from pathlib import Path
    from services import controller_charge
    source = Path("controllers/booking_controller.py").read_text()
    node = next(n for n in ast.parse(source).body if getattr(n, "name", "") == "_overtime_controllers_per_hour")
    scope = dict(db=SimpleNamespace(session=None), calculate_extra_controller_fare=lambda v, g, qty, minutes: 40 * qty)
    exec(compile(ast.Module(body=[node], type_ignores=[]), "booking_controller", "exec"), scope)
    monkeypatch.setattr(controller_charge, "charge_mode", lambda *a: mode)
    assert scope["_overtime_controllers_per_hour"](SimpleNamespace(game_id=2, squad_details=details), 41) == expected
