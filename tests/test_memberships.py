"""Cafe memberships: plans, counter sales, member discounts, and counter pass sales.
Discount maths runs anywhere; the route tests need DESK_TEST_URI (a disposable PostgreSQL database)."""
import importlib
import os
import sys
import types
import uuid
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask, g, jsonify, request
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]


def load_service(monkeypatch):
    ext = types.ModuleType('db.extensions'); ext.db = None
    monkeypatch.setitem(sys.modules, 'db.extensions', ext)
    for pkg in ('services', 'controllers'):
        mod = types.ModuleType(pkg); mod.__path__ = [str(ROOT / pkg)]; monkeypatch.setitem(sys.modules, pkg, mod)
    monkeypatch.delitem(sys.modules, 'services.memberships', raising=False)
    return importlib.import_module('services.memberships')


PRO = {'name': 'Pro', 'price': 499, 'duration_days': 30, 'pc_discount_percent': 10, 'console_discount_percent': 10,
       'food_discount_percent': 10, 'free_offpeak_minutes': 30, 'perks': ['Priority room booking']}


def member(plan=PRO, left=None):
    return {'id': 1, 'plan': dict(plan), 'free_minutes_left': plan['free_offpeak_minutes'] if left is None else left}


# ---------- maths ----------

def test_offpeak_minutes_counts_only_the_window(monkeypatch):
    m = load_service(monkeypatch)
    s = {'offpeak_start': '10:00', 'offpeak_end': '16:00', 'offpeak_weekdays_only': False}
    day = datetime(2026, 12, 21)  # Monday
    assert m.offpeak_minutes([(day.replace(hour=15), day.replace(hour=17))], s) == 60
    assert m.offpeak_minutes([(day.replace(hour=9), day.replace(hour=10))], s) == 0
    assert m.offpeak_minutes([(day.replace(hour=11), day.replace(hour=12, minute=30))], s) == 90


def test_offpeak_window_past_midnight_and_weekdays_only(monkeypatch):
    m = load_service(monkeypatch)
    night = {'offpeak_start': '23:00', 'offpeak_end': '02:00', 'offpeak_weekdays_only': False}
    monday = datetime(2026, 12, 21)
    assert m.offpeak_minutes([(monday.replace(hour=22), monday.replace(hour=22) + timedelta(hours=3))], night) == 120
    assert m.offpeak_minutes([(monday.replace(hour=0, minute=30), monday.replace(hour=1, minute=30))], night) == 60
    weekdays = {'offpeak_start': '10:00', 'offpeak_end': '16:00', 'offpeak_weekdays_only': True}
    saturday = datetime(2026, 12, 26)
    assert m.offpeak_minutes([(saturday.replace(hour=11), saturday.replace(hour=12))], weekdays) == 0
    assert m.offpeak_minutes([(monday.replace(hour=11), monday.replace(hour=12))], weekdays) == 60


def test_pro_member_on_pc_gets_free_minutes_then_percent_and_food(monkeypatch):
    m = load_service(monkeypatch)
    # ₹100/hour PC for 2 hours, all off-peak, ₹120 of food.
    d = m.member_discount(member(), 'pc', 200, 120, 120, 120)
    assert d['free_minutes'] == 30 and d['free_minutes_value'] == 50
    assert d['gaming_discount'] == 15  # 10% of the remaining ₹150
    assert d['food_discount'] == 12
    assert d['total'] == 77


def test_free_minutes_need_offpeak_time_and_only_apply_to_pc(monkeypatch):
    m = load_service(monkeypatch)
    assert m.member_discount(member(), 'pc', 100, 0, 60, 0)['free_minutes'] == 0
    assert m.member_discount(member(), 'pc', 100, 0, 60, 20)['free_minutes'] == 20
    room = m.member_discount(member(), 'ps', 400, 0, 60, 60)
    assert room['free_minutes'] == 0 and room['gaming_discount'] == 40


def test_basic_plan_rounds_half_up_to_whole_rupees(monkeypatch):
    m = load_service(monkeypatch)
    basic = {**PRO, 'name': 'Basic', 'pc_discount_percent': 5, 'console_discount_percent': 5,
             'food_discount_percent': 5, 'free_offpeak_minutes': 0}
    d = m.member_discount(member(basic), 'ps', 210, 90, 60, 60)
    assert (d['gaming_discount'], d['food_discount'], d['total']) == (11, 5, 16)  # 10.5 -> 11, 4.5 -> 5
    assert m.member_discount(None, 'pc', 100, 100, 60, 60)['total'] == 0


def test_used_up_allowance_gives_no_free_minutes(monkeypatch):
    m = load_service(monkeypatch)
    d = m.member_discount(member(left=0), 'pc', 100, 0, 60, 60)
    assert d['free_minutes'] == 0 and d['gaming_discount'] == 10


@pytest.mark.parametrize('bad', [{'name': ''}, {'price': 0}, {'price': 99.5}, {'pc_discount_percent': 101},
                                 {'food_discount_percent': -1}, {'perks': 'x'}, {'duration_days': 0}])
def test_plan_validation(monkeypatch, bad):
    m = load_service(monkeypatch)
    with pytest.raises(m.MembershipError):
        m.validate_plan({**PRO, **bad})


