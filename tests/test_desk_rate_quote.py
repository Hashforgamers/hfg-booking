"""Read-only desk rate quote for the app and kiosk (GET /api/bookings/rate-quote)."""
import importlib.util
import os
import sys
import types
import uuid
from datetime import date, time
from decimal import Decimal
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]


def slot(sid, start, end):
    return types.SimpleNamespace(id=sid, start_time=start, end_time=end)


def half_hours(first_id=1, start_hour=10, count=8):
    out = []
    for i in range(count):
        minutes = start_hour * 60 + 30 * i
        left, right = divmod(minutes % 1440, 60), divmod((minutes + 30) % 1440, 60)
        out.append(slot(first_id + i, time(*left), time(*right)))
    return out


def rule(**changes):
    return dict(min_minutes=1, max_minutes=None, min_players=1, max_players=1000, amount='100',
                unit_minutes=60, per_player=False) | changes


def card(profile, rules, **changes):
    definition = dict(name=profile.title(), model_name=profile, screen_size_inches=None, game_variant='',
                      controllers_included=False, rules=rules) | changes
    return dict(profile=profile, revision=1, definition=definition)


# 1h ₹100, 2h ₹180, 3h ₹270: ₹100/h up to 119 min, ₹90/h from 2 hours.
TIERED = card('pc', [rule(max_minutes=119), rule(min_minutes=120, amount='90')])


