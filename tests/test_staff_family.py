"""Family of the owner or staff, billed to that employee.
Needs DESK_TEST_URI (a disposable PostgreSQL database)."""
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
MIGRATION = (ROOT / 'sql/20261224_staff_family.sql').read_text()
SCHEMA = '''
CREATE TABLE vendors(id integer primary key, owner_name text);
CREATE TABLE users(id serial primary key, name text);
CREATE TABLE contact_info(id serial primary key, phone text, email text, parent_id integer, parent_type text);
CREATE TABLE bookings(id integer primary key, user_id integer);
CREATE TABLE vendor_staff(id integer primary key, vendor_id integer, name text, phone text, email text, role text, is_active boolean DEFAULT true);
INSERT INTO vendors VALUES (1,'bharat '), (2,'Yashh Mehrotraa');
INSERT INTO vendor_staff VALUES (1,1,'Bharat','98765 43210',NULL,'owner',true), (2,1,'Asha',NULL,'asha@cafe.in','staff',true),
 (3,1,'Left',NULL,NULL,'staff',false), (4,2,'Other',NULL,NULL,'staff',true);
INSERT INTO users(id, name) VALUES (50,'Bharat K');
INSERT INTO contact_info(phone, parent_id, parent_type) VALUES ('+91 9876543210', 50, 'user');
'''


@pytest.fixture
def env(monkeypatch):
    uri = os.getenv('DESK_TEST_URI')
    if not uri:
        pytest.skip('DESK_TEST_URI required')
    schema = 'family_' + uuid.uuid4().hex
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
                if request.headers['X-Test-Vendor'] != str(kwargs['vendor_id']) or request.headers['X-Test-Perm'] not in allowed:
                    return jsonify(error='denied'), 403
                g.vendor_claims = {'staff': {'id': 2, 'name': 'Asha', 'role': 'staff'}}
                return fn(*args, **kwargs)
            return wrapped
        return decorate
    access = types.ModuleType('services.vendor_access'); access.require_vendor_permission = permission
    monkeypatch.setitem(sys.modules, 'services.vendor_access', access)
    for name in ('services.staff_family', 'controllers.staff_family'):
        monkeypatch.delitem(sys.modules, name, raising=False)
    controller = importlib.import_module('controllers.staff_family')
    service = sys.modules['services.staff_family']
    monkeypatch.setattr(service, '_new_user', lambda name, phone=None, email=None: db.session.execute(
        text('INSERT INTO users(name) VALUES (:n) RETURNING id'), {'n': name}).scalar())
    app.register_blueprint(controller.staff_family, url_prefix='/api')
    with app.app_context():
        db.session.execute(text(f'CREATE SCHEMA {schema}'))
        db.session.execute(text(SCHEMA)); db.session.commit()
    result = SimpleNamespace(app=app, db=db, service=service, client=app.test_client())
    yield result
    with app.app_context():
        db.session.remove(); db.session.execute(text(f'DROP SCHEMA {schema} CASCADE')); db.session.commit()


@pytest.fixture
def ready(env):
    with env.app.app_context():
        for _ in range(2):  # repeatable
            env.db.session.execute(text(MIGRATION))
        env.db.session.commit()
    return env


def call(env, method, path='/staff-family', vendor=1, perm='booking.manage', **body):
    return getattr(env.client, method)(f'/api/vendor/{vendor}{path}', json=body or None,
                                       headers={'X-Test-Vendor': str(vendor), 'X-Test-Perm': perm})


def add(env, staff_id=1, name='Ravi Kumar', relation='Son', **kwargs):
    return call(env, 'post', staff_id=staff_id, name=name, relation=relation, **kwargs)


def test_before_the_migration_the_option_is_hidden_and_bookings_still_work(env):
    assert call(env, 'get').json['available'] is False
    with env.app.app_context():
        assert env.service.for_booking(1, 5) is None
        with pytest.raises(env.service.StaffFamilyError) as error:
            env.service.for_member(1, 1)
        assert error.value.status == 503