# ---------- routes ----------

SCHEMA = '''
CREATE TABLE vendors(id integer primary key, cafe_name text);
CREATE TABLE users(id integer primary key, name text, dob date);
CREATE TABLE contact_info(id serial primary key, phone text, email text, parent_id integer, parent_type text);
CREATE TABLE available_games(id integer primary key, vendor_id integer, game_name text);
CREATE TABLE bookings(id integer primary key, status text);
CREATE TABLE vendor_tax_profiles(id serial primary key, vendor_id integer, gst_registered boolean, gst_enabled boolean,
 gst_rate float, tax_inclusive boolean, state_code text, place_of_supply_state_code text);
CREATE TABLE extra_service_categories(id integer primary key, vendor_id integer, name text, is_active boolean);
CREATE TABLE extra_service_menus(id integer primary key, category_id integer, name text, price float,
 is_active boolean, stock_quantity integer, stock_unit text DEFAULT 'units');
CREATE TABLE transactions(
 id serial primary key, booking_id integer, vendor_id integer, user_id integer,
 booked_date date NOT NULL, booking_date date NOT NULL, booking_time time NOT NULL, user_name text NOT NULL,
 amount float NOT NULL, original_amount float NOT NULL, discounted_amount float NOT NULL DEFAULT 0,
 mode_of_payment text NOT NULL DEFAULT 'online', payment_use_case text, booking_type text NOT NULL DEFAULT 'booking',
 settlement_status text NOT NULL DEFAULT 'pending', source_channel text NOT NULL DEFAULT 'app',
 initiated_by_staff_id text, initiated_by_staff_name text, initiated_by_staff_role text,
 base_amount float NOT NULL DEFAULT 0, meals_amount float NOT NULL DEFAULT 0, controller_amount float NOT NULL DEFAULT 0,
 waive_off_amount float NOT NULL DEFAULT 0, app_fee_amount float NOT NULL DEFAULT 0, taxable_amount float NOT NULL DEFAULT 0,
 gst_rate float NOT NULL DEFAULT 0, cgst_amount float NOT NULL DEFAULT 0, sgst_amount float NOT NULL DEFAULT 0,
 igst_amount float NOT NULL DEFAULT 0, total_with_tax float NOT NULL DEFAULT 0, reference_id varchar(100),
 created_at timestamp, updated_at timestamp);
INSERT INTO vendors VALUES (1,'EPlayy'),(2,'Other');
INSERT INTO users VALUES (5,'Ravi', '2000-12-03'),(6,'Meera', NULL),(7,'Kid', NULL);
INSERT INTO contact_info(phone,parent_id,parent_type) VALUES ('9876543210',5,'user'),('9123456780',6,'user');
INSERT INTO available_games VALUES (10,1,'PC'),(11,1,'PS5'),(20,2,'PC');
INSERT INTO extra_service_categories VALUES (1,1,'Drinks',true);
INSERT INTO extra_service_menus(id,category_id,name,price,is_active,stock_quantity) VALUES (11,1,'Cold coffee',100,true,NULL);
'''


@pytest.fixture
def env(monkeypatch):
    uri = os.getenv('DESK_TEST_URI')
    if not uri:
        pytest.skip('DESK_TEST_URI required')
    schema = 'members_' + uuid.uuid4().hex
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=uri,
                      SQLALCHEMY_ENGINE_OPTIONS={'connect_args': {'options': f'-csearch_path={schema}'}})
    db = SQLAlchemy(app)
    for pkg in ('services', 'controllers'):
        mod = types.ModuleType(pkg); mod.__path__ = [str(ROOT / pkg)]; monkeypatch.setitem(sys.modules, pkg, mod)
    ext = types.ModuleType('db.extensions'); ext.db = db; monkeypatch.setitem(sys.modules, 'db.extensions', ext)

    def permission(*allowed):
        def decorate(fn):
            @wraps(fn)
            def wrapped(*args, **kwargs):
                if request.headers.get('X-Test-Vendor') != str(kwargs['vendor_id']):
                    return jsonify(error='denied'), 403
                if not set(allowed) & set(request.headers.get('X-Test-Perms', 'booking.manage,passes.manage').split(',')):
                    return jsonify(error='denied'), 403
                g.vendor_claims = {'staff': {'id': 7, 'name': 'Asha', 'role': 'cashier'}}
                return fn(*args, **kwargs)
            return wrapped
        return decorate
    access = types.ModuleType('services.vendor_access'); access.require_vendor_permission = permission
    monkeypatch.setitem(sys.modules, 'services.vendor_access', access)
    guard = types.ModuleType('services.cash_shift_guard'); guard.cash_shift_block = lambda v, mode: None
    monkeypatch.setitem(sys.modules, 'services.cash_shift_guard', guard)
    booking = types.ModuleType('controllers.booking_controller')
    booking._resolve_console_group = lambda name, vendor_id=None: 'pc' if 'pc' in name.lower() else 'ps'
    monkeypatch.setitem(sys.modules, 'controllers.booking_controller', booking)
    for name in ('services.memberships', 'services.member_profiles', 'services.walkin_contact', 'controllers.memberships', 'controllers.desk_meal_sale'):
        monkeypatch.delitem(sys.modules, name, raising=False)
    controller = importlib.import_module('controllers.memberships')
    meals = importlib.import_module('controllers.desk_meal_sale')
    app.extensions['socketio'] = SimpleNamespace(emit=lambda *a, **k: None)
    app.register_blueprint(controller.memberships, url_prefix='/api')
    app.register_blueprint(meals.desk_meal_sale, url_prefix='/api')
    with app.app_context():
        db.session.execute(text(f'CREATE SCHEMA {schema}')); db.session.commit()
        db.session.execute(text(SCHEMA))
        db.session.execute(text((ROOT / 'sql/20261221_desk_meal_sales.sql').read_text()))
        db.session.execute(text((ROOT / 'sql/20261222_memberships.sql').read_text()))
        for _ in range(2):  # repeatable
            db.session.execute(text((ROOT / 'sql/20261223_membership_customers.sql').read_text()))
        db.session.commit()
    yield SimpleNamespace(app=app, db=db, client=app.test_client(), controller=controller)
    with app.app_context():
        db.session.remove(); db.session.execute(text(f'DROP SCHEMA {schema} CASCADE')); db.session.commit()


