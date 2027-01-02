"""Food and drinks sold at the desk without a gaming session.
Run with DESK_TEST_URI pointing at a disposable PostgreSQL database."""
import importlib
import os
import sys
import types
import uuid
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask, g, jsonify, request
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]

SCHEMA = '''
CREATE TABLE vendors(id integer primary key, cafe_name text);
CREATE TABLE contact_info(id serial primary key, phone text, parent_id integer, parent_type text);
CREATE TABLE monthly_credit_accounts(id serial primary key, vendor_id integer, user_id integer);
CREATE TABLE cafe_member_profiles(vendor_id integer, user_id integer);
CREATE TABLE booking_squad_members(booking_id integer, member_user_id integer);
INSERT INTO cafe_member_profiles VALUES (1,8),(2,9);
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
INSERT INTO vendors VALUES (1,'Cafe One'),(2,'Cafe Two');
INSERT INTO extra_service_categories VALUES (1,1,'Drinks',true),(2,2,'Other cafe',true),(3,1,'Hidden',false);
INSERT INTO extra_service_menus(id,category_id,name,price,is_active,stock_quantity) VALUES
 (11,1,'Cold coffee',89.5,true,NULL),(12,1,'Maggi',60,true,3),(13,1,'Old item',50,false,NULL),
 (21,2,'Not ours',40,true,NULL),(31,3,'In hidden category',30,true,NULL);
INSERT INTO contact_info(phone,parent_id,parent_type) VALUES ('+91 98765 43210',5,'user');
'''


@pytest.fixture
def env(monkeypatch):
    uri = os.getenv('DESK_TEST_URI')
    if not uri:
        pytest.skip('DESK_TEST_URI required')
    schema = 'mealsale_' + uuid.uuid4().hex
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=uri,
                      SQLALCHEMY_ENGINE_OPTIONS={'connect_args': {'options': f'-csearch_path={schema}'}})
    db = SQLAlchemy(app)
    for pkg in ('services', 'controllers'):
        mod = types.ModuleType(pkg); mod.__path__ = [str(ROOT / pkg)]; monkeypatch.setitem(sys.modules, pkg, mod)
    ext = types.ModuleType('db.extensions'); ext.db = db; monkeypatch.setitem(sys.modules, 'db.extensions', ext)

    def permission(*_):
        def decorate(fn):
            @wraps(fn)
            def wrapped(*args, **kwargs):
                if request.headers.get('X-Test-Vendor') != str(kwargs['vendor_id']):
                    return jsonify(error='denied'), 403
                g.vendor_claims = {'staff': {'id': 7, 'name': 'Asha', 'role': 'cashier'}}
                return fn(*args, **kwargs)
            return wrapped
        return decorate
    access = types.ModuleType('services.vendor_access'); access.require_vendor_permission = permission
    monkeypatch.setitem(sys.modules, 'services.vendor_access', access)
    monkeypatch.delitem(sys.modules, 'controllers.desk_meal_sale', raising=False)
    monkeypatch.delitem(sys.modules, 'services.desk_payments', raising=False)
    controller = importlib.import_module('controllers.desk_meal_sale')
    emitted = []
    app.extensions['socketio'] = SimpleNamespace(emit=lambda *a, **k: emitted.append((a, k)))
    app.register_blueprint(controller.desk_meal_sale, url_prefix='/api')
    with app.app_context():
        db.session.execute(text(f'CREATE SCHEMA {schema}')); db.session.commit()
        db.session.execute(text(SCHEMA))
        # The live table's rule about rows with no gamer.
        db.session.execute(text((ROOT / 'sql/20261224_walkin_food_sales.sql').read_text()))
        db.session.execute(text((ROOT / 'sql/20261221_desk_meal_sales.sql').read_text()))
        db.session.commit()
    yield SimpleNamespace(app=app, db=db, client=app.test_client(), emitted=emitted)
    with app.app_context():
        db.session.remove(); db.session.execute(text(f'DROP SCHEMA {schema} CASCADE')); db.session.commit()


def rows(env, sql, **params):
    with env.app.app_context():
        return [dict(r) for r in env.db.session.execute(text(sql), params).mappings()]


def sell(env, vendor=1, key=None, **body):
    body.setdefault('items', [{'menu_item_id': 11, 'quantity': 2}])
    body.setdefault('mode_of_payment', 'cash')
    body['idempotency_key'] = key or uuid.uuid4().hex
    return env.client.post(f'/api/vendor/{vendor}/meal-sales', json=body, headers={'X-Test-Vendor': str(vendor)})


def test_sale_records_a_completed_booking_less_transaction_in_whole_rupees(env):
    res = sell(env, items=[{'menu_item_id': 11, 'quantity': 2}, {'menu_item_id': 12, 'quantity': 1}],
               mode_of_payment='upi', customer_name='  Ravi  ', discount=9)
    assert res.status_code == 201, res.json
    sale = res.json['sale']
    assert (sale['subtotal'], sale['discount'], sale['total'], sale['collect']) == (239, 9, 230, 230)
    assert sale['customer_name'] == 'Ravi' and sale['mode_of_payment'] == 'upi'
    [tx] = rows(env, 'SELECT * FROM transactions')
    assert tx['booking_id'] is None and tx['booking_type'] == 'meals_only'
    assert tx['settlement_status'] == 'completed' and tx['payment_use_case'] == 'upi'
    assert (tx['amount'], tx['original_amount'], tx['meals_amount'], tx['waive_off_amount']) == (230, 239, 239, 9)
    assert tx['initiated_by_staff_name'] == 'Asha' and tx['source_channel'] == 'dashboard'
    assert rows(env, 'SELECT stock_quantity FROM extra_service_menus WHERE id=12')[0]['stock_quantity'] == 2
    assert env.emitted[0][0][0] == 'desk_meal_sale'


