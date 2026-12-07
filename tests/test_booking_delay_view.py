"""Exact window + staff delay fields on the compact /users/bookings payload.

Pure merge rules always run. The database part needs FLEX_TEST_URI (or
DESK_TEST_URI) pointing at a throwaway PostgreSQL database.
"""
import importlib.util
import os
import sys
import types
import uuid
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
IST = ZoneInfo("Asia/Kolkata")


def _module(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


def _load(monkeypatch, db):
    for name in ("services",):
        pkg = types.ModuleType(name)
        pkg.__path__ = [str(ROOT / name)]
        monkeypatch.setitem(sys.modules, name, pkg)
    for name in ("services.booking_delay_view", "services.flex_booking", "services.flex_timing"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, "db", _module("db", __path__=[]))
    monkeypatch.setitem(sys.modules, "db.extensions", _module("db.extensions", db=db))
    spec = importlib.util.spec_from_file_location("services.booking_delay_view", ROOT / "services/booking_delay_view.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def view(monkeypatch):
    return _load(monkeypatch, object())


def utc(y, mo, d, h, mi):
    """Naive UTC, as cafe_delay_strikes stores it."""
    return datetime(y, mo, d, h, mi)


def test_plain_slot_booking_has_every_key_and_no_delay(view):
    out = view.merge(None, None, time(15), time(16))
    assert out == {"start_at": None, "end_at": None, "timing_mode": "slot", "duration_minutes": 60,
                   "delayed": False, "delay_minutes": 0, "original_start_at": None, "original_end_at": None}


def test_flex_booking_without_delay(view):
    w = {"start_at": datetime(2026, 12, 7, 15, 7, tzinfo=IST), "end_at": datetime(2026, 12, 7, 16, 7, tzinfo=IST),
         "duration_minutes": 60, "timing_mode": "flex"}
    out = view.merge(w, [], time(15), time(16))
    assert out["start_at"] == "2026-12-07T15:07:00+05:30"
    assert out["end_at"] == "2026-12-07T16:07:00+05:30"
    assert out["timing_mode"] == "flex" and out["delayed"] is False and out["original_start_at"] is None


def test_delayed_booking_uses_moved_window_and_first_original(view):
    # 3:00 PM IST = 09:30 UTC; pushed +10 then +5.
    w = {"start_at": datetime(2026, 12, 7, 15, 15, tzinfo=IST), "end_at": datetime(2026, 12, 7, 16, 15, tzinfo=IST),
         "duration_minutes": 60, "timing_mode": "flex"}
    strikes = [{"minutes": 10, "old_start_at": utc(2026, 12, 7, 9, 30), "new_start_at": utc(2026, 12, 7, 9, 40)},
               {"minutes": 5, "old_start_at": utc(2026, 12, 7, 9, 40), "new_start_at": utc(2026, 12, 7, 9, 45)}]
    out = view.merge(w, strikes, time(15), time(16))
    assert out["delayed"] is True and out["delay_minutes"] == 15
    assert out["start_at"] == "2026-12-07T15:15:00+05:30" and out["end_at"] == "2026-12-07T16:15:00+05:30"
    assert out["original_start_at"] == "2026-12-07T15:00:00+05:30"
    assert out["original_end_at"] == "2026-12-07T16:00:00+05:30"
    assert out["duration_minutes"] == 60


def test_delay_without_flex_columns_falls_back_to_the_strike(view):
    strikes = [{"minutes": 10, "old_start_at": utc(2026, 12, 7, 9, 30), "new_start_at": utc(2026, 12, 7, 9, 40)}]
    out = view.merge(None, strikes, time(15), time(16))
    assert out["start_at"] == "2026-12-07T15:10:00+05:30" and out["end_at"] == "2026-12-07T16:10:00+05:30"
    assert out["original_start_at"] == "2026-12-07T15:00:00+05:30" and out["timing_mode"] == "slot"


def test_missing_old_start_is_derived_from_minutes(view):
    strikes = [{"minutes": 10, "old_start_at": None, "new_start_at": utc(2026, 12, 7, 9, 40)}]
    out = view.merge(None, strikes, time(15), time(16))
    assert out["original_start_at"] == "2026-12-07T15:00:00+05:30"


def test_delay_across_midnight_moves_the_date(view):
    # 11:55 PM IST on the 7th = 18:25 UTC; +10 -> 12:05 AM on the 8th.
    strikes = [{"minutes": 10, "old_start_at": utc(2026, 12, 7, 18, 25), "new_start_at": utc(2026, 12, 7, 18, 35)}]
    out = view.merge(None, strikes, time(23, 55), time(0, 55))
    assert out["start_at"] == "2026-12-08T00:05:00+05:30" and out["end_at"] == "2026-12-08T01:05:00+05:30"
    assert out["duration_minutes"] == 60


# ---------------------------------------------------------------- PostgreSQL

SCHEMA = """
CREATE TABLE bookings(id serial primary key, user_id integer, status text);
"""
STRIKES = """
CREATE TABLE cafe_delay_strikes (
  id varchar(36) PRIMARY KEY, vendor_id integer NOT NULL, runtime_id varchar(36), delayed_booking_id integer NOT NULL,
  console_id integer, minutes integer NOT NULL, old_start_at timestamp, new_start_at timestamp,
  actor varchar(160) NOT NULL, reason varchar(500),
  created_at timestamp NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
  forgiven_at timestamp, forgiven_by varchar(160), forgive_reason varchar(500));
CREATE TABLE vendor_flex_booking_settings(vendor_id integer primary key);
CREATE TABLE cafe_slot_reservations(session_id text);
"""


@pytest.fixture
def pg(monkeypatch):
    uri = os.getenv("FLEX_TEST_URI") or os.getenv("DESK_TEST_URI")
    if not uri:
        pytest.skip("FLEX_TEST_URI is required for isolated PostgreSQL integration tests")
    from flask import Flask
    from flask_sqlalchemy import SQLAlchemy
    from sqlalchemy import text
    schema = "delay_view_" + uuid.uuid4().hex
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=uri,
                      SQLALCHEMY_ENGINE_OPTIONS={"connect_args": {"options": f"-csearch_path={schema}"}})
    db = SQLAlchemy(app)
    mod = _load(monkeypatch, db)
    with app.app_context():
        db.session.execute(text(f"CREATE SCHEMA {schema}"))
        db.session.execute(text(SCHEMA))
        db.session.commit()
        yield types.SimpleNamespace(db=db, view=mod, text=text)
        db.session.rollback()
        db.session.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        db.session.commit()
        db.session.remove()
        db.engine.dispose()


def test_load_before_any_migration_is_plain(pg):
    pg.db.session.execute(pg.text("INSERT INTO bookings(id,user_id,status) VALUES (1,7,'confirmed')"))
    out = pg.view.load([{"booking_id": 1, "start_time": time(15), "end_time": time(16)}])
    assert out[1]["delayed"] is False and out[1]["start_at"] is None and out[1]["duration_minutes"] == 60


def test_load_reads_flex_window_and_strikes(pg):
    t = pg.text
    pg.db.session.execute(t(STRIKES))
    pg.db.session.execute(t((ROOT / "sql/20261126_flex_start_bookings.sql").read_text()
                            .split("CREATE TABLE IF NOT EXISTS vendor_flex_booking_settings")[0]
                            .replace("BEGIN;", "")))
    pg.db.session.execute(t("""INSERT INTO bookings(id,user_id,status,start_at,end_at,duration_minutes,timing_mode) VALUES
        (1,7,'confirmed','2026-12-07 15:10+05:30','2026-12-07 16:10+05:30',60,'flex'),
        (2,7,'confirmed',NULL,NULL,NULL,NULL)"""))
    pg.db.session.execute(t("""INSERT INTO cafe_delay_strikes(id,vendor_id,delayed_booking_id,minutes,old_start_at,new_start_at,actor)
        VALUES (:id,1,1,10,'2026-12-07 09:30','2026-12-07 09:40','Asha (s1)')"""), {"id": str(uuid.uuid4())})
    out = pg.view.load([{"booking_id": 1, "start_time": time(15), "end_time": time(16)},
                        {"booking_id": 2, "start_time": time(18), "end_time": time(19)}])
    assert out[1] == {"start_at": "2026-12-07T15:10:00+05:30", "end_at": "2026-12-07T16:10:00+05:30",
                      "timing_mode": "flex", "duration_minutes": 60, "delayed": True, "delay_minutes": 10,
                      "original_start_at": "2026-12-07T15:00:00+05:30",
                      "original_end_at": "2026-12-07T16:00:00+05:30"}
    assert out[2]["delayed"] is False and out[2]["start_at"] is None and out[2]["timing_mode"] == "slot"