def call(env, method, path, vendor=1, perms=None, **body):
    headers = {'X-Test-Vendor': str(vendor)}
    if perms:
        headers['X-Test-Perms'] = perms
    return getattr(env.client, method)(f'/api/vendor/{vendor}{path}', json=body or None, headers=headers)


def rows(env, sql, **params):
    with env.app.app_context():
        return [dict(r) for r in env.db.session.execute(text(sql), params).mappings()]


def make_plan(env, **changes):
    res = call(env, 'post', '/membership-plans', **{**PRO, **changes})
    assert res.status_code == 201, res.json
    return res.json['plan']


def sell(env, plan_id, user_id=5, key=None, **body):
    return call(env, 'post', '/memberships/sell', plan_id=plan_id, user_id=user_id, mode_of_payment='upi',
                idempotency_key=key or uuid.uuid4().hex, **body)


def test_owner_sets_up_plans_and_staff_can_only_read(env):
    plan = make_plan(env)
    assert plan['price'] == 499 and plan['perks'] == ['Priority room booking'] and plan['revision'] == 1
    assert call(env, 'post', '/membership-plans', perms='booking.manage', **PRO).status_code == 403
    listed = call(env, 'get', '/membership-plans', perms='booking.manage').json
    assert [p['name'] for p in listed['plans']] == ['Pro'] and listed['settings']['offpeak_start'] == '10:00'
    assert call(env, 'get', '/membership-plans', vendor=2).json['plans'] == []


def test_edit_needs_current_revision_and_archive_stops_sales(env):
    plan = make_plan(env)
    stale = call(env, 'put', f"/membership-plans/{plan['id']}", **{**PRO, 'price': 549, 'revision': 0})
    assert stale.status_code == 409
    edited = call(env, 'put', f"/membership-plans/{plan['id']}", **{**PRO, 'price': 549, 'revision': 1}).json['plan']
    assert edited['price'] == 549 and edited['revision'] == 2
    archived = call(env, 'patch', f"/membership-plans/{plan['id']}", archived=True, revision=2).json['plan']
    assert archived['archived'] and not archived['is_active']
    assert sell(env, plan['id']).status_code == 409


def test_counter_sale_records_a_transaction_and_starts_today(env):
    plan = make_plan(env)
    res = sell(env, plan['id'], expected_total=499)
    assert res.status_code == 201, res.json
    sold = res.json['membership']
    assert sold['plan_name'] == 'Pro' and sold['price'] == 499 and sold['collect'] == 499
    start = date.fromisoformat(sold['starts_on'])
    assert (date.fromisoformat(sold['ends_on']) - start).days == 29
    [tx] = rows(env, 'SELECT * FROM transactions')
    assert tx['booking_type'] == 'membership' and tx['booking_id'] is None and tx['user_id'] == 5
    assert (tx['amount'], tx['mode_of_payment'], tx['settlement_status']) == (499, 'upi', 'completed')


def test_same_key_does_not_sell_twice_and_a_renewal_follows_on(env):
    plan = make_plan(env)
    first = sell(env, plan['id'], key='renew-key-1').json['membership']
    again = sell(env, plan['id'], key='renew-key-1')
    assert again.status_code == 200 and again.json['membership']['id'] == first['id']
    renewal = sell(env, plan['id'], key='renew-key-2').json['membership']
    assert date.fromisoformat(renewal['starts_on']) == date.fromisoformat(first['ends_on']) + timedelta(days=1)
    assert len(rows(env, 'SELECT id FROM transactions')) == 2


def test_price_change_is_caught_before_charging(env):
    plan = make_plan(env)
    res = sell(env, plan['id'], expected_total=199)
    assert res.status_code == 409 and '₹499' in res.json['error']
    assert rows(env, 'SELECT id FROM transactions') == []


@pytest.mark.parametrize('body', [{'mode_of_payment': 'pass'}, {'user_id': 999}, {'idempotency_key': 'x'}])
def test_sale_input_is_checked(env, body):
    plan = make_plan(env)
    payload = {'plan_id': plan['id'], 'user_id': 5, 'mode_of_payment': 'cash', 'idempotency_key': uuid.uuid4().hex, **body}
    assert call(env, 'post', '/memberships/sell', **payload).status_code in (400, 404)