def test_sale_paid_part_cash_part_upi(env):
    res = sell(env, items=[{'menu_item_id': 11, 'quantity': 2}], payments=[{'mode': 'cash', 'amount': 100}, {'mode': 'upi', 'amount': 79}])
    assert res.status_code == 201, res.json
    assert res.json['sale']['collect'] == 179 and res.json['sale']['mode_of_payment'] == 'cash'
    paid = rows(env, 'SELECT mode_of_payment, amount, meals_amount FROM transactions ORDER BY amount')
    assert [(r['mode_of_payment'], r['amount'], r['meals_amount']) for r in paid] == [('upi', 79, 79), ('cash', 100, 100)]
    short = sell(env, payments=[{'mode': 'cash', 'amount': 100}])
    assert short.status_code == 409 and 'add up to' in short.json['error']
    assert len(rows(env, 'SELECT id FROM transactions')) == 2


def test_same_request_key_does_not_charge_twice(env):
    first = sell(env, key='same-key-123')
    again = sell(env, key='same-key-123')
    assert first.status_code == 201 and again.status_code == 200
    assert again.json['sale']['id'] == first.json['sale']['id']
    assert len(rows(env, 'SELECT id FROM transactions')) == 1


@pytest.mark.parametrize('item', [13, 21, 31, 999])
def test_only_active_items_from_this_cafe(env, item):
    res = sell(env, items=[{'menu_item_id': item, 'quantity': 1}])
    assert res.status_code == 409
    assert rows(env, 'SELECT id FROM transactions') == []


def test_not_enough_stock_is_refused_and_nothing_saved(env):
    res = sell(env, items=[{'menu_item_id': 12, 'quantity': 4}])
    assert res.status_code == 409 and 'Only 3' in res.json['error']
    assert rows(env, 'SELECT stock_quantity FROM extra_service_menus WHERE id=12')[0]['stock_quantity'] == 3


@pytest.mark.parametrize('body', [
    {'items': []}, {'mode_of_payment': 'pending'}, {'mode_of_payment': 'monthly_credit'},
    {'discount': 10.5}, {'discount': 500}, {'items': [{'menu_item_id': 11, 'quantity': 0}]},
    {'customer_phone': '12345'},
])
def test_bad_requests(env, body):
    assert sell(env, **body).status_code in (400, 409)
    assert rows(env, 'SELECT id FROM transactions') == []


def test_price_change_since_the_screen_loaded_is_refused(env):
    res = sell(env, expected_total=170)
    assert res.status_code == 409 and '₹179' in res.json['error']
    assert sell(env, expected_total=179).status_code == 201


def test_phone_links_an_existing_gamer(env):
    sale = sell(env, customer_phone='98765-43210').json['sale']
    assert sale['user_id'] == 5
    assert rows(env, 'SELECT user_id FROM transactions')[0]['user_id'] == 5


def test_picked_gamer_without_a_phone_is_linked(env):
    assert sell(env, customer_name='Kid', customer_id=8).json['sale']['user_id'] == 8
    # The gamer staff picked wins over whoever else has that number.
    assert sell(env, customer_id=8, customer_phone='9876543210').json['sale']['user_id'] == 8


@pytest.mark.parametrize('customer_id', [9, 'x', True, -1, 10**12, None])
def test_unknown_picked_gamer_never_stops_the_sale(env, customer_id):
    res = sell(env, customer_id=customer_id)
    assert res.status_code == 201 and res.json['sale']['user_id'] is None


def test_sale_needs_no_customer_details(env):
    sale = sell(env).json['sale']
    assert (sale['customer_name'], sale['customer_phone'], sale['user_id']) == ('Walk-in customer', None, None)


def test_only_food_sales_may_have_no_gamer(env):
    from sqlalchemy.exc import IntegrityError
    assert sell(env, customer_name='New face', customer_phone='9000000001').status_code == 201
    with env.app.app_context(), pytest.raises(IntegrityError):
        env.db.session.execute(text("UPDATE transactions SET booking_type='booking'"))


def test_gst_exclusive_collects_tax_on_top(env):
    with env.app.app_context():
        env.db.session.execute(text("INSERT INTO vendor_tax_profiles(vendor_id,gst_registered,gst_enabled,gst_rate,"
                                    "tax_inclusive,state_code,place_of_supply_state_code) VALUES (1,true,true,5,false,'29','29')"))
        env.db.session.commit()
    sale = sell(env, items=[{'menu_item_id': 12, 'quantity': 1}]).json['sale']
    assert sale['total'] == 60 and sale['collect'] == 63
    tx = rows(env, 'SELECT cgst_amount, sgst_amount, total_with_tax FROM transactions')[0]
    assert (tx['cgst_amount'], tx['sgst_amount'], tx['total_with_tax']) == (1.5, 1.5, 63)


def test_list_shows_todays_sales_for_this_cafe_only(env):
    sell(env); sell(env, vendor=2, items=[{'menu_item_id': 21, 'quantity': 1}])
    res = env.client.get('/api/vendor/1/meal-sales', headers={'X-Test-Vendor': '1'})
    assert res.status_code == 200 and len(res.json['sales']) == 1 and res.json['total'] == 179
    assert env.client.get('/api/vendor/1/meal-sales', headers={'X-Test-Vendor': '2'}).status_code == 403