@pytest.fixture
def quote_module(monkeypatch):
    services = types.ModuleType('services'); services.__path__ = [str(ROOT / 'services')]
    monkeypatch.setitem(sys.modules, 'services', services)
    for name in ('services.desk_pricing', 'services.desk_rate_quote'):
        monkeypatch.delitem(sys.modules, name, raising=False)
    spec = importlib.util.spec_from_file_location('services.desk_rate_quote', ROOT / 'services/desk_rate_quote.py')
    module = importlib.util.module_from_spec(spec); monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def api(monkeypatch, quote_module):
    session = types.SimpleNamespace(rollback=lambda: None)
    ext = types.ModuleType('db.extensions'); ext.db = types.SimpleNamespace(session=session)
    monkeypatch.setitem(sys.modules, 'db.extensions', ext)
    spec = importlib.util.spec_from_file_location('tested_rate_quote', ROOT / 'controllers/desk_rate_quote_controller.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    state = types.SimpleNamespace(cards=[TIERED], slots=half_hours(), price=Decimal('50.00'), calls=[])
    game = types.SimpleNamespace(id=7, game_name='PC')
    monkeypatch.setattr(module, '_resolve_game', lambda vendor, game_id, console: game if game_id in (None, 7) else None)
    monkeypatch.setattr(module, '_load_slots', lambda game_id: state.slots)
    monkeypatch.setattr(module, '_load_cards', lambda vendor, game_id: state.cards)

    def slot_price(vendor, game_row, day, slot_row):
        state.calls.append((day, slot_row.id))
        return float(state.price)
    monkeypatch.setattr(module, '_slot_price', slot_price)
    app = Flask(__name__); app.register_blueprint(module.desk_rate_quote, url_prefix='/api')
    state.client = app.test_client()
    return state


def get(api, **params):
    params = {'vendor_id': 1, 'game_id': 7, 'book_date': '2026-12-08'} | params
    return api.client.get('/api/bookings/rate-quote', query_string=params)


# --- pricing rule -----------------------------------------------------------

@pytest.mark.parametrize('count,total', [(2, '100.00'), (4, '180.00'), (6, '270.00'), (1, '50.00')])
def test_tiered_card_prices_whole_session_like_the_desk(quote_module, count, total):
    run = half_hours(count=count)
    result = quote_module.price_session([TIERED], run, [50] * count)
    assert result['source'] == 'rate_card' and result['total'] == Decimal(total)
    assert result['slot_price_total'] == Decimal(50 * count)
    assert sum(result['parts']) == result['total']


def test_cheapest_standard_card_wins_and_game_rates_are_ignored(quote_module):
    dear = card('a_dear', [rule(amount='150')])
    cheap = card('b_cheap', [rule(amount='120')])
    gta = card('c_gta', [rule(amount='10')], game_variant='GTA 6')
    best, total = quote_module.best_standard_card([dear, gta, cheap], 60, 1)
    assert best is cheap and total == Decimal('120.00')
    assert quote_module.best_standard_card([gta], 60, 1) is None


def test_players_and_per_player_rules(quote_module):
    each = card('group', [rule(amount='60', per_player=True, max_players=4)])
    result = quote_module.price_session([each], half_hours(count=2), [50, 50], players=3)
    assert result['total'] == Decimal('180.00') and result['source'] == 'rate_card'
    # five players: no rule covers them, so today's slot prices apply
    result = quote_module.price_session([each], half_hours(count=2), [50, 50], players=5)
    assert result['source'] == 'slot_price' and result['total'] == Decimal('100.00')


def test_no_matching_card_falls_back_to_slot_prices(quote_module):
    long_only = card('long', [rule(min_minutes=120, amount='80')])
    result = quote_module.price_session([long_only], half_hours(count=2), [50, 45.5])
    assert result['source'] == 'slot_price' and result['card'] is None
    assert result['total'] == Decimal('95.50') and result['parts'] == [Decimal('50.00'), Decimal('45.50')]
    assert quote_module.price_session([], half_hours(count=3), [50] * 3)['total'] == Decimal('150.00')


def test_split_rounds_so_parts_add_up(quote_module):
    parts = quote_module.split_total(Decimal('100.00'), [30, 30, 30])
    assert parts == [Decimal('33.33'), Decimal('33.34'), Decimal('33.33')] and sum(parts) == Decimal('100.00')


def test_slot_runs_and_midnight(quote_module):
    slots = half_hours(start_hour=23, count=4)  # 23:00 .. 01:00
    run = quote_module.order_slots(slots, [3, 1, 2])
    assert [s.id for s in run] == [1, 2, 3]
    assert quote_module.slot_dates(run, date(2026, 12, 8)) == [date(2026, 12, 8), date(2026, 12, 8), date(2026, 12, 9)]
    assert [s.id for s in quote_module.slots_from_start(slots, time(23, 30), minutes=90)] == [2, 3, 4]
    with pytest.raises(ValueError): quote_module.order_slots(slots, [1, 3])
    with pytest.raises(ValueError): quote_module.order_slots(slots, [1, 1])
    with pytest.raises(ValueError): quote_module.order_slots(slots, [99])
    with pytest.raises(ValueError): quote_module.slots_from_start(slots, time(23), minutes=45)
    with pytest.raises(ValueError): quote_module.slots_from_start(slots, time(23), count=5)
    with pytest.raises(ValueError): quote_module.slots_from_start(slots, time(9), count=1)


# --- endpoint ---------------------------------------------------------------

def test_endpoint_by_start_time_and_slot_count(api):
    response = get(api, start_time='10:00', slots=6)
    assert response.status_code == 200 and response.headers['Cache-Control'] == 'no-store'
    body = response.json
    assert body['pricing_source'] == 'rate_card' and body['total'] == '270.00' and body['amount_paise'] == 27000
    assert body['slot_price_total'] == '300.00' and body['minutes'] == 180 and body['slot_count'] == 6
    assert body['start_time'] == '10:00' and body['end_time'] == '13:00' and body['players'] == 1
    assert body['rate_card'] == {'profile': 'pc', 'revision': 1, 'name': 'Pc', 'screen_size_inches': None}
    assert [s['slot_id'] for s in body['slots']] == [1, 2, 3, 4, 5, 6]
    assert sum(Decimal(s['amount']) for s in body['slots']) == Decimal('270.00')


def test_endpoint_by_slot_ids_minutes_and_fallback(api):
    assert get(api, slot_ids='2,1').json['total'] == '100.00'
    assert get(api, start_time='10:00', minutes=120).json['total'] == '180.00'
    api.cards = []
    body = get(api, slot_ids='1,2,3').json
    assert body['pricing_source'] == 'slot_price' and body['rate_card'] is None
    assert body['total'] == '150.00' == body['slot_price_total']
    assert [s['amount'] for s in body['slots']] == ['50.00', '50.00', '50.00']


def test_endpoint_dates_slots_after_midnight(api):
    api.slots = half_hours(start_hour=23, count=4)
    body = get(api, slot_ids='1,2,3').json
    assert [s['date'] for s in body['slots']] == ['2026-12-08', '2026-12-08', '2026-12-09']
    assert api.calls[-1] == (date(2026, 12, 9), 3)


@pytest.mark.parametrize('params,status', [
    ({'book_date': 'tomorrow', 'start_time': '10:00', 'slots': 2}, 400),
    ({'start_time': '10:00'}, 400),
    ({}, 400),
    ({'start_time': '10:00', 'slots': 0}, 400),
    ({'start_time': '9:15', 'slots': 1}, 400),
    ({'slot_ids': '1,3'}, 400),
    ({'slot_ids': '1', 'players': 0}, 400),
    ({'slot_ids': 'x'}, 400),
    ({'slot_ids': '1', 'game_id': 99}, 404),
    ({'slot_ids': '1', 'vendor_id': ''}, 400),
])
def test_endpoint_rejects_bad_requests(api, params, status):
    assert get(api, **params).status_code == status


# --- card loading (PostgreSQL) ------------------------------------------------

def test_load_cards_reads_only_active_cards_of_rate_card_devices(monkeypatch, quote_module):
    uri = os.getenv('DESK_TEST_URI')
    if not uri:
        pytest.skip('DESK_TEST_URI is required for isolated PostgreSQL integration tests')
    from flask_sqlalchemy import SQLAlchemy
    from sqlalchemy import text
    schema = 'rate_quote_' + uuid.uuid4().hex
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=uri, SQLALCHEMY_ENGINE_OPTIONS={'connect_args': {'options': f'-csearch_path={schema}'}})
    db = SQLAlchemy(app)
    ext = types.ModuleType('db.extensions'); ext.db = db
    monkeypatch.setitem(sys.modules, 'db.extensions', ext)
    spec = importlib.util.spec_from_file_location('tested_rate_quote_db', ROOT / 'controllers/desk_rate_quote_controller.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    with app.app_context():
        db.session.execute(text(f'CREATE SCHEMA {schema}'))
        db.session.execute(text('CREATE TABLE vendors(id integer primary key); CREATE TABLE available_games(id integer primary key,vendor_id integer); CREATE TABLE cafe_passes(id integer); INSERT INTO vendors VALUES(1); INSERT INTO available_games VALUES(7,1),(8,1)'))
        db.session.commit()
        for filename in ['20261103_desk_rates_and_history.sql', '20261108_unified_pricing.sql', '20261109_custom_desk_pricing.sql']:
            db.session.execute(text((ROOT / 'sql' / filename).read_text())); db.session.commit()
        try:
            import json
            insert = text("""INSERT INTO desk_rate_cards(vendor_id,game_id,profile,rates,definition,is_active,archived)
                VALUES(1,:g,:p,'[]'::jsonb,CAST(:d AS jsonb),:on,:arch)""")
            for game, profile, on, arch in [(7, 'pc', True, False), (7, 'off', False, False), (7, 'old', True, True), (8, 'ps', True, False)]:
                db.session.execute(insert, dict(g=game, p=profile, d=json.dumps(TIERED['definition']), on=on, arch=arch))
            db.session.execute(text("INSERT INTO desk_pricing_settings(vendor_id,game_id,mode) VALUES(1,7,'variants'),(1,8,'slot')"))
            db.session.commit()
            cards = module._load_cards(1, 7)
            assert [c['profile'] for c in cards] == ['pc'] and cards[0]['revision'] >= 1
            assert module._load_cards(1, 8) == []  # slot pricing at the desk: slot prices everywhere
        finally:
            db.session.rollback(); db.session.execute(text(f'DROP SCHEMA {schema} CASCADE')); db.session.commit()
            db.session.remove(); db.engine.dispose()