def test_lookup_by_phone_shows_plan_and_birthday_month(env):
    plan = make_plan(env)
    sell(env, plan['id'])
    found = call(env, 'get', '/memberships/lookup?phone=98765%2043210').json
    assert found['user_id'] == 5 and found['membership']['plan']['name'] == 'Pro'
    assert found['membership']['free_minutes_left'] == 30
    assert found['membership']['birthday_month'] == (date.today().month == 12)
    assert call(env, 'get', '/memberships/lookup?user_id=6').json['membership'] is None
    assert call(env, 'get', '/memberships/lookup?user_id=5', vendor=2).json['membership'] is None


def test_quote_uses_the_device_type_and_offpeak_hours(env):
    plan = make_plan(env)
    sell(env, plan['id'])
    call(env, 'put', '/membership-settings', offpeak_start='10:00', offpeak_end='16:00', offpeak_weekdays_only=False)
    day = date.today().isoformat()
    pc = call(env, 'post', '/memberships/quote', user_id=5, game_id=10, gaming_net=200, meals_total=120,
              spans=[{'start': f'{day}T11:00:00', 'end': f'{day}T13:00:00'}]).json
    assert pc['discount']['total'] == 77 and pc['console_group'] == 'pc'
    room = call(env, 'post', '/memberships/quote', user_id=5, game_id=11, gaming_net=400, meals_total=0,
                spans=[{'start': f'{day}T11:00:00', 'end': f'{day}T12:00:00'}]).json
    assert room['discount']['total'] == 40
    assert call(env, 'post', '/memberships/quote', user_id=6, game_id=10, gaming_net=100, meals_total=0,
                spans=[{'start': f'{day}T11:00:00', 'end': f'{day}T12:00:00'}]).json['discount'] is None
    assert call(env, 'post', '/memberships/quote', user_id=5, game_id=20, gaming_net=100, meals_total=0,
                spans=[{'start': f'{day}T11:00:00', 'end': f'{day}T12:00:00'}]).status_code == 400


def quote_sale(env, plan_id, day=None, **body):
    day = (day or date.today()).isoformat()
    return call(env, 'post', '/memberships/quote', **{
        'plan_id': plan_id, 'game_id': 10, 'gaming_net': 200, 'meals_total': 120,
        'spans': [{'start': f'{day}T11:00:00', 'end': f'{day}T13:00:00'}], **body})


def test_quote_previews_a_plan_bought_with_the_booking_and_matches_the_real_bill(env):
    plan = make_plan(env)
    call(env, 'put', '/membership-settings', offpeak_start='10:00', offpeak_end='16:00', offpeak_weekdays_only=False)
    new = quote_sale(env, plan['id']).json  # brand new customer: no user yet
    assert new['discount']['total'] == 77 and new['membership'] is None
    assert new['sale']['collect'] == 499 and new['sale']['covers_session'] is True
    preview = quote_sale(env, plan['id'], user_id=5).json['discount']
    assert rows(env, 'SELECT id FROM gamer_memberships') == [] == rows(env, 'SELECT id FROM transactions')
    sell(env, plan['id'])
    assert call(env, 'post', '/memberships/quote', user_id=5, game_id=10, gaming_net=200, meals_total=120,
                spans=[{'start': f'{date.today()}T11:00:00', 'end': f'{date.today()}T13:00:00'}]).json['discount'] == preview


def test_sale_preview_uses_the_birth_date_being_entered_and_the_plan_dates(env):
    plan = make_plan(env, birthday_discount_percent=30)
    today = date.today()
    born = quote_sale(env, plan['id'], dob=f'2000-{today.month:02d}-01', gaming_net=100, meals_total=0).json['discount']
    assert born['birthday'] and born['gaming_percent'] == 30
    late = quote_sale(env, plan['id'], day=today + timedelta(days=45)).json
    assert late['sale']['covers_session'] is False and late['discount']['total'] == 0
    sell(env, plan['id'])
    renewal = quote_sale(env, plan['id'], user_id=5).json  # already a member: the new one starts later
    assert renewal['sale']['covers_session'] is False


def test_sale_preview_shows_gst_added_on_top_and_refuses_plans_not_on_sale(env):
    plan = make_plan(env)
    with env.app.app_context():
        env.db.session.execute(text("INSERT INTO vendor_tax_profiles(vendor_id,gst_registered,gst_enabled,gst_rate,tax_inclusive) VALUES (1,true,true,18,false)"))
        env.db.session.commit()
    assert quote_sale(env, plan['id']).json['sale']['collect'] == sell(env, plan['id']).json['membership']['collect'] == 589
    assert quote_sale(env, 'x').status_code == 400
    assert quote_sale(env, 999).status_code == 400  # same answer as the sale itself
    call(env, 'patch', f"/membership-plans/{plan['id']}", is_active=False, revision=1)
    assert quote_sale(env, plan['id']).status_code == 409


def age(env, membership_id, days):
    """Pretend the plan was sold ``days`` ago."""
    with env.app.app_context():
        env.db.session.execute(text('UPDATE gamer_memberships SET starts_on=starts_on-:d, ends_on=ends_on-:d WHERE id=:i'), {'d': days, 'i': membership_id})
        env.db.session.commit()


