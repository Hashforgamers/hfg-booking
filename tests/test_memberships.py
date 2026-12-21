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
CREATE TABLE contact_info(id serial primary key, phone text, parent_id integer, parent_type text);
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
INSERT INTO users VALUES (5,'Ravi', '2000-12-03'),(6,'Meera', NULL);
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
    for name in ('services.memberships', 'controllers.memberships', 'controllers.desk_meal_sale'):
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
    for name in ('services.memberships', 'controllers.memberships', 'controllers.desk_meal_sale'):
        monkeypatch.delitem(sys.modules, name, raising=False)
    controller = importlib.import_module('controllers.memberships')
    app.register_blueprint(controller.memberships, url_prefix='/api')
    with app.app_context():
        with db.engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA {schema}'))
        db.create_all()
        db.session.execute(text('CREATE TABLE contact_info(id serial primary key, phone text, parent_id integer, parent_type text)'))
        db.session.execute(text('''CREATE TABLE vendor_tax_profiles(id serial primary key, vendor_id integer, gst_registered boolean,
            gst_enabled boolean, gst_rate float, tax_inclusive boolean, state_code text, place_of_supply_state_code text)'''))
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
