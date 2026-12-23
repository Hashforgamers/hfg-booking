"""Gamers saved at the Front Desk without a booking, on the real app and a disposable PostgreSQL schema (DESK_TEST_URI)."""
import os
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest

from test_admin_bookings_db import _ours

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def env(monkeypatch, tmp_path):
    uri = os.getenv("DESK_TEST_URI")
    if not uri:
        pytest.skip("DESK_TEST_URI is required for isolated PostgreSQL integration tests")
    (tmp_path / "key").write_text("unused")
    schema = "cafe_gamers_" + uuid.uuid4().hex
    for name, value in {"DATABASE_URI": f"{uri}?options=-csearch_path%3D{schema}", "APP_ENV": "test",
                        "ENCRYPT_PRIVATE_KEY_PATH": str(tmp_path / "key"), "ENCRYPT_PUBLIC_KEY_PATH": str(tmp_path / "key")}.items():
        monkeypatch.setenv(name, value)
    saved = {n: sys.modules.pop(n) for n in _ours()}
    monkeypatch.syspath_prepend(str(ROOT))
    try:
        from app import app
        from db.extensions import db
        from sqlalchemy import text
        with app.app_context():
            run = lambda sql, **p: db.session.execute(text(sql), p)
            run(f"CREATE SCHEMA {schema}"); db.session.commit()
            db.create_all()
            run("INSERT INTO users(id,fid,name,game_username,parent_type,platform) VALUES (900,'f900','Asha Rao','asha','user','app')")
            run("INSERT INTO contact_info(phone,email,parent_id,parent_type) VALUES ('+919812345670','asha@example.com',900,'user')")
            db.session.commit()

            def migrate():
                # Only the table; the rest of the file needs the membership tables.
                sql = (ROOT / "sql/20261223_membership_customers.sql").read_text()
                start = sql.index("CREATE TABLE IF NOT EXISTS cafe_member_profiles")
                run(sql[start:sql.index("-- Members sold before today")].replace(" REFERENCES vendors(id)", ""))
                db.session.commit()

            def headers(vendor=1, permissions=("booking.manage",)):
                now = int(time.time())
                claims = {"vendor_id": vendor, "scope": "vendor_access", "jti": "s1", "iat": now, "exp": now + 600,
                          "staff": {"id": "7", "name": "Asha", "permissions": list(permissions)}}
                return {"Authorization": "Bearer " + jwt.encode(claims, app.config["JWT_SECRET_KEY"], algorithm="HS256")}

            run("CREATE TABLE IF NOT EXISTS cafe_staff_sessions(jti text, closed_at timestamp, expires_at timestamp)")
            run("INSERT INTO cafe_staff_sessions(jti,expires_at) VALUES ('s1', now() + interval '1 day')")
            db.session.commit()
            client = app.test_client()
            yield SimpleNamespace(run=run, db=db, migrate=migrate, headers=headers, client=client,
                                  add=lambda vendor=1, **body: client.post(f"/api/vendor/{vendor}/gamers", json=body, headers=headers(vendor)),
                                  search=lambda q, vendor=1, booked="true": [r["id"] for r in client.get(
                                      f"/api/vendor/{vendor}/users?q={q}&field=all&booked_only={booked}").json])
            db.session.remove(); run(f"DROP SCHEMA {schema} CASCADE"); db.session.commit()
    finally:
        for n in _ours():
            sys.modules.pop(n)
        sys.modules.update(saved)


def test_new_gamer_is_saved_with_no_booking_and_found_when_booking_later(env):
    env.migrate()
    res = env.add(name="  Rohan   Mehta ", phone="+91 98200 11223", email="Rohan@Example.com")
    assert res.status_code == 201, res.json
    gamer = res.json["gamer"]
    assert res.json["created"] and gamer["name"] == "Rohan Mehta" and gamer["phone"] == "9820011223"
    assert env.run("SELECT count(*) FROM transactions").scalar() == 0
    assert env.run("SELECT count(*) FROM bookings").scalar() == 0
    for booked in ("true", "false"):
        assert env.search("rohan", booked=booked) == [gamer["id"]]
        assert env.search("98200", booked=booked) == [gamer["id"]]
        assert env.search("rohan", vendor=2, booked=booked) == []  # another cafe never sees them
    assert [u["id"] for u in env.client.get("/api/vendor/1/users").json] == [gamer["id"]]


def test_same_number_twice_is_one_gamer(env):
    env.migrate()
    first = env.add(name="Rohan", phone="9820011223").json["gamer"]["id"]
    again = env.add(name="Rohan M", phone="09820011223")
    assert again.status_code == 200 and again.json["already_added"] and again.json["gamer"]["id"] == first
    assert again.json["gamer"]["name"] == "Rohan"
    assert env.run("SELECT count(*) FROM users").scalar() == 2


def test_existing_hash_account_is_linked_not_copied(env):
    env.migrate()
    res = env.add(name="Asha", phone="9812345670")
    assert res.status_code == 201 and not res.json["created"] and not res.json["already_added"]
    assert res.json["gamer"] == {"id": 900, "name": "Asha Rao", "phone": "9812345670", "email": None}  # account email isn't revealed
    assert env.search("asha") == [900]


@pytest.mark.parametrize("body", [{"phone": "9820011223"}, {"name": "R", "phone": "9820011223"}, {"name": "Rohan"},
                                  {"name": "Rohan", "phone": "12345"}, {"name": "Rohan", "phone": "9820011223", "email": "nope"}])
def test_bad_details_are_refused(env, body):
    env.migrate()
    res = env.add(**body)
    assert res.status_code == 400 and res.json["error"]
    assert env.run("SELECT count(*) FROM users").scalar() == 1


def test_needs_a_signed_in_staff_member_of_this_cafe(env):
    env.migrate()
    body = {"name": "Rohan", "phone": "9820011223"}
    assert env.client.post("/api/vendor/1/gamers", json=body).status_code == 401
    assert env.client.post("/api/vendor/1/gamers", json=body, headers=env.headers(2)).status_code == 403
    assert env.client.post("/api/vendor/1/gamers", json=body, headers=env.headers(1, ("gamers.view",))).status_code == 403


def test_before_the_sql_search_still_works_and_adding_says_what_to_run(env):
    assert env.search("asha") == []
    res = env.add(name="Rohan", phone="9820011223")
    assert res.status_code == 503 and "20261223_membership_customers.sql" in res.json["error"]