def upgrades(env, user_id=5):
    return call(env, 'get', f'/memberships/customer?user_id={user_id}').json['membership']['upgrades']


def test_upgrade_takes_off_unused_days_and_starts_the_bigger_plan_today(env):
    basic = make_plan(env, name='Basic', price=199, pc_discount_percent=5, free_offpeak_minutes=0)
    pro = make_plan(env)
    old = sell(env, basic['id']).json['membership']
    age(env, old['id'], 11)  # day 12 of 30: 19 days left with today
    [offer] = upgrades(env)
    assert (offer['plan_name'], offer['days_left'], offer['credit'], offer['price'], offer['collect']) == ('Pro', 19, 126, 373, 373)
    preview = quote_sale(env, pro['id'], user_id=5, upgrade_from=old['id']).json
    assert preview['sale']['price'] == 373 and preview['sale']['covers_session'] and preview['discount']['gaming_percent'] == 10
    assert sell(env, pro['id'], upgrade_from=old['id'], expected_total=499).status_code == 409  # not the price shown
    key = uuid.uuid4().hex
    new = sell(env, pro['id'], key=key, upgrade_from=old['id'], expected_total=373)
    assert new.status_code == 201, new.json
    again = sell(env, pro['id'], key=key, upgrade_from=old['id'], expected_total=373)
    assert again.json['created'] is False and again.json['membership']['id'] == new.json['membership']['id']
    member_now = call(env, 'get', '/memberships/lookup?user_id=5').json['membership']
    assert member_now['plan']['name'] == 'Pro' and member_now['free_minutes_left'] == 30 and member_now['upgrades'] == []
    start = date.fromisoformat(member_now['starts_on'])
    assert (date.fromisoformat(member_now['ends_on']) - start).days == 29
    assert [r['status'] for r in rows(env, 'SELECT status FROM gamer_memberships ORDER BY id')] == ['upgraded', 'active']
    assert [r['amount'] for r in rows(env, 'SELECT amount FROM transactions ORDER BY id')] == [199, 373]
    assert len(call(env, 'get', '/members').json['members']) == 1
    # the next step up credits Pro's full price, not only the 373 paid for it
    make_plan(env, name='Elite', price=999)
    assert [(o['plan_name'], o['price']) for o in upgrades(env)] == [('Elite', 500)]


def test_upgrade_moves_a_renewal_already_paid_for(env):
    basic, pro = make_plan(env, name='Basic', price=199), make_plan(env)
    first = sell(env, basic['id']).json['membership']
    age(env, first['id'], 10)
    renewal = sell(env, basic['id']).json['membership']
    new = sell(env, pro['id'], upgrade_from=first['id']).json['membership']
    [moved] = rows(env, 'SELECT starts_on, ends_on FROM gamer_memberships WHERE id=:i', i=renewal['id'])
    assert moved['starts_on'] == date.fromisoformat(new['ends_on']) + timedelta(days=1)
    assert (moved['ends_on'] - moved['starts_on']).days == 29


def test_only_a_bigger_plan_on_the_current_membership_is_an_upgrade(env):
    basic, pro = make_plan(env, name='Basic', price=199), make_plan(env)
    member_of = sell(env, pro['id']).json['membership']
    assert upgrades(env) == []
    assert sell(env, basic['id'], upgrade_from=member_of['id']).status_code == 409
    assert sell(env, pro['id'], upgrade_from=member_of['id']).status_code == 409
    assert sell(env, pro['id'], upgrade_from=999).status_code == 409
    assert sell(env, pro['id'], user_id=6, upgrade_from=member_of['id'], customer={'dob': '2001-01-01'}).status_code == 409
    assert len(rows(env, 'SELECT id FROM transactions')) == 1
    assert rows(env, "SELECT id FROM gamer_memberships WHERE status='upgraded'") == []


def test_free_minutes_used_by_a_cancelled_booking_come_back(env):
    plan = make_plan(env)
    sell(env, plan['id'])
    with env.app.app_context():
        from services.memberships import active_membership, record_free_minutes
        m = active_membership(1, 5)
        env.db.session.execute(text("INSERT INTO bookings VALUES (100,'confirmed'),(101,'cancelled')"))
        record_free_minutes(m, 100, 20, 33)
        record_free_minutes({**m}, 101, 10, 17)
        env.db.session.commit()
        assert active_membership(1, 5)['free_minutes_left'] == 10


def test_food_sale_gives_member_food_discount_only_when_asked(env):
    plan = make_plan(env)
    sell(env, plan['id'])
    plain = call(env, 'post', '/meal-sales', items=[{'menu_item_id': 11, 'quantity': 2}], mode_of_payment='cash',
                 customer_phone='9876543210', idempotency_key=uuid.uuid4().hex).json['sale']
    assert plain['total'] == 200
    member_sale = call(env, 'post', '/meal-sales', items=[{'menu_item_id': 11, 'quantity': 2}], mode_of_payment='cash',
                       customer_phone='9876543210', apply_membership=True, discount=10, expected_total=171,
                       idempotency_key=uuid.uuid4().hex)
    assert member_sale.status_code == 201, member_sale.json
    sale = member_sale.json['sale']
    assert (sale['discount'], sale['total'], sale['member_discount']) == (29, 171, 19)
    stranger = call(env, 'post', '/meal-sales', items=[{'menu_item_id': 11, 'quantity': 1}], mode_of_payment='cash',
                    customer_phone='9123456780', apply_membership=True, idempotency_key=uuid.uuid4().hex).json['sale']
    assert stranger['total'] == 100


