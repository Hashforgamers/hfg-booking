"""Super admin > cafe > Bookings against the real app on a disposable PostgreSQL schema (DESK_TEST_URI)."""
import os
import sys
import uuid
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
KEY = "k" * 40
H = {"x-admin-key": KEY}
OURS = ("app", "controllers", "services", "models", "db", "utils", "events", "jobs")
URL = "/api/admin/cafes/1/bookings"


def _ours():
    return [n for n in sys.modules if n.split(".")[0] in OURS]


@pytest.fixture
def env(monkeypatch, tmp_path):
    uri = os.getenv("DESK_TEST_URI")
    if not uri:
        pytest.skip("DESK_TEST_URI is required for isolated PostgreSQL integration tests")
    (tmp_path / "key").write_text("unused")
    schema = "admin_bookings_" + uuid.uuid4().hex
    for name, value in {"DATABASE_URI": f"{uri}?options=-csearch_path%3D{schema}", "SUPER_ADMIN_API_KEY": KEY, "APP_ENV": "test",
                        "ENCRYPT_PRIVATE_KEY_PATH": str(tmp_path / "key"), "ENCRYPT_PUBLIC_KEY_PATH": str(tmp_path / "key")}.items():
        monkeypatch.setenv(name, value)
    saved = {n: sys.modules.pop(n) for n in _ours()}      # other tests leave stubs behind
    monkeypatch.syspath_prepend(str(ROOT))
    try:
        from app import app
        from db.extensions import db
        from sqlalchemy import text
        from utils import realtime
        from controllers import booking_controller
        events = []
        app.extensions["socketio"] = SimpleNamespace(emit=lambda event, data, **k: events.append((event, data, k)))
        monkeypatch.setattr(realtime, "emit_vendor_event", lambda s, e, d, v: events.append((e, d, {"vendor": v})))
        with app.app_context():
            run = lambda sql, **p: db.session.execute(text(sql), p)
            run(f"CREATE SCHEMA {schema}"); db.session.commit()
            db.create_all()
            run((ROOT / "sql/20261110_desk_console_assignment.sql").read_text()); db.session.commit()
            for v in (1, 2):
                run(f"CREATE TABLE vendor_{v}_slot(vendor_id int, slot_id int, date date, available_slot int, is_available boolean)")
                run(f"""CREATE TABLE vendor_{v}_dashboard(username text, user_id int, start_time time, end_time time, date date, book_id int,
                    game_id int, game_name text, console_id int, book_status text)""")
            run("CREATE TRIGGER g BEFORE INSERT OR UPDATE ON vendor_1_dashboard FOR EACH ROW EXECUTE FUNCTION desk_guard_assignment()")
            run("""CREATE TABLE cafe_activity_audit(id serial, vendor_id int, actor_id varchar(80), actor_name varchar(120), action varchar(64),
                details json, created_at timestamp)""")
            run("CREATE TABLE cafe_staff_shifts(id serial, vendor_id int, opened_at timestamp, closed_at timestamp)")
            run("CREATE TABLE IF NOT EXISTS maintenance_status(console_id int, available_status text)")
            run("CREATE TABLE IF NOT EXISTS vendor_day_slot_config(vendor_id int, day text, opening_time text, closing_time text, slot_duration int)")
            fill = _filler(db, text)
            for v in (1, 2):
                fill("vendors", id=v, cafe_name=f"Cafe {v}")
                fill("available_games", id=v * 10, vendor_id=v, game_name="PS5", total_slot=2, single_slot_price=100)
                for c in (1, 2):
                    fill("consoles", id=v * 10 + c, vendor_id=v, model_number=f"PS0{c}", console_number=c, console_type="ps5")
                    fill("available_game_console", available_game_id=v * 10, console_id=v * 10 + c)
                for h in range(24):
                    fill("slots", id=v * 100 + h, gaming_type_id=v * 10, start_time=time(h), end_time=time((h + 1) % 24), available_slot=2)
            fill("users", id=5, fid="f5", name="Asha Rao", game_username="asha", parent_type="user", platform="app")
            fill("contact_info", id=1, parent_id=5, parent_type="user", phone="9876543210", email="asha@example.test")
            now = datetime.now(booking_controller.IST).replace(tzinfo=None)
            tomorrow = now.date() + timedelta(days=1)
            for day in (now.date() - timedelta(days=1), tomorrow, tomorrow + timedelta(days=1)):
                for v in (1, 2):
                    run(f"INSERT INTO vendor_{v}_slot SELECT {v},id,:d,2,true FROM slots WHERE gaming_type_id={v * 10}", d=day)
            db.session.commit()

            def book(hour, vendor=1, day=tomorrow, status="confirmed", desk="upcoming", console=-1, paid=100, use="upi", settled="completed", code=None):
                slot = vendor * 100 + hour
                bid = run("""INSERT INTO bookings(user_id,game_id,slot_id,booking_mode,status,access_code_id,squad_details,created_at,updated_at)
                    VALUES(5,:g,:s,'regular',:st,:c,CAST(:d AS json),now(),now()) RETURNING id""", g=vendor * 10, s=slot, st=status, c=code,
                    d='{"slot_units": 1, "booked_date": "%s"}' % day).scalar()
                fill("transactions", booking_id=bid, vendor_id=vendor, user_id=5, booked_date=day, booking_date=day, booking_time=time(9),
                     user_name="Asha Rao", amount=paid, original_amount=paid, mode_of_payment=use, payment_use_case=use, booking_type="booking",
                     settlement_status=settled, source_channel="app")
                run(f"INSERT INTO vendor_{vendor}_dashboard VALUES('Asha',5,:a,:b,:d,:id,:g,'PS5',:c,:st)", a=time(hour), b=time((hour + 1) % 24),
                    d=day, id=bid, g=vendor * 10, c=console, st=desk)
                run(f"UPDATE vendor_{vendor}_slot SET available_slot=available_slot-1,is_available=available_slot>1 WHERE slot_id=:s AND date=:d", s=slot, d=day)
                db.session.commit()
                return bid

            def one(sql, **p):
                value = run(sql, **p).scalar(); db.session.rollback()
                return value
            free = lambda hour, day=tomorrow: one("SELECT available_slot FROM vendor_1_slot WHERE slot_id=:s AND date=:d", s=100 + hour, d=day)
            client = app.test_client()
            yield SimpleNamespace(client=client, book=book, one=one, run=run, db=db, free=free, events=events, fill=fill, tomorrow=tomorrow,
                                  get=lambda path="", **q: client.get(URL + path, query_string=q, headers=H),
                                  patch=lambda bid, **b: client.patch(f"{URL}/{bid}", json={"actor": "Bhanu", **b}, headers=H),
                                  discard=lambda ids, refund="none", reason="Test booking": client.post(
                                      URL + "/discard", json={"actor": "Bhanu", "booking_ids": ids, "refund": refund, "reason": reason}, headers=H))
            db.session.rollback(); run(f"DROP SCHEMA {schema} CASCADE"); db.session.commit()
            db.session.remove(); db.engine.dispose()
    finally:
        for name in _ours():
            sys.modules.pop(name)
        sys.modules.update(saved)