def test_directory_lists_only_this_cafes_active_team_without_contacts(ready):
    listed = call(ready, 'get')
    assert [s['name'] for s in listed.json['staff']] == ['Bharat', 'Asha']  # owner first, the one who left is gone
    assert '43210' not in listed.text and 'asha@' not in listed.text
    assert [s['name'] for s in call(ready, 'get', vendor=2).json['staff']] == ['Yashh Mehrotraa', 'Other']
    assert call(ready, 'get', perm='dashboard.view').status_code == 403


def test_the_employee_pays_from_their_own_gamer_profile(ready):
    added = add(ready)
    assert added.status_code == 201
    [owner] = [s for s in added.json['staff'] if s['id'] == 1]
    assert owner['credit_user_id'] == 50  # matched by the owner's own phone, not a second profile
    [ravi] = owner['family']
    assert ravi['relation'] == 'Son' and ravi['user_id'] != 50
    second = add(ready, name='Meera', relation='Daughter').json['staff'][0]
    assert second['credit_user_id'] == 50 and len(second['family']) == 2


@pytest.mark.parametrize('body, status', [
    ({'name': '  '}, 400), ({'relation': 'Friend'}, 400), ({'staff_id': 'x'}, 400),
    ({'staff_id': 3}, 404), ({'staff_id': 4}, 404), ({'name': 'ravi kumar'}, 409)])
def test_refused_additions_save_nothing(ready, body, status):
    add(ready)
    assert add(ready, **body).status_code == status
    assert sum(len(s['family']) for s in call(ready, 'get').json['staff']) == 1


def test_booking_keeps_whose_family_it_was_after_they_are_removed(ready):
    member = add(ready).json['member_id']
    with ready.app.app_context():
        tag = ready.service.for_member(1, member)
        assert (tag['staff_name'], tag['member_name'], tag['credit_user_id']) == ('Bharat', 'Ravi Kumar', 50)
        assert ready.service.credit_note(tag) == ' · family: Ravi Kumar (Son)'
        with pytest.raises(ready.service.StaffFamilyError):
            ready.service.for_member(2, member)  # another cafe
        ready.db.session.execute(text('INSERT INTO bookings VALUES (5, :u), (6, 50)'), {'u': tag['user_id']})
        ready.service.tag_bookings(1, [5], tag); ready.db.session.commit()
    assert call(ready, 'delete', f'/staff-family/{member}').status_code == 403  # needs staff.manage
    assert call(ready, 'delete', f'/staff-family/{member}', vendor=2, perm='staff.manage').status_code == 404
    assert call(ready, 'delete', f'/staff-family/{member}', perm='staff.manage').status_code == 200
    kept = call(ready, 'get', '/bookings/5/staff-family').json['family']
    assert kept['staff_name'] == 'Bharat' and kept['relation'] == 'Son' and kept['credit_user_id'] == 50
    assert call(ready, 'get', '/bookings/6/staff-family').json['family'] is None
    assert call(ready, 'get', '/bookings/5/staff-family', vendor=2).json['family'] is None
    assert add(ready).status_code == 201  # the same name can be added again


def test_owner_login_without_an_employee_row_can_pay(ready):
    """The usual cafe: Team Access lists employees only, the owner is just the login."""
    owner = call(ready, 'get', vendor=2).json['staff'][0]
    assert (owner['id'], owner['role']) == (-1, 'owner')
    added = add(ready, staff_id=owner['id'], name='Meera', relation='Spouse', vendor=2)
    assert added.status_code == 201
    saved = added.json['staff'][0]
    assert saved['family'][0]['name'] == 'Meera' and saved['credit_user_id'] not in (None, saved['family'][0]['user_id'])
    with ready.app.app_context():
        tag = ready.service.for_member(2, added.json['member_id'])
        assert (tag['staff_id'], tag['staff_name'], tag['staff_role']) == (-1, 'Yashh Mehrotraa', 'owner')
        assert tag['credit_user_id'] == saved['credit_user_id']
    assert add(ready, staff_id=-1).status_code == 404  # cafe 1's owner is already in Team Access