# ---------- member details, Member ID, birthday month and email ----------

@pytest.fixture
def mails(env, monkeypatch):
    sent = []
    mod = types.ModuleType('services.hash_mail')
    mod.send_template = lambda key, to, ctx, **kw: sent.append((key, to, ctx)) or True
    monkeypatch.setitem(sys.modules, 'services.hash_mail', mod)
    return sent


def test_membership_needs_a_birth_date_and_a_phone(env, mails):
    plan = make_plan(env)
    no_dob = sell(env, plan['id'], user_id=6)
    assert no_dob.status_code == 400 and 'date of birth' in no_dob.json['error']
    no_phone = sell(env, plan['id'], user_id=7, customer={'dob': '2012-05-01'})
    assert no_phone.status_code == 400 and 'phone' in no_phone.json['error']
    for bad in ({'dob': '2999-01-01'}, {'dob': '01/05/2000'}, {'dob': '1800-01-01'}, {'dob': '2000-05-01', 'email': 'x'},
                {'dob': '2000-05-01', 'phone': '123'}):
        assert sell(env, plan['id'], user_id=6, customer=bad).status_code == 400, bad
    assert rows(env, 'SELECT id FROM transactions') == [] and rows(env, 'SELECT * FROM cafe_member_profiles') == []
    assert sell(env, plan['id'], user_id=7, customer={'dob': '2012-05-01', 'phone': '+91 98220 11223'}).status_code == 201
    assert rows(env, 'SELECT dob FROM users WHERE id=7') == [{'dob': None}]  # the Hash account is not edited


def test_member_id_finds_the_member_and_survives_renewal(env, mails):
    plan = make_plan(env)
    code = sell(env, plan['id'], user_id=6, customer={'dob': '1999-05-01'}).json['membership']['member_code']
    assert code.startswith('HM-') and len(code) == 9
    assert sell(env, plan['id'], user_id=6).json['membership']['member_code'] == code
    for typed in (code, code.lower(), code[3:]):
        found = call(env, 'get', f'/memberships/lookup?code={typed}').json
        assert found['user_id'] == 6 and found['membership']['member_code'] == code
    assert call(env, 'get', f'/memberships/lookup?code={code}', vendor=2).json['membership'] is None


def test_phone_taken_at_the_desk_finds_the_member(env, mails):
    plan = make_plan(env)
    sell(env, plan['id'], user_id=7, customer={'dob': '2012-05-01', 'phone': '9822011223'})
    assert call(env, 'get', '/memberships/lookup?phone=9822011223').json['user_id'] == 7
    sale = call(env, 'post', '/meal-sales', items=[{'menu_item_id': 11, 'quantity': 1}], mode_of_payment='cash',
                customer_phone='9822011223', apply_membership=True, idempotency_key=uuid.uuid4().hex).json['sale']
    assert sale['total'] == 90


def test_member_card_is_emailed_once_and_can_be_sent_again(env, mails):
    plan = make_plan(env, birthday_discount_percent=20)
    body = dict(user_id=6, customer={'dob': '1999-05-01', 'email': 'Meera@Example.com'})
    res = sell(env, plan['id'], key='mail-key-1', **body)
    assert res.json['email_to'] == 'meera@example.com'
    sell(env, plan['id'], key='mail-key-1', **body)
    [(key, to, ctx)] = mails
    assert key == 'gamer.membership_card' and to == ['meera@example.com']
    assert ctx['member_code'] == res.json['membership']['member_code'] and ctx['cafe_name'] == 'EPlayy'
    assert ctx['benefits'] == ['10% off gaming', '10% off food and drinks', '30 free off-peak PC minutes',
                               '20% off gaming in your birthday month', 'Priority room booking']
    assert call(env, 'post', f"/memberships/{res.json['membership']['id']}/email").status_code == 200 and len(mails) == 2
    assert call(env, 'post', f"/memberships/{res.json['membership']['id']}/email", vendor=2).status_code == 409


def test_no_email_is_not_a_problem(env, mails):
    res = sell(env, make_plan(env)['id'])
    assert res.status_code == 201 and res.json['email_to'] is None and mails == []


def test_a_broken_mailer_never_fails_the_sale(env, monkeypatch):
    mod = types.ModuleType('services.hash_mail')
    def boom(*a, **k): raise RuntimeError('smtp down')
    mod.send_template = boom
    monkeypatch.setitem(sys.modules, 'services.hash_mail', mod)
    res = sell(env, make_plan(env)['id'], customer={'email': 'a@b.co'})
    assert res.status_code == 201 and res.json['email_to'] is None
    assert len(rows(env, 'SELECT id FROM gamer_memberships')) == 1


