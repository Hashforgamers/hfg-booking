"""POST /api/vendor/<v>/bookings/<id>/move on a disposable PostgreSQL schema
(DESK_TEST_URI / FLEX_TEST_URI), with the real console-assignment guard."""
import importlib.util
import json
import os
import sys
import types
import uuid
from datetime import datetime, time, timedelta
from pathlib import Path

import pytest
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
D = datetime.now().date() + timedelta(days=2)   # a future day: the booking is "upcoming"

SCHEMA = """
CREATE TABLE vendors(id integer primary key);
CREATE TABLE consoles(id integer primary key, vendor_id integer, model_number text, console_number integer);
CREATE TABLE available_game_console(available_game_id integer, console_id integer);
CREATE TABLE maintenance_status(console_id integer, available_status text);
CREATE TABLE bookings(id serial primary key, user_id integer, game_id integer, slot_id integer, status text, squad_details json);
CREATE TABLE vendor_1_dashboard(book_id integer, user_id integer, game_id integer, console_id integer, book_status text,
  date date, start_time time, end_time time);
CREATE TABLE cafe_play_sessions(console_claim integer, started_at timestamp, created_at timestamp, ends_at timestamp,
  booking_end timestamp, deadline timestamp, minutes integer);
INSERT INTO vendors VALUES (1);
-- PS5 game 8: PS 01 (11), PS 02 (12), PS 03 (13, other variant). PC game 7: PC 01 (21). Another cafe: 31.
INSERT INTO consoles VALUES (11,1,'HASHPS501',1),(12,1,'HASHPS502',2),(13,1,'HASHPS4PRO',3),(21,1,'HASHPC01',1),(31,2,'Other',1);
INSERT INTO available_game_console VALUES (8,11),(8,12),(8,13),(7,21);
"""


def _module(name, **attrs):
    mod = types.ModuleType(name); mod.__dict__.update(attrs); return mod