def _filler(db, text):
    """Insert a row, giving any other required column a neutral value."""
    from sqlalchemy import inspect
    neutral = {"INTEGER": 0, "DOUBLE PRECISION": 0, "NUMERIC": 0, "BOOLEAN": True, "DATE": datetime(2000, 1, 1).date(), "TIME": time(0), "TIMESTAMP": datetime(2000, 1, 1)}

    def fill(table, **values):
        for c in inspect(db.session.connection()).get_columns(table):
            if c["name"] not in values and not c["nullable"] and not c.get("default"):
                values[c["name"]] = neutral.get(str(c["type"]).split("(")[0], "x")
        db.session.execute(text(f"INSERT INTO {table}({','.join(values)}) VALUES({','.join(':' + k for k in values)})"), values)
    return fill


def test_needs_the_admin_key(env):
    bid = env.book(10)
    assert env.client.get(URL).status_code == 401
    assert env.client.patch(f"{URL}/{bid}", json={"slot_id": 111, "date": str(env.tomorrow)}).status_code == 401
    assert env.client.post(URL + "/discard", json={"booking_ids": [bid]}, headers={"x-admin-key": "nope"}).status_code == 401
    assert env.one("SELECT status FROM bookings WHERE id=:b", b=bid) == "confirmed"


def test_lists_by_state_and_searches_only_this_cafe(env):
    yesterday = env.tomorrow - timedelta(days=2)
    upcoming = env.book(10, console=11)
    live = env.book(9, day=yesterday, status="checked_in", desk="current", console=12)
    done = env.book(8, day=yesterday, status="completed", desk="completed")
    missed = env.book(7, day=yesterday)
    gone = env.book(12, status="cancelled", desk="cancelled")
    other = env.book(10, vendor=2)
    body = env.get().json
    assert body["counts"] == {"upcoming": 1, "live": 1, "past": 2, "discarded": 1}
    row = body["bookings"][0]
    assert (row["booking_id"], row["customer"]["name"], row["customer"]["phone"], row["stations"], row["start_time"]) == (upcoming, "Asha Rao", "9876543210", ["PS01"], "10:00")
    assert row["can_discard"] and row["can_change_time"] and row["can_change_station"] and row["refundable"] == 100
    ids = lambda **q: [b["booking_id"] for b in env.get(**q).json["bookings"]]
    assert ids(view="live") == [live] and ids(view="past") == [done, missed] and ids(view="discarded") == [gone]
    past = {b["booking_id"]: b for b in env.get(view="past").json["bookings"]}
    assert past[missed]["status_label"] == "Not checked in" and past[missed]["can_discard"] and not past[done]["can_discard"]
    assert ids(search="98765") == [upcoming] and ids(search="asha") == [upcoming] and ids(search=f"#{upcoming}") == [upcoming]
    assert ids(search="%") == [] and ids(date=str(env.tomorrow + timedelta(days=1))) == []
    assert env.get(view="nope").status_code == 400 and env.get(date="x").status_code == 400
    assert env.discard([other]).status_code == 404 and env.patch(other, slot_id=211, date=str(env.tomorrow)).status_code == 404
    assert env.get(f"/{other}/options").status_code == 404