def test_other_cafes_details_are_not_shown_before_a_sale(env, mails):
    sell(env, make_plan(env)['id'], user_id=6, customer={'dob': '1999-05-01', 'email': 'm@x.in'})
    mine = call(env, 'get', '/memberships/customer?user_id=6').json
    assert mine['customer']['dob'] == '1999-05-01' and mine['customer']['email'] == 'm@x.in' and mine['renewal_starts']
    other = call(env, 'get', '/memberships/customer?user_id=6', vendor=2).json
    assert other['customer']['dob'] is None and not other['customer']['has_dob'] and other['membership'] is None
    account = call(env, 'get', '/memberships/customer?user_id=5', vendor=2).json['customer']
    assert account['has_dob'] and account['dob'] is None and account['phone'] is None


def quote_pc(env, user_id, day):
    return call(env, 'post', '/memberships/quote', user_id=user_id, game_id=10, gaming_net=200, meals_total=100,
                spans=[{'start': f'{day}T18:00:00', 'end': f'{day}T20:00:00'}]).json


def test_birthday_month_percent_comes_off_gaming_by_itself(env, mails):
    today = date.today()
    plan = make_plan(env, birthday_discount_percent=25)
    sell(env, plan['id'], user_id=6, customer={'dob': f'1999-{today.month:02d}-01'})
    q = quote_pc(env, 6, today.isoformat())
    assert q['membership']['birthday_month'] and q['discount']['birthday']
    assert (q['discount']['gaming_percent'], q['discount']['gaming_discount'], q['discount']['food_discount']) == (25, 50, 10)
    other_month = today.month % 12 + 1
    call(env, 'put', '/members/6/details', dob=f'1999-{other_month:02d}-01')
    q = quote_pc(env, 6, today.isoformat())
    assert not q['discount']['birthday'] and q['discount']['gaming_discount'] == 20


def test_birthday_percent_below_the_plan_percent_never_costs_the_member(monkeypatch):
    m = load_service(monkeypatch)
    who = {**member({**PRO, 'birthday_discount_percent': 5}, left=0), 'birthday_month': True}
    d = m.member_discount(who, 'pc', 200, 0, 60, 0)
    assert d['gaming_discount'] == 20 and d['birthday'] is False


def test_member_sold_before_this_change_gets_an_id_the_offer_and_a_reminder(env, mails):
    plan = make_plan(env, birthday_discount_percent=30)
    sell(env, plan['id'], user_id=6, customer={'dob': '1999-05-01'})
    with env.app.app_context():  # what an older sale looks like
        env.db.session.execute(text("DELETE FROM cafe_member_profiles"))
        env.db.session.execute(text("UPDATE gamer_memberships SET plan = plan - 'birthday_discount_percent'"))
        env.db.session.execute(text((ROOT / 'sql/20261223_membership_customers.sql').read_text()))
        env.db.session.commit()
    [row] = call(env, 'get', '/members').json['members']
    assert row['member_code'].startswith('HM-') and row['birthday'] is None
    found = call(env, 'get', f"/memberships/lookup?code={row['member_code']}").json['membership']
    assert found['dob_missing'] and found['plan']['birthday_discount_percent'] == 30
    today = date.today()
    saved = call(env, 'put', '/members/6/details', dob=f'1999-{today.month:02d}-01')
    assert saved.json['member_code'] == row['member_code']
    assert quote_pc(env, 6, today.isoformat())['discount']['gaming_percent'] == 30
    assert call(env, 'put', '/members/5/details', dob='1999-01-01').status_code == 404


# ---------- passes sold at the counter (real pass ORM models) ----------

