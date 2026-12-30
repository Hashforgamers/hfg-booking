"""Dashboard changes are recorded once, with the person who made them."""
import importlib.util
import json
from datetime import datetime, timedelta
from pathlib import Path

import jwt
import pytest
from flask import Flask, jsonify
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text

SECRET = 'test-secret-' * 5


@pytest.fixture
def cafe():
    path = Path(__file__).parents[1] / 'services/staff_activity.py'
    spec = importlib.util.spec_from_file_location('staff_activity_under_test', path)
    activity = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(activity)
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', JWT_SECRET_KEY=SECRET)
    db = SQLAlchemy(app)
    insert = text("INSERT INTO cafe_activity_audit(vendor_id,actor_id,actor_name,action,details,created_at) VALUES (7,'1','Arun','own.row','{}','now')")

    @app.route('/api/vendor/<int:vendor_id>/menu/<int:menu_id>', methods=['GET', 'DELETE'])
    def remove_item(vendor_id, menu_id):
        activity.describe('menu.deleted', item='Nimbus')
        return jsonify(success=True)

    @app.post('/api/newBooking/vendor/<int:vendor_id>')
    def new_booking(vendor_id):
        db.session.execute(text("INSERT INTO notes VALUES ('never committed')"))
        return jsonify(success=True, booking_id=55)

    @app.post('/api/fails/<int:vendor_id>')
    def fails(vendor_id):
        return jsonify(success=False)

    @app.post('/api/audited/<int:vendor_id>')
    def audited(vendor_id):
        db.session.execute(insert)
        db.session.commit()
        return jsonify(ok=True)

    @app.post('/api/cafe/<int:vendor_id>/pc-commands')
    def pc_commands(vendor_id):
        return jsonify(ok=True), 201

    @app.post('/api/vendor/<int:vendor_id>/some-new-thing')
    def save_new_thing(vendor_id):
        return jsonify(ok=True)

    activity.install_staff_activity(app)
    with app.app_context():
        db.session.execute(text('CREATE TABLE cafe_activity_audit(id integer primary key, vendor_id int, actor_id text, actor_name text, action text, details json, created_at text)'))
        db.session.execute(text('CREATE TABLE notes(body text)'))
        db.session.commit()

    class Cafe:
        client = app.test_client()

        @staticmethod
        def rows():
            with app.app_context():
                return [(r.actor_name, r.action, json.loads(r.details)) for r in
                        db.session.execute(text('SELECT * FROM cafe_activity_audit ORDER BY id'))]

        @staticmethod
        def count(table):
            with app.app_context():
                return db.session.execute(text(f'SELECT count(*) FROM {table}')).scalar()

        @staticmethod
        def drop():
            with app.app_context():
                db.session.execute(text('DROP TABLE cafe_activity_audit'))
                db.session.commit()
    return Cafe


def token(secret=SECRET, **claims):
    return jwt.encode({'exp': datetime.utcnow() + timedelta(hours=1), **claims}, secret, algorithm='HS256')


def staff(vendor_id=7, name='Arun', secret=SECRET):
    return token(secret, sub='1', scope='vendor_access', vendor_id=vendor_id, staff={'id': '1', 'name': name})


def login(vendor_id=7):
    return token(sub={'id': vendor_id, 'type': 'vendor'})


def bearer(value, **more):
    return {'Authorization': f'Bearer {value}', **more}


def test_a_change_names_the_person_and_the_item(cafe):
    cafe.client.delete('/api/vendor/7/menu/3', headers=bearer(staff()))
    cafe.client.get('/api/vendor/7/menu/3', headers=bearer(staff()))
    assert cafe.rows() == [('Arun', 'menu.deleted', {'item': 'Nimbus'})]


def test_shared_login_is_named_by_the_staff_token(cafe):
    url = '/api/vendor/7/menu/3'
    cafe.client.delete(url, headers=bearer(login(), **{'X-Staff-Token': staff()}))
    # Another cafe's or a forged name is not believed.
    dashboard = {'X-Client-Source': 'dashboard'}
    cafe.client.delete(url, headers=bearer(login(), **{'X-Staff-Token': staff(8)}, **dashboard))
    cafe.client.delete(url, headers=bearer(login(), **{'X-Staff-Token': staff(secret='wrong' * 10)}, **dashboard))
    assert [r[0] for r in cafe.rows()] == ['Arun', 'Cafe login (no staff name)', 'Cafe login (no staff name)']


def test_gamers_kiosks_and_other_cafes_are_not_staff_activity(cafe):
    url = '/api/vendor/7/menu/3'
    cafe.client.delete(url)
    cafe.client.delete(url, headers=bearer(token(sub={'id': 7, 'type': 'user'})))
    cafe.client.delete(url, headers=bearer(login(), **{'X-Client-Source': 'kiosk'}))
    cafe.client.delete(url, headers=bearer(staff(8)))
    assert cafe.rows() == []


def test_booking_keeps_useful_fields_only_and_never_commits_for_the_view(cafe):
    cafe.client.post('/api/newBooking/vendor/7', headers=bearer(staff()),
                     json={'name': 'Rahul', 'phone': '9999999999', 'pin': '1234', 'paymentMode': 'cash'})
    assert cafe.rows() == [('Arun', 'booking.created', {'booking_id': 55, 'name': 'Rahul', 'method': 'cash'})]
    assert cafe.count('notes') == 0


def test_failures_background_calls_and_already_audited_requests_add_nothing(cafe):
    cafe.client.post('/api/fails/7', headers=bearer(staff()))
    cafe.client.post('/api/cafe/7/pc-commands', headers=bearer(staff()), json={'action': 'screenshot'})
    cafe.client.post('/api/audited/7', headers=bearer(staff()))
    assert [r[1] for r in cafe.rows()] == ['own.row']


def test_an_unlisted_change_is_still_recorded(cafe):
    cafe.client.post('/api/vendor/7/some-new-thing', headers=bearer(staff()), json={'reason': 'test'})
    assert cafe.rows() == [('Arun', 'save_new_thing', {'reason': 'test'})]


def test_a_logging_problem_never_breaks_the_request(cafe):
    cafe.drop()
    assert cafe.client.delete('/api/vendor/7/menu/3', headers=bearer(staff())).status_code == 200