@pytest.mark.parametrize('gamer, matched', [('Yashh M', True), ('Walk In', False)])
def test_owner_credit_uses_their_gamer_profile_only_when_the_name_fits(ready, gamer, matched):
    with ready.app.app_context():
        ready.db.session.execute(text("INSERT INTO users(id, name) VALUES (70, :n)"), {'n': gamer})
        ready.db.session.execute(text("""INSERT INTO contact_info(phone, parent_id, parent_type)
            VALUES ('9000000007', 70, 'user'), ('+91 90000 00007', 2, 'vendor')"""))
        ready.db.session.commit()
    saved = add(ready, staff_id=-1, vendor=2).json['staff'][0]
    assert (saved['credit_user_id'] == 70) is matched


@pytest.fixture
def running(ready):
    """Three sessions booked as normal gamers: 5 and 6 at cafe 1, 7 at cafe 2."""
    with ready.app.app_context():
        for sql in ("CREATE TABLE available_games(id integer primary key, vendor_id integer)",
                    "ALTER TABLE bookings ADD COLUMN game_id integer",
                    "CREATE TABLE transactions(id serial primary key, booking_id integer, payment_use_case text)",
                    "INSERT INTO available_games VALUES (11,1), (12,2)",
                    "INSERT INTO bookings(id, user_id, game_id) VALUES (5,50,11), (6,50,11), (7,50,12)"):
            ready.db.session.execute(text(sql))
        ready.db.session.commit()
    return ready


def choose(env, ids, member_id, **kwargs):
    return call(env, 'put', '/staff-family/bookings', booking_ids=ids, member_id=member_id, **kwargs)


def tag_of(env, booking_id):
    return call(env, 'get', f'/bookings/{booking_id}/staff-family').json['family']


def test_settlement_can_choose_change_and_clear_staff_family(running):
    ravi = add(running, staff_id=1).json['member_id']
    mina = add(running, staff_id=2, name='Mina', relation='Sister').json['member_id']
    assert choose(running, [5, 6], ravi).json['family']['staff_name'] == 'Bharat'
    assert [tag_of(running, b)['member_name'] for b in (5, 6)] == ['Ravi Kumar', 'Ravi Kumar']
    assert choose(running, [5, 6], ravi).status_code == 200  # a retried click
    assert choose(running, [5], mina).status_code == 200
    assert (tag_of(running, 5)['staff_name'], tag_of(running, 6)['staff_name']) == ('Asha', 'Bharat')
    assert choose(running, [5, 6], None).json['family'] is None
    assert tag_of(running, 5) is None and tag_of(running, 6) is None


def test_settlement_refuses_other_cafes_bad_input_and_no_permission(running):
    ravi = add(running).json['member_id']
    assert choose(running, [5, 7], ravi).status_code == 404 and tag_of(running, 5) is None  # all or nothing
    assert choose(running, [7], ravi, vendor=2).status_code == 404  # cafe 1's family
    assert choose(running, [], ravi).status_code == 400
    assert choose(running, ['x'], ravi).status_code == 400
    assert choose(running, [5], 999).status_code == 404
    assert call(running, 'put', '/staff-family/bookings', booking_ids=[5]).status_code == 400
    assert choose(running, [5], ravi, perm='dashboard.view').status_code == 403


def test_payer_is_fixed_once_part_of_the_session_is_on_credit(running):
    ravi = add(running, staff_id=1).json['member_id']
    meera = add(running, staff_id=1, name='Meera', relation='Daughter').json['member_id']
    mina = add(running, staff_id=2, name='Mina', relation='Sister').json['member_id']
    assert choose(running, [5], mina).status_code == 200
    with running.app.app_context():
        running.db.session.execute(text("INSERT INTO transactions(booking_id, payment_use_case) VALUES (5,'monthly_credit'), (6,'cash')"))
        running.db.session.commit()
    assert choose(running, [5], ravi).status_code == 409
    assert choose(running, [5], None).status_code == 409
    assert tag_of(running, 5)['staff_name'] == 'Asha'
    assert choose(running, [6], ravi).status_code == 200  # money taken at the desk doesn't fix the payer
    assert choose(running, [6], meera).status_code == 200