def test_a_cafe_with_no_dashboard_table_lists_nothing(env):
    assert env.client.get("/api/admin/cafes/99/bookings", headers=H).json["total"] == 0


def test_change_time_moves_the_slot_and_tells_the_cafe(env):
    bid = env.book(10)
    full = env.book(14); env.book(14)
    slots = {s["start_time"]: s for s in env.get(f"/{bid}/options").json["slots"]}
    assert slots["10:00"]["current"] and not slots["10:00"]["available"]
    assert slots["11:00"]["available"] and not slots["14:00"]["available"]
    later = env.tomorrow + timedelta(days=1)
    r = env.patch(bid, slot_id=115, date=str(later))
    assert r.status_code == 200, r.json
    assert (r.json["booking"]["date"], r.json["booking"]["start_time"]) == (str(later), "15:00")
    assert env.free(10) == 2 and env.free(15, later) == 1
    assert env.one("SELECT start_time FROM vendor_1_dashboard WHERE book_id=:b", b=bid) == time(15)
    assert env.one("SELECT booked_date FROM transactions WHERE booking_id=:b", b=bid) == later
    assert env.one("SELECT actor_name||'|'||action FROM cafe_activity_audit") == "Hash support (Bhanu)|hash_admin.booking_time_changed"
    assert env.events[-1][0] == "booking_updated" and env.events[-1][2] == {"vendor": 1}
    refused = env.patch(bid, slot_id=114, date=str(env.tomorrow))
    assert refused.status_code == 409 and "no longer available" in refused.json["message"]
    assert env.free(15, later) == 1 and full


def test_change_station_and_busy_stations(env):
    a, b = env.book(10, console=11), env.book(10, console=12)
    stations = {s["console_id"]: s["free"] for s in env.get(f"/{a}/options").json["stations"]}
    assert stations == {11: True, 12: False}
    r = env.patch(a, console_id=12)
    assert r.status_code == 409 and r.json["code"] == "station_busy"
    c = env.book(11, console=11)
    r = env.patch(c, console_id=12)
    assert r.status_code == 200 and r.json["booking"]["stations"] == ["PS02"], r.json
    # A new time where its station is taken is refused by the database guard, and nothing moves.
    env.discard([b])
    d = env.book(13, console=11)
    r = env.patch(d, slot_id=110, date=str(env.tomorrow))
    assert r.status_code == 409 and r.json["code"] == "station_busy" and env.free(13) == 1 and env.free(10) == 1