@pytest.fixture
def pass_env(monkeypatch):
    import importlib.util
    from datetime import time as clock
    uri = os.getenv('DESK_TEST_URI')
    if not uri:
        pytest.skip('DESK_TEST_URI required')
    schema = 'passsale_' + uuid.uuid4().hex
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=uri,
                      SQLALCHEMY_ENGINE_OPTIONS={'connect_args': {'options': f'-csearch_path={schema}'}})
    db = SQLAlchemy(app)
    for name in ('db', 'models', 'services', 'controllers'):
        mod = types.ModuleType(name); mod.__path__ = [str(ROOT / name)] if name in ('services', 'controllers') else []
        monkeypatch.setitem(sys.modules, name, mod)
    ext = types.ModuleType('db.extensions'); ext.db = db; monkeypatch.setitem(sys.modules, 'db.extensions', ext)

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, ROOT / path); m = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, m); spec.loader.exec_module(m); return m

    def expose(name, cls):
        mod = types.ModuleType(name); setattr(mod, cls.__name__, cls); monkeypatch.setitem(sys.modules, name, mod)

    class User(db.Model):
        __tablename__ = 'users'
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String, default='Gamer')
        dob = db.Column(db.Date)

    class Vendor(db.Model):
        __tablename__ = 'vendors'
        id = db.Column(db.Integer, primary_key=True)
        transactions = db.relationship('Transaction', back_populates='vendor')

    class Booking(db.Model):
        __tablename__ = 'bookings'
        id = db.Column(db.Integer, primary_key=True)
        transaction = db.relationship('Transaction', back_populates='booking')

    class Slot(db.Model):
        __tablename__ = 'slots'
        id = db.Column(db.Integer, primary_key=True)
        start_time = db.Column(db.Time)
        end_time = db.Column(db.Time)
    for name, cls in [('user', User), ('vendor', Vendor), ('booking', Booking), ('slot', Slot)]:
        expose('models.' + name, cls)
    passes = load('models.passModels', 'models/passModels.py')
    load('models.transaction', 'models/transaction.py')
    load('models.passPurchase', 'models/passPurchase.py')
    load('services.pass_service', 'services/pass_service.py')

    def permission(*allowed):
        def decorate(fn):
            @wraps(fn)
            def wrapped(*args, **kwargs):
                g.vendor_claims = {'staff': {'id': 7, 'name': 'Asha', 'role': 'cashier'}}
                return fn(*args, **kwargs)
            return wrapped
        return decorate
    access = types.ModuleType('services.vendor_access'); access.require_vendor_permission = permission
    monkeypatch.setitem(sys.modules, 'services.vendor_access', access)
    guard = types.ModuleType('services.cash_shift_guard'); guard.cash_shift_block = lambda v, mode: None
    monkeypatch.setitem(sys.modules, 'services.cash_shift_guard', guard)
    for name in ('services.memberships', 'services.member_profiles', 'services.walkin_contact', 'controllers.memberships', 'controllers.desk_meal_sale'):
        monkeypatch.delitem(sys.modules, name, raising=False)
    controller = importlib.import_module('controllers.memberships')
    app.register_blueprint(controller.memberships, url_prefix='/api')
    with app.app_context():
        with db.engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA {schema}'))
        db.create_all()
        db.session.execute(text('CREATE TABLE contact_info(id serial primary key, phone text, email text, parent_id integer, parent_type text)'))
        db.session.execute(text('''CREATE TABLE vendor_tax_profiles(id serial primary key, vendor_id integer, gst_registered boolean,
            gst_enabled boolean, gst_rate float, tax_inclusive boolean, state_code text, place_of_supply_state_code text)'''))
        db.session.commit()
        db.session.execute(text((ROOT / 'sql/20261222_memberships.sql').read_text()))
        db.session.execute(text((ROOT / 'sql/20261223_membership_customers.sql').read_text()))
        db.session.add_all([User(id=5, name='Ravi'), Vendor(id=1), Vendor(id=2)])
        db.session.flush()
        db.session.add_all([
            passes.CafePass(id=1, vendor_id=1, name='PC 5 hours', price=450, days_valid=60, pass_mode='hour_based',
                            total_hours=5, hour_calculation_mode='actual_duration', pc_only=True),
            passes.CafePass(id=2, vendor_id=2, name='Other cafe', price=450, days_valid=60, pass_mode='hour_based',
                            total_hours=5, hour_calculation_mode='actual_duration'),
            passes.CafePass(id=3, vendor_id=1, name='Weekend', price=99.5, days_valid=2, pass_mode='date_based'),
        ])
        db.session.commit()
    yield SimpleNamespace(app=app, db=db, client=app.test_client(), passes=passes)
    with app.app_context():
        db.session.remove()
        with db.engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA {schema} CASCADE'))
        db.engine.dispose()


def sell_pass(env, vendor=1, **body):
    body.setdefault('cafe_pass_id', 1); body.setdefault('user_id', 5); body.setdefault('mode_of_payment', 'cash')
    body.setdefault('idempotency_key', uuid.uuid4().hex)
    return env.client.post(f'/api/vendor/{vendor}/passes/sell', json=body)


def test_counter_pass_sale_gives_the_hours_and_records_payment(pass_env):
    res = sell_pass(pass_env, idempotency_key='desk-pass-1', expected_total=450)
    assert res.status_code == 201, res.json
    assert res.json['user_pass']['remaining_hours'] == 5.0 and res.json['collect'] == 450
    again = sell_pass(pass_env, idempotency_key='desk-pass-1')
    assert again.status_code == 200 and again.json['user_pass']['id'] == res.json['user_pass']['id']
    [tx] = rows(pass_env, 'SELECT * FROM transactions')
    assert (tx['booking_type'], tx['amount'], tx['mode_of_payment'], tx['source_channel']) == ('pass_purchase', 450, 'cash', 'dashboard')


@pytest.mark.parametrize('body,status', [({'cafe_pass_id': 2}, 404), ({'cafe_pass_id': 3}, 400),
                                         ({'expected_total': 400}, 409), ({'user_id': 77}, 404)])
def test_counter_pass_sale_checks(pass_env, body, status):
    assert sell_pass(pass_env, **body).status_code == status
    assert rows(pass_env, 'SELECT id FROM transactions') == []


def test_todays_desk_sales_lists_passes_for_this_cafe(pass_env):
    sell_pass(pass_env, customer={'dob': '2001-02-03'})
    [sale] = pass_env.client.get('/api/vendor/1/desk-pass-sales').json['sales']
    assert (sale['kind'], sale['item_name'], sale['collect'], sale['customer_name']) == ('pass', 'PC 5 hours', 450, 'Ravi')
    assert pass_env.client.get('/api/vendor/2/desk-pass-sales').json['sales'] == []
    [saved] = rows(pass_env, 'SELECT dob, member_code FROM cafe_member_profiles')
    assert str(saved['dob']) == '2001-02-03' and saved['member_code'] is None
