"""Checkout charges the desk rate card total when DESK_RATE_CHECKOUT_VENDORS turns it on."""
import ast
import sys
import types
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.test_desk_rate_quote import TIERED, card, half_hours, quote_module, rule  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / 'controllers/booking_controller.py').read_text()


def compile_functions(names, scope):
    tree = ast.parse(SOURCE)
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {n.name for n in nodes} == set(names), names
    for node in nodes:
        node.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), 'booking_controller.py', 'exec'), scope)
    return scope


# --- setting -----------------------------------------------------------------

@pytest.mark.parametrize('setting,vendor,on', [
    ('', 12, False), (None, 12, False), ('*', 12, True), ('12,40', 12, True), ('12, 40', 40, True),
    ('12,40', 7, False), ('x', 12, False), ('*', None, False),
])
def test_setting_is_off_by_default_and_can_name_cafes(quote_module, monkeypatch, setting, vendor, on):
    monkeypatch.delenv('DESK_RATE_CHECKOUT_VENDORS', raising=False)
    if setting is None:
        assert quote_module.checkout_enabled(vendor) is False
    else:
        assert quote_module.checkout_enabled(vendor, setting) is on


def test_setting_reads_the_environment(quote_module, monkeypatch):
    monkeypatch.setenv('DESK_RATE_CHECKOUT_VENDORS', '5')
    assert quote_module.checkout_enabled(5) and not quote_module.checkout_enabled(6)


# --- line prices ---------------------------------------------------------------

def test_tiered_card_prices_each_booking_line(quote_module):
    slots = half_hours(count=6)
    lines = [(100 + s.id, s) for s in reversed(slots)]  # booking ids in any order
    prices = quote_module.quoted_line_prices(lines, [50] * 6, [TIERED])
    assert sum(prices.values()) == Decimal('270.00') and set(prices) == {101, 102, 103, 104, 105, 106}
    assert all(price == Decimal('45.00') for price in prices.values())


def test_line_prices_keep_slot_prices_when_the_card_does_not_change_anything(quote_module):
    slots = half_hours(count=2)
    lines = [(s.id, s) for s in slots]
    assert quote_module.quoted_line_prices(lines, [50, 50], [TIERED]) == {}          # 1 hour = ₹100 either way
    assert quote_module.quoted_line_prices(lines, [50, 50], []) == {}                # slot pricing at the desk
    gap = [(1, slots[0]), (3, half_hours(count=4)[3])]
    assert quote_module.quoted_line_prices(gap, [50, 50], [TIERED]) == {}            # not back to back
    same = [(1, slots[0]), (2, slots[0])]
    assert quote_module.quoted_line_prices(same, [50, 50], [TIERED]) == {}           # same slot twice
    gta = card('gta', [rule(amount='10')], game_variant='GTA 6')
    assert quote_module.quoted_line_prices(lines, [50, 50], [gta]) == {}             # game rates never apply
    assert quote_module.quoted_line_prices([(1, None)], [50], [TIERED]) == {}


def controller_scope(quote_module, enabled=True, cards=(TIERED,), slot_price=50.0, fail=False):
    def effective(vendor, game, day, slot):
        if fail:
            raise RuntimeError('db down')
        return slot_price
    quote_controller = types.ModuleType('controllers.desk_rate_quote_controller')
    quote_controller._load_cards = lambda vendor, game: list(cards)
    sys.modules['controllers.desk_rate_quote_controller'] = quote_controller
    quote_module.checkout_enabled = lambda vendor, setting=None: enabled
    return compile_functions({'_desk_rate_line_prices'}, dict(
        get_effective_price_for_schedule=effective, current_app=SimpleNamespace(logger=Mock())))


@pytest.fixture
def restore_modules():
    saved = sys.modules.get('controllers.desk_rate_quote_controller')
    yield
    if saved is None:
        sys.modules.pop('controllers.desk_rate_quote_controller', None)
    else:
        sys.modules['controllers.desk_rate_quote_controller'] = saved


def test_controller_line_prices_on_off_and_errors(quote_module, restore_modules):
    game = SimpleNamespace(id=7)
    lines = [(s.id, s) for s in half_hours(count=6)]
    scope = controller_scope(quote_module)
    assert sum(scope['_desk_rate_line_prices'](1, game, lines, date(2026, 12, 8)).values()) == 270.0
    scope = controller_scope(quote_module, enabled=False)
    assert scope['_desk_rate_line_prices'](1, game, lines, date(2026, 12, 8)) == {}
    scope = controller_scope(quote_module, cards=())
    assert scope['_desk_rate_line_prices'](1, game, lines, date(2026, 12, 8)) == {}
    scope = controller_scope(quote_module, fail=True)
    assert scope['_desk_rate_line_prices'](1, game, lines, date(2026, 12, 8)) == {}  # never blocks a checkout


# --- gateway amount ------------------------------------------------------------

def money_scope():
    return compile_functions({'checkout_expected_paise', '_gateway_pays_desk_rate', 'gateway_amount_matches',
                              'voucher_discount_amount'}, dict(Decimal=Decimal, ROUND_HALF_UP=ROUND_HALF_UP))


def test_expected_amount_matches_the_confirm_loop():
    h = money_scope()
    # 6 x ₹45 rate-card lines + ₹60 food split over them + 10% voucher on each line.
    assert h['checkout_expected_paise']([45.0] * 6, 10.0, 10) == 29700
    assert h['checkout_expected_paise']([50.0] * 6, 0.0) == 30000
    assert h['checkout_expected_paise']([33.33, 33.34, 33.33], 0.0) == 10000


def test_gateway_accepts_the_new_total_and_the_old_app_total():
    h = money_scope()
    new, old = [45.0] * 6, [50.0] * 6
    pays = h['_gateway_pays_desk_rate']
    assert pays(27000, new, old, 0.0) is True          # new app: ₹270
    assert pays(26999, new, old, 0.0) is True          # the app's one-paisa truncation
    assert pays(30000, new, old, 0.0) is False         # old app: ₹300 still accepted at the old prices
    assert pays(28000, new, old, 0.0) is True          # anything else is judged against ₹270 and refused later
    assert pays(29700, new, old, 10.0, 10) is True     # with food and a voucher
    assert pays(32400, new, old, 10.0, 10) is False


# --- wiring --------------------------------------------------------------------

def test_checkout_paths_use_the_rate_card_only_for_solo_bookings_without_a_pass():
    confirm = SOURCE.split("@booking_blueprint.route('/bookings/confirm'", 1)[1].split('\ndef voucher_discount_amount', 1)[0]
    assert 'if not (use_pass or use_hour_pass or squad_enabled) and len(game_ids) == 1:' in confirm
    assert 'if booking.id in desk_rate_price_by_booking:\n                slot_unit_price = desk_rate_price_by_booking[booking.id]' in confirm
    assert '_gateway_pays_desk_rate(razorpay_payment.get("amount")' in confirm
    accept = SOURCE.split('def accept_pay_at_cafe_booking', 1)[1].split('\ndef ', 1)[0]
    pending = SOURCE.split('def get_pending_pay_at_cafe_bookings', 1)[1].split('\ndef ', 1)[0]
    create = SOURCE.split('def create_booking():', 1)[1].split('\ndef ', 1)[0]
    for body in (accept, pending, create):
        assert '_desk_rate_line_prices(' in body and 'pricing_mode") == "solo_only"' in body