def test_change_needs_exactly_one_valid_field(env):
    bid = env.book(10)
    for body in ({}, {"slot_id": 111, "console_id": 11}, {"slot_id": "111", "date": str(env.tomorrow)}, {"slot_id": 111, "date": "soon"}, {"console_id": True}):
        assert env.patch(bid, **body).status_code == 400, body


@pytest.mark.parametrize("refund,wallet,total", [("none", None, 0), ("credit", 100, 100), ("refund", None, 100)])
def test_discard_frees_the_slot_and_handles_the_payment(env, refund, wallet, total):
    bid = env.book(10)
    r = env.discard([bid], refund)
    assert r.status_code == 200 and r.json["discarded_ids"] == [bid] and r.json["refund_total"] == total, r.json
    assert env.one("SELECT status FROM bookings WHERE id=:b", b=bid) == "cancelled"
    assert env.one("SELECT book_status FROM vendor_1_dashboard WHERE book_id=:b", b=bid) == "cancelled" and env.free(10) == 2
    assert env.one("SELECT balance FROM hash_wallets WHERE user_id=5") == wallet
    label = env.get(view="discarded").json["bookings"][0]["payment"]["label"]
    assert label == {"none": "Paid", "credit": "₹100 to Hash wallet", "refund": "Refund of ₹100 pending"}[refund]
    staff = env.one("SELECT initiated_by_staff_name FROM transactions WHERE booking_id=:b AND amount<0", b=bid)
    assert staff == (None if refund == "none" else "Hash support (Bhanu)")
    assert env.one("SELECT details->>'reason' FROM cafe_activity_audit WHERE action='hash_admin.booking_discarded'") == "Test booking"
    assert [e[1]["event"] for e in env.events if e[0] == "booking_payment_update"] == ["booking_cancelled"]
    again = env.discard([bid], refund)
    assert again.status_code == 409 and "Already discarded" in again.json["message"] and env.free(10) == 2


def test_unpaid_booking_is_never_refunded(env):
    bid = env.book(10, use="pay_at_cafe", settled="pending")
    assert env.get().json["bookings"][0]["refundable"] == 0
    assert env.discard([bid], "credit").json["refund_total"] == 0
    assert env.one("SELECT count(*) FROM hash_wallets") == 0


def test_discard_is_all_or_nothing_and_skips_running_sessions(env):
    ok = env.book(10)
    live = env.book(11, desk="current", console=11)          # the desk says playing, the booking still says confirmed
    r = env.discard([ok, live])
    assert r.status_code == 409 and "end it first" in r.json["message"]
    assert env.one("SELECT status FROM bookings WHERE id=:b", b=ok) == "confirmed" and env.free(10) == 1
    assert env.one("SELECT count(*) FROM cafe_activity_audit") == 0


def test_cash_refund_without_a_shift_changes_nothing(env):
    bid = env.book(10, use="cash")
    r = env.discard([bid], "refund")
    assert r.status_code == 409 and r.json["code"] == "shift_required"
    assert env.one("SELECT status FROM bookings WHERE id=:b", b=bid) == "confirmed" and env.free(10) == 1
    assert env.one("SELECT count(*) FROM cafe_activity_audit") == 0
    assert env.discard([bid], "credit").status_code == 200


def test_slots_booked_together_are_offered_together(env):
    env.fill("access_booking_codes", id=1, access_code="AB12CD"); env.db.session.commit()
    ids = [env.book(h, code=1) for h in (10, 11, 12)]
    alone = env.book(15)
    rows = {b["booking_id"]: b["session_booking_ids"] for b in env.get().json["bookings"]}
    assert rows[ids[1]] == ids and rows[alone] == [alone]
    assert [b["booking_id"] for b in env.get(search="ab12cd").json["bookings"]] == ids
    assert env.discard(ids).json["discarded_ids"] == ids


def test_discard_input_is_checked(env):
    bid = env.book(10)
    assert env.discard([]).status_code == 400 and env.discard(["1"]).status_code == 400
    assert env.discard([bid], "cash").status_code == 400 and env.discard([bid], reason=" ").status_code == 400