@pytest.fixture
def env(monkeypatch):
    uri = os.getenv("DESK_TEST_URI") or os.getenv("FLEX_TEST_URI")
    if not uri:
        pytest.skip("DESK_TEST_URI is required for isolated PostgreSQL integration tests")
    schema = "move_test_" + uuid.uuid4().hex
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=uri, SQLALCHEMY_ENGINE_OPTIONS={"connect_args": {"options": f"-csearch_path={schema}"}})
    db = SQLAlchemy(app)
    perms, events = [], []
    for name in ("services", "controllers"):
        monkeypatch.setitem(sys.modules, name, _module(name, __path__=[str(ROOT / name)]))
    for name in ("services.flex_booking", "services.flex_timing", "services.slot_capacity"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, "db", _module("db", __path__=[]))
    monkeypatch.setitem(sys.modules, "db.extensions", _module("db.extensions", db=db))

    def permission(*p):
        perms.append(p)
        return lambda f: f
    monkeypatch.setitem(sys.modules, "services.vendor_access", _module("services.vendor_access", require_vendor_permission=permission))
    monkeypatch.setitem(sys.modules, "utils", _module("utils", __path__=[]))
    monkeypatch.setitem(sys.modules, "utils.realtime", _module("utils.realtime", emit_vendor_event=lambda s, e, d, v: events.append((e, d, v))))
    cards = {"ps5_hour": {"console_ids": [11, 12]}}
    monkeypatch.setitem(sys.modules, "controllers.desk_operations", _module(
        "controllers.desk_operations", get_desk_card=lambda v, g, p: {"definition": cards[p], "revision": 1}))
    spec = importlib.util.spec_from_file_location("tested_booking_move", ROOT / "controllers/booking_move_controller.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    app.register_blueprint(mod.booking_move_blueprint, url_prefix="/api")
    with app.app_context():
        db.session.execute(text(f"CREATE SCHEMA {schema}")); db.session.execute(text(SCHEMA)); db.session.commit()
        db.session.execute(text((ROOT / "sql/20261110_desk_console_assignment.sql").read_text())); db.session.commit()

        def booking(console, start, minutes=60, status="upcoming", details=None, user=5, game=8):
            end = (datetime.combine(D, start) + timedelta(minutes=minutes)).time()
            bid = db.session.execute(text("INSERT INTO bookings(user_id,game_id,slot_id,status,squad_details) VALUES(:u,:g,1,'confirmed',CAST(:d AS json)) RETURNING id"),
                                     {"u": user, "g": game, "d": json.dumps(details or {})}).scalar()
            db.session.execute(text("INSERT INTO vendor_1_dashboard VALUES(:b,:u,:g,:c,:s,:d,:st,:en)"),
                               {"b": bid, "u": user, "g": game, "c": console, "s": status, "d": D, "st": start, "en": end})
            db.session.commit()
            return bid
        yield types.SimpleNamespace(client=app.test_client(), db=db, booking=booking, perms=perms, events=events)
        db.session.rollback(); db.session.execute(text(f"DROP SCHEMA {schema} CASCADE")); db.session.commit()
        db.session.remove(); db.engine.dispose()


def move(env, bid, console):
    return env.client.post(f"/api/vendor/1/bookings/{bid}/move", json={"console_id": console})


def state(env, bid):
    row = env.db.session.execute(text("SELECT d.console_id, b.squad_details FROM vendor_1_dashboard d JOIN bookings b ON b.id=d.book_id WHERE d.book_id=:b"), {"b": bid}).one()
    env.db.session.rollback()
    return row.console_id, row.squad_details


RATE = {"desk_console_ids": [11], "assigned_console_ids": [11], "desk_pricing": {"profile": "ps5_hour", "rate_name": "PS5 Hourly"}}


def test_moves_rate_card_booking_to_a_free_station_of_its_card(env):
    bid = env.booking(11, time(13), details=RATE)
    res = move(env, bid, 12)
    assert res.status_code == 200, res.json
    assert res.json["from_console_id"] == 11 and res.json["console_id"] == 12 and res.json["price_change"] == 0
    console, details = state(env, bid)
    assert console == 12 and details["desk_console_ids"] == [12] and details["assigned_console_ids"] == [12]
    assert details["station_moves"][-1]["from"] == 11 and details["station_moves"][-1]["to"] == 12
    assert env.events and env.events[-1][0] == "booking_updated" and env.events[-1][1]["reason"] == "station_moved"
    assert ("booking.manage",) in env.perms


def test_free_check_excludes_the_booking_itself_but_not_others(env):
    bid = env.booking(11, time(13), details=RATE)
    # Its own window on PS 01 never blocks; a back-to-back booking on PS 02 does not overlap.
    env.booking(12, time(14), user=9)
    assert move(env, bid, 12).status_code == 200
    other = env.booking(11, time(15), details=dict(RATE), user=7)
    env.booking(12, time(15, 30), user=9)
    res = move(env, other, 12)
    assert res.status_code == 409 and res.json["code"] == "station_busy"
    assert "busy from" in res.json["message"]
    assert state(env, other)[0] == 11 and not [e for e in env.events if e[1]["booking_id"] == other]


def test_variant_and_type_rules(env):
    bid = env.booking(11, time(13), details=RATE)
    res = move(env, bid, 13)                        # PS4 Pro: not on the PS5 card -> price differs
    assert res.status_code == 409 and res.json["code"] == "variant_mismatch" and "price differs" in res.json["message"]
    res = move(env, bid, 21)                        # a PC
    assert res.status_code == 409 and res.json["code"] == "wrong_type"
    assert move(env, bid, 31).json["code"] == "not_found"   # another cafe's console
    plain = env.booking(11, time(18), details={})   # slot-priced booking: any same-type station
    assert move(env, plain, 13).status_code == 200


def test_only_upcoming_single_station_bookings(env):
    live = env.booking(11, time(13), status="current", details=RATE)
    assert move(env, live, 12).json["code"] == "not_movable"
    squad = env.booking(11, time(16), details={"enabled": True, "player_count": 2, "assigned_console_ids": [11, 12]})
    assert move(env, squad, 13).json["code"] == "squad"
    env.db.session.execute(text("INSERT INTO maintenance_status VALUES (12,'Under Maintenance')")); env.db.session.commit()
    bid = env.booking(11, time(20), details=RATE)
    assert move(env, bid, 12).json["code"] == "wrong_type"
    assert env.client.post(f"/api/vendor/1/bookings/{bid}/move", json={}).status_code == 400
