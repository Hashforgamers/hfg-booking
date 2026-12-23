"""Returning part of an extra order (session meals and food-only sales).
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
CREATE TABLE available_games(id integer primary key, vendor_id integer);
CREATE TABLE bookings(id integer primary key, game_id integer, user_id integer, slot_id integer);
CREATE TABLE contact_info(id serial primary key, phone text, parent_id integer, parent_type text);
CREATE TABLE vendor_tax_profiles(id serial primary key, vendor_id integer, gst_registered boolean, gst_enabled boolean,
 gst_rate float, tax_inclusive boolean, state_code text, place_of_supply_state_code text);
CREATE TABLE extra_service_categories(id integer primary key, vendor_id integer, name text, is_active boolean);
CREATE TABLE extra_service_menus(id integer primary key, category_id integer, name text, price float,
 is_active boolean, stock_quantity integer, stock_unit text DEFAULT 'units');
CREATE TABLE booking_extra_services(id serial primary key, booking_id integer NOT NULL REFERENCES bookings(id),
 menu_item_id integer NOT NULL, quantity integer NOT NULL DEFAULT 1, unit_price float NOT NULL, total_price float NOT NULL);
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
INSERT INTO available_games VALUES (10,1),(20,2);
INSERT INTO bookings VALUES (100,10,5,1),(101,10,5,1),(200,20,6,2);
INSERT INTO extra_service_categories VALUES (1,1,'Drinks',true),(2,2,'Other cafe',true);
INSERT INTO extra_service_menus(id,category_id,name,price,is_active,stock_quantity) VALUES
 (11,1,'Coke',40,true,10),(12,1,'Cold coffee',89.5,true,NULL),(21,2,'Not ours',40,true,5);
'''

MEAL_TX = '''INSERT INTO transactions(booking_id,vendor_id,user_id,booked_date,booking_date,booking_time,user_name,
 amount,original_amount,mode_of_payment,payment_use_case,booking_type,settlement_status,meals_amount,base_amount,
 taxable_amount,cgst_amount,sgst_amount,total_with_tax,gst_rate)
 VALUES (:b,1,5,current_date,current_date,'10:00','Ravi',:amount,:amount,:mode,:use,:kind,:status,:meals,:base,
 :taxable,:cgst,:sgst,:twt,:rate) RETURNING id'''


@pytest.fixture
def env(monkeypatch):
    uri = os.getenv('DESK_TEST_URI')
    if not uri:
        pytest.skip('DESK_TEST_URI required')
    schema = 'mealret_' + uuid.uuid4().hex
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
    for name in ('controllers.desk_meal_sale', 'controllers.meal_returns', 'services.cash_shift_guard'):
        monkeypatch.delitem(sys.modules, name, raising=False)
    sale_controller = importlib.import_module('controllers.desk_meal_sale')
    controller = importlib.import_module('controllers.meal_returns')
    emitted = []
    app.extensions['socketio'] = SimpleNamespace(emit=lambda *a, **k: emitted.append((a, k)))
    app.register_blueprint(sale_controller.desk_meal_sale, url_prefix='/api')
    app.register_blueprint(controller.meal_returns, url_prefix='/api')
    with app.app_context():
        db.session.execute(text(f'CREATE SCHEMA {schema}')); db.session.commit()
        db.session.execute(text(SCHEMA))
        # The live table's rule about rows with no gamer.
        db.session.execute(text((ROOT / 'sql/20261224_walkin_food_sales.sql').read_text()))
        db.session.execute(text((ROOT / 'sql/20261221_desk_meal_sales.sql').read_text()))
        migration = (ROOT / 'sql/20261221_meal_returns.sql').read_text()
        db.session.execute(text(migration))
        db.session.execute(text(migration))  # repeatable
        db.session.commit()
    yield SimpleNamespace(app=app, db=db, client=app.test_client(), emitted=emitted)
    with app.app_context():
        db.session.remove(); db.session.execute(text(f'DROP SCHEMA {schema} CASCADE')); db.session.commit()


def rows(env, sql, **params):
    with env.app.app_context():
        return [dict(r) for r in env.db.session.execute(text(sql), params).mappings()]


def run(env, sql, **params):
    with env.app.app_context():
        result = env.db.session.execute(text(sql), params)
        value = result.scalar() if result.returns_rows else None
        env.db.session.commit()
        return value


def order(env, booking=100, item=11, qty=5, price=40, status='pending', mode='pending', kind='additional_meals',
          rate=0.0, meals=None):
    """A meal line plus the charge that billed it, as add-meals records them."""
    run(env, 'INSERT INTO booking_extra_services(booking_id,menu_item_id,quantity,unit_price,total_price) VALUES (:b,:i,:q,:p,:t)',
        b=booking, i=item, q=qty, p=price, t=price * qty)
    amount = meals if meals is not None else price * qty
    tax = round(amount * rate / 100, 2)
    return run(env, MEAL_TX, b=booking, amount=amount, mode=mode, use='pay_at_cafe' if status == 'pending' else mode,
               kind=kind, status=status, meals=amount, base=0, taxable=amount if rate else 0,
               cgst=tax / 2, sgst=tax / 2, twt=amount + tax if rate else 0, rate=rate)


def give_back(env, booking=100, vendor=1, **body):
    body.setdefault('items', [{'menu_item_id': 11, 'quantity': 1}])
    return env.client.post(f'/api/vendor/{vendor}/bookings/{booking}/meals/return', json=body,
                           headers={'X-Test-Vendor': str(vendor)})


def line(env, booking=100):
    return rows(env, 'SELECT quantity, returned_quantity, total_price FROM booking_extra_services WHERE booking_id=:b ORDER BY id', b=booking)


def stock(env, item=11):
    return rows(env, 'SELECT stock_quantity FROM extra_service_menus WHERE id=:i', i=item)[0]['stock_quantity']


def test_unpaid_return_takes_it_off_the_bill_and_puts_it_back_in_stock(env):
    tx = order(env)
    res = give_back(env, reason='  not   opened ', idempotency_key='return-key-1')
    assert res.status_code == 201, res.json
    body = res.json
    assert (body['amount'], body['bill_reduced'], body['refunded']) == (40, 40, 0)
    assert body['payment_status'] == {'total_charged': 160, 'amount_paid': 0, 'amount_due': 160}
    assert line(env) == [{'quantity': 4, 'returned_quantity': 1, 'total_price': 160}]
    [charge] = rows(env, 'SELECT amount, original_amount, meals_amount, settlement_status FROM transactions WHERE id=:i', i=tx)
    assert charge == {'amount': 160, 'original_amount': 160, 'meals_amount': 160, 'settlement_status': 'pending'}
    assert len(rows(env, 'SELECT id FROM transactions')) == 1  # no refund row for an unpaid bill
    assert stock(env) == 11
    [log] = rows(env, 'SELECT quantity, amount, bill_reduced, refunded, restocked, reason, staff_name FROM meal_returns')
    assert log == {'quantity': 1, 'amount': 40, 'bill_reduced': 40, 'refunded': 0, 'restocked': True,
                   'reason': 'not opened', 'staff_name': 'Asha'}
    events = [a[0] for a, _ in env.emitted]
    assert events == ['booking_meal_returned', 'booking_payment_update']
    update = env.emitted[1][0][1]
    assert update['event'] == 'meals_returned' and update['amount_added'] == -40 and update['bookingId'] == 100
    assert set(update) >= {'vendorId', 'bookingId', 'slotId', 'userId', 'username', 'game_id', 'date',
                           'settle_on_release', 'payment_use_case', 'settlement_status', 'amount_added'}


def test_cannot_return_more_than_is_left(env):
    order(env, qty=2)
    assert give_back(env, items=[{'menu_item_id': 11, 'quantity': 2}]).status_code == 201
    res = give_back(env, items=[{'menu_item_id': 11, 'quantity': 1}])
    assert res.status_code == 409 and 'Only 0' in res.json['error']
    assert line(env) == [{'quantity': 0, 'returned_quantity': 2, 'total_price': 0}]


@pytest.mark.parametrize('items', [
    [], [{'menu_item_id': 11, 'quantity': 0}], [{'menu_item_id': 11, 'quantity': -1}],
    [{'menu_item_id': 11, 'quantity': 1.5}], [{'quantity': 1}], [{'menu_item_id': 11, 'quantity': True}],
])
def test_bad_quantities_are_refused(env, items):
    order(env)
    assert give_back(env, items=items).status_code == 400
    assert line(env)[0]['quantity'] == 5 and rows(env, 'SELECT id FROM meal_returns') == []


def test_paid_meal_records_a_refund_so_earnings_drop(env):
    order(env, status='completed', mode='upi')
    res = give_back(env, items=[{'menu_item_id': 11, 'quantity': 2}])
    assert res.status_code == 201
    assert (res.json['bill_reduced'], res.json['refunded'], res.json['refund_mode']) == (0, 80, 'upi')
    refund = rows(env, "SELECT * FROM transactions WHERE booking_type='meal_return'")[0]
    assert refund['amount'] == -80 and refund['meals_amount'] == -80 and refund['settlement_status'] == 'completed'
    assert refund['mode_of_payment'] == 'upi' and refund['booking_id'] == 100 and refund['initiated_by_staff_name'] == 'Asha'
    assert rows(env, 'SELECT SUM(amount) AS s FROM transactions')[0]['s'] == 120
    assert res.json['payment_status']['amount_due'] == 0
    assert rows(env, 'SELECT refund_transaction_id FROM meal_returns')[0]['refund_transaction_id'] == refund['id']


def test_partly_paid_reduces_what_is_pending_and_refunds_the_rest(env):
    order(env, qty=1, status='completed', mode='cash')
    order(env, qty=1)  # second Coke still on the bill
    res = give_back(env, items=[{'menu_item_id': 11, 'quantity': 2}], refund_mode='cash')
    assert (res.json['bill_reduced'], res.json['refunded']) == (40, 40)
    assert [r['quantity'] for r in line(env)] == [0, 0]


def test_refund_mode_can_be_chosen_and_must_be_a_desk_method(env):
    order(env, status='completed', mode='online')
    assert give_back(env, refund_mode='wallet').status_code == 400
    res = give_back(env, refund_mode='card')
    assert res.json['refund_mode'] == 'card'
    order(env, booking=101, status='completed', mode='online')
    assert give_back(env, booking=101).json['refund_mode'] == 'cash'  # gateway payment: cash at the desk


def test_cash_refund_needs_an_open_shift(env):
    run(env, 'CREATE TABLE cafe_staff_shifts(id serial primary key, vendor_id integer, opened_at timestamp, closed_at timestamp)')
    order(env, status='completed', mode='cash')
    res = give_back(env)
    assert res.status_code == 409 and res.json['code'] == 'shift_required'
    assert line(env)[0]['quantity'] == 5 and stock(env) == 10  # nothing changed
    run(env, 'INSERT INTO cafe_staff_shifts(vendor_id, opened_at) VALUES (1, now())')
    assert give_back(env).status_code == 201


def test_same_request_key_returns_once(env):
    order(env)
    first = give_back(env, idempotency_key='same-return-1')
    again = give_back(env, idempotency_key='same-return-1')
    assert first.status_code == 201 and again.status_code == 200 and again.json['replayed'] is True
    assert again.json['amount'] == 40
    assert line(env)[0]['quantity'] == 4 and stock(env) == 11


def test_menu_item_spreads_over_lines_newest_first(env):
    order(env, qty=2)
    order(env, qty=1)
    give_back(env, items=[{'menu_item_id': 11, 'quantity': 2}])
    assert [(r['quantity'], r['returned_quantity']) for r in line(env)] == [(1, 1), (0, 1)]


def test_return_by_line_id_and_whole_rupees(env):
    order(env, item=12, qty=3, price=89.5)
    [line_id] = [r['id'] for r in rows(env, 'SELECT id FROM booking_extra_services')]
    res = give_back(env, items=[{'booking_extra_service_id': line_id, 'quantity': 1}], restock=False)
    assert res.json['amount'] == 90  # 89.5 rounds half up, same as the desk bill
    assert line(env)[0]['total_price'] == 179
    assert stock(env, 12) is None


def test_restock_can_be_skipped(env):
    order(env)
    give_back(env, restock=False)
    assert stock(env) == 10
    assert rows(env, 'SELECT restocked FROM meal_returns')[0]['restocked'] is False


def test_gst_on_a_pending_charge_scales_down(env):
    tx = order(env, qty=5, rate=18)  # 200 + 36 tax
    give_back(env)
    [charge] = rows(env, 'SELECT amount, taxable_amount, cgst_amount, sgst_amount, total_with_tax FROM transactions WHERE id=:i', i=tx)
    assert charge == {'amount': 160, 'taxable_amount': 160, 'cgst_amount': 14.4, 'sgst_amount': 14.4, 'total_with_tax': 188.8}


def test_other_cafes_bookings_and_items_are_refused(env):
    order(env)
    assert give_back(env, booking=200).status_code == 403
    assert give_back(env, booking=999).status_code == 404
    assert give_back(env, items=[{'menu_item_id': 21, 'quantity': 1}]).status_code == 409
    assert give_back(env, vendor=2).status_code == 403


def test_list_returns_for_a_booking(env):
    order(env)
    give_back(env, reason='spilled')
    res = env.client.get('/api/vendor/1/bookings/100/meals/returns', headers={'X-Test-Vendor': '1'})
    assert res.status_code == 200 and res.json['returns'][0]['reason'] == 'spilled'


# ------------------------------------------------------------------ food & drinks only sales

def sell(env, **body):
    body.setdefault('items', [{'menu_item_id': 11, 'quantity': 3}])
    body.setdefault('mode_of_payment', 'upi')
    body['idempotency_key'] = uuid.uuid4().hex
    res = env.client.post('/api/vendor/1/meal-sales', json=body, headers={'X-Test-Vendor': '1'})
    assert res.status_code == 201, res.json
    return res.json['sale']


def return_sale(env, sale_id, vendor=1, **body):
    body.setdefault('items', [{'menu_item_id': 11, 'quantity': 1}])
    return env.client.post(f'/api/vendor/{vendor}/meal-sales/{sale_id}/return', json=body,
                           headers={'X-Test-Vendor': str(vendor)})


def test_food_only_sale_return_refunds_restocks_and_shows_in_the_list(env):
    sale = sell(env)
    assert stock(env) == 7
    res = return_sale(env, sale['id'])
    assert res.status_code == 201, res.json
    assert (res.json['refunded'], res.json['refund_mode'], res.json['sale_returned']) == (40, 'upi', {'11': 1})
    assert stock(env) == 8
    refund = rows(env, "SELECT amount, booking_id, booking_type, settlement_status, user_name FROM transactions WHERE amount < 0")[0]
    assert refund == {'amount': -40, 'booking_id': None, 'booking_type': 'meal_return', 'settlement_status': 'completed',
                      'user_name': 'Walk-in customer'}
    listed = env.client.get('/api/vendor/1/meal-sales', headers={'X-Test-Vendor': '1'}).json
    assert listed['sales'][0]['returned'] == {'11': 1} and listed['sales'][0]['refunded'] == 40
    assert listed['total'] == 80
    assert any(a[0] == 'desk_meal_sale' and a[1]['event'] == 'meal_sale_returned' for a, _ in env.emitted)


def test_food_only_sale_cannot_return_more_than_sold(env):
    sale = sell(env)
    assert return_sale(env, sale['id'], items=[{'menu_item_id': 11, 'quantity': 3}]).status_code == 201
    res = return_sale(env, sale['id'])
    assert res.status_code == 409 and 'Only 0' in res.json['error']
    assert return_sale(env, sale['id'], items=[{'menu_item_id': 12, 'quantity': 1}]).status_code == 409


def test_food_only_refund_never_exceeds_what_was_collected(env):
    sale = sell(env, discount=50)  # 120 - 50 = 70 collected
    res = return_sale(env, sale['id'], items=[{'menu_item_id': 11, 'quantity': 3}])
    assert res.json['amount'] == 120 and res.json['refunded'] == 70


def test_food_only_sale_of_another_cafe_is_not_found(env):
    sale = sell(env)
    assert return_sale(env, sale['id'], vendor=2).status_code == 404