def test_split_payment_shows_the_whole_amount_it_would_refund(env):
    bid = env.book(10, paid=60)
    main = env.one("SELECT id FROM transactions WHERE booking_id=:b", b=bid)
    env.fill("transactions", booking_id=bid, vendor_id=1, user_id=5, booked_date=env.tomorrow, booking_date=env.tomorrow, booking_time=time(9),
             user_name="Asha Rao", amount=40, original_amount=40, mode_of_payment="card", payment_use_case="card", booking_type="booking",
             settlement_status="completed", source_channel="app", reference_id=f"split:{main}")
    env.db.session.commit()
    assert env.get().json["bookings"][0]["refundable"] == 100
    assert env.discard([bid], "refund").json["refund_total"] == 100


def _all(env, path="bookings", **q):
    return env.client.get(f"/api/admin/{path}", query_string=q, headers=H)


def test_bookings_of_every_cafe(env):
    a, b = env.book(10), env.book(11, vendor=2)
    gone = env.book(12); env.discard([gone])
    day = str(env.tomorrow)
    r = _all(env, date=day).json
    assert [(x["booking_id"], x["vendor_id"], x["cafe_name"]) for x in r["bookings"]] == [(gone, 1, "Cafe 1"), (b, 2, "Cafe 2"), (a, 1, "Cafe 1")]
    assert r["total"] == 3 and r["bookings"][1]["can_discard"]
    assert [x["booking_id"] for x in _all(env, date=day, state="discarded").json["bookings"]] == [gone]
    assert [x["booking_id"] for x in _all(env, date=day, state="active").json["bookings"]] == [b, a]
    assert _all(env).json["total"] == 0                      # today
    for q in ("asha", "98765", "ASHA@example", ):
        assert _all(env, search=q).json["total"] == 3, q
    assert [x["booking_id"] for x in _all(env, search=f"#{a}").json["bookings"]][0] == a    # its phone may match others
    assert _all(env, search="100%").json["total"] == 0
    assert _all(env, date="soon").status_code == 400 and _all(env, state="x").status_code == 400
    assert env.client.get("/api/admin/bookings").status_code == 401


def test_refund_queue(env):
    online, desk = env.book(10, use="payment_gateway"), env.book(11, vendor=1, use="upi")
    env.run("UPDATE transactions SET reference_id='pay_abc' WHERE booking_id=:b", b=online); env.db.session.commit()
    wallet = env.book(12); env.discard([wallet], "credit")
    assert env.discard([online, desk], "refund").json["refund_total"] == 200
    r = _all(env, "booking-refunds").json
    assert r["counts"] == {"hash": {"count": 1, "amount": 100.0}, "cafe": {"count": 1, "amount": 100.0}}
    assert [(x["booking_id"], x["amount"], x["payment_id"], x["customer"]["phone"]) for x in r["refunds"]] == [(online, 100.0, "pay_abc", "9876543210")]
    assert [x["booking_id"] for x in _all(env, "booking-refunds", holder="cafe").json["refunds"]] == [desk]
    rid = r["refunds"][0]["id"]

    def act(path, **body):
        return env.client.post(f"/api/admin/booking-refunds/{rid}/{path}", json={"actor": "Bhanu", **body}, headers=H)
    assert act("reopen", reason="Not sent yet").status_code == 409
    assert act("sent", reference="x").status_code == 400
    assert act("sent", reference="rfnd_1").status_code == 200 and act("sent", reference="rfnd_1").status_code == 200
    assert act("sent", reference="rfnd_2").status_code == 409
    sent = _all(env, "booking-refunds", status="sent").json["refunds"]
    assert [(x["id"], x["reference"]) for x in sent] == [(rid, "rfnd_1")]
    assert _all(env, "booking-refunds").json["counts"]["hash"]["count"] == 0
    labels = {x["booking_id"]: x["payment"]["label"] for x in env.get(view="discarded").json["bookings"]}
    assert labels[online] == "Refunded ₹100" and labels[desk] == "Refund of ₹100 pending"
    assert env.one("SELECT count(*) FROM cafe_activity_audit WHERE action='hash_admin.refund_sent'") == 1
    assert act("reopen", reason="Bank returned it").status_code == 200
    assert _all(env, "booking-refunds").json["counts"]["hash"]["count"] == 1
    paid = env.one("SELECT id FROM transactions WHERE booking_id=:b AND amount>0", b=online)
    assert env.client.post(f"/api/admin/booking-refunds/{paid}/sent", json={"reference": "rfnd_1"}, headers=H).status_code == 404
