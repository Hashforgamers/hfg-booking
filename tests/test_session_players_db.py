"""Friends joining a running session, on the real app and a disposable PostgreSQL schema (DESK_TEST_URI).

EPlayy "Level 3": Rs 140 per player per hour, two players booked for an hour, one of them never named.
"""
import json
import os
import sys
import time as clock
import uuid
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest

from test_admin_bookings_db import _filler, _ours

ROOT = Path(__file__).resolve().parents[1]
V, GAME, STATION = 1, 10, 11
CARD = {"name": "Level 3", "model_name": "PS5", "game_variant": "", "screen_size_inches": None, "controllers_included": True,
        "console_ids": [11], "rules": [
            {"min_minutes": 1, "max_minutes": 720, "min_players": 1, "max_players": 4, "unit_minutes": 60, "amount": "140.00", "per_player": True}]}


@pytest.fixture
def env(monkeypatch, tmp_path):
    uri = os.getenv("DESK_TEST_URI")
    if not uri:
        pytest.skip("DESK_TEST_URI is required for isolated PostgreSQL integration tests")
    (tmp_path / "key").write_text("unused")
    schema = "session_players_" + uuid.uuid4().hex
    for name, value in {"DATABASE_URI": f"{uri}?options=-csearch_path%3D{schema}", "APP_ENV": "test",
                        "ENCRYPT_PRIVATE_KEY_PATH": str(tmp_path / "key"), "ENCRYPT_PUBLIC_KEY_PATH": str(tmp_path / "key")}.items():
        monkeypatch.setenv(name, value)
    saved = {n: sys.modules.pop(n) for n in _ours()}
    monkeypatch.syspath_prepend(str(ROOT))
    try:
        from app import app
        from db.extensions import db
        from sqlalchemy import text
        from utils import realtime
        from controllers import booking_controller as bc
        events = []
        app.extensions["socketio"] = SimpleNamespace(emit=lambda event, data, **k: events.append((event, data)))
        monkeypatch.setattr(realtime, "emit_vendor_event", lambda s, e, d, v: events.append((e, d)))
        with app.app_context():
            run = lambda sql, **p: db.session.execute(text(sql), p)
            run(f"CREATE SCHEMA {schema}"); db.session.commit()
            db.create_all()
            run("CREATE TABLE vendor_1_slot(vendor_id int, slot_id int, date date, available_slot int, is_available boolean, PRIMARY KEY(vendor_id,date,slot_id))")
            run("""CREATE TABLE vendor_1_dashboard(username text, user_id int, start_time time, end_time time, date date, book_id int,
                game_id int, game_name text, console_id int, book_status text)""")
            run("CREATE TABLE vendor_1_promo_detail(booking_id int, transaction_id int, promo_code text, discount_applied text, actual_price numeric)")
            run("CREATE TABLE vendor_1_console_availability(vendor_id int, console_id int, game_id int, is_available boolean)")
            run("CREATE TABLE cafe_staff_shifts(id serial, vendor_id int, opened_at timestamp, closed_at timestamp)")
            run("CREATE TABLE IF NOT EXISTS maintenance_status(console_id int, available_status text)")
            run("CREATE TABLE IF NOT EXISTS hardware_specifications(console_id int, screen_size_inches int)")
            run("""CREATE TABLE cafe_play_sessions(console_claim integer, started_at timestamp, created_at timestamp, ends_at timestamp,
                booking_end timestamp, deadline timestamp, minutes integer)""")
            run("""CREATE TABLE IF NOT EXISTS cafe_slot_reservations(session_id varchar(36) NOT NULL, vendor_id integer NOT NULL, date date NOT NULL,
                slot_id integer NOT NULL, units integer NOT NULL, released_at timestamp, PRIMARY KEY(session_id, vendor_id, date, slot_id))""")
            run("CREATE TABLE IF NOT EXISTS payment_method(pay_method_id int, method_name text)")
            run("CREATE TABLE IF NOT EXISTS payment_vendor_map(vendor_id int, pay_method_id int)")
            run("INSERT INTO payment_method VALUES (1,'pay_at_cafe')"); run("INSERT INTO payment_vendor_map VALUES (1,1)")
            run("CREATE TABLE IF NOT EXISTS vendor_day_slot_config(vendor_id int, day text, opening_time text, closing_time text, slot_duration int)")
            run("CREATE TABLE IF NOT EXISTS cafe_payment_policies(vendor_id int, settings json)")
            for name in ("20261103_desk_rates_and_history", "20261108_unified_pricing", "20261109_custom_desk_pricing", "20261110_desk_console_assignment",
                         "20261126_flex_start_bookings", "20261127_unused_time_policy"):
                run((ROOT / f"sql/{name}.sql").read_text()); db.session.commit()
            fill = _filler(db, text)
            fill("vendors", id=V, cafe_name="EPlayy")
            fill("available_games", id=GAME, vendor_id=V, game_name="PS5", total_slot=2, single_slot_price=100)
            fill("available_games", id=20, vendor_id=V, game_name="PC", total_slot=2, single_slot_price=60)
            for c, game in ((11, GAME), (12, GAME), (21, 20)):
                fill("consoles", id=c, vendor_id=V, model_number={11: "Level 3", 12: "Level 1", 21: "PC 01"}[c], console_number=c, console_type="ps5" if game == GAME else "pc")
                fill("available_game_console", available_game_id=game, console_id=c)
                run("INSERT INTO vendor_1_console_availability VALUES(1,:c,:g,true)", c=c, g=game)
            now = datetime.now(bc.IST).replace(tzinfo=None)
            for game in (GAME, 20):
                for h in range(24):
                    fill("slots", id=game * 100 + h, gaming_type_id=game, start_time=time(h), end_time=time((h + 1) % 24), available_slot=2, is_available=True)
            for offset in range(-2, 3):
                run("INSERT INTO vendor_1_slot SELECT 1,id,:d,2,true FROM slots", d=now.date() + timedelta(days=offset))
            fill("users", id=5, fid="f5", name="aakash sasanwar", game_username="aakash", parent_type="user", platform="app")
            fill("contact_info", id=1, parent_id=5, parent_type="user", phone="9000009162", email="a@example.test")
            run("SELECT setval(pg_get_serial_sequence('users','id'), 50), setval(pg_get_serial_sequence('contact_info','id'), 50)")
            run("INSERT INTO desk_rate_cards(vendor_id,game_id,profile,rates,is_active,archived,revision,definition) VALUES(1,10,'level3','[]',true,false,1,CAST(:d AS jsonb))",
                d=json.dumps(CARD))
            run("INSERT INTO desk_pricing_settings VALUES(1,10,'variants') ON CONFLICT(vendor_id,game_id) DO UPDATE SET mode='variants'")
            run("INSERT INTO vendor_flex_booking_settings(vendor_id,flex_enabled) VALUES(1,true)")
            run("INSERT INTO cafe_staff_shifts(vendor_id,opened_at) VALUES(1,now())")
            db.session.commit()
            token = jwt.encode({"iat": int(clock.time()) - 5, "exp": int(clock.time()) + 3600, "vendor_id": V,
                                "sub": {"id": V, "type": "vendor"}}, app.config["JWT_SECRET_KEY"], algorithm="HS256")
            client = app.test_client()

            def call(method, path, body=None, headers=None, **query):
                return client.open("/api" + path, method=method, json=body, query_string=query,
                                   headers={"Authorization": f"Bearer {token}"} if headers is None else headers)

            def one(sql, **p):
                value = run(sql, **p).scalar(); db.session.rollback()
                return value

            def rows(sql, **p):
                value = [dict(r) for r in run(sql, **p).mappings()]; db.session.rollback()
                return value

            def start(players=2, minutes=60, elapsed=0, payment="pay_at_cafe", members=(), desk=True, console=STATION, game=GAME, **extra):
                """A desk walk-in through newBooking, then moved back so `elapsed` minutes have been played."""
                subtotal = 140 * players * minutes / 60
                body = {"consoleType": "PS5" if game == GAME else "PC", "name": "aakash sasanwar", "phone": "9000009162", "userId": 5, "bookingType": "direct",
                        "bookingMode": "regular", "paymentType": payment, "timingMode": "flex", "gameId": game, "startNow": True,
                        "durationMinutes": minutes, "flexConsoleIds": [console], "requireFullRange": True, "deskPricingMode": "variants" if desk else "slot",
                        "squadDetails": {"enabled": players > 1, "playerCount": players, "members": list(members)}}
                if desk:
                    body.update(deskProfile="level3", deskRevision=1, deskConsoleIds=[console], deskSubtotal=subtotal)
                body.update(extra)
                made = call("POST", "/newBooking/vendor/1", body)
                assert made.status_code == 200, made.json
                [bid] = made.json["booking_ids"]
                if elapsed:
                    row = rows("SELECT date,start_time FROM vendor_1_dashboard WHERE book_id=:b", b=bid)[0]
                    left = datetime.now(bc.IST).replace(tzinfo=None, second=0, microsecond=0) - timedelta(minutes=elapsed)
                    right = left + timedelta(minutes=minutes)
                    run("UPDATE vendor_1_dashboard SET date=:d,start_time=:s,end_time=:e WHERE book_id=:b", d=left.date(), s=left.time(), e=right.time(), b=bid)
                    db.session.commit()
                return bid

            def add(bid, names=("Rahul", "Sameer"), mode="whole", payment="pay_at_cafe", expected=None, request_id=None, **extra):
                body = {"players": [{"name": n} for n in names], "charge_mode": mode, "payment": payment,
                        "request_id": request_id or uuid.uuid4().hex, **extra}
                if expected is not None:
                    body["expected_amount"] = expected
                return call("POST", f"/vendor/1/bookings/{bid}/players", body)

            yield SimpleNamespace(app=app, db=db, run=run, one=one, rows=rows, call=call, start=start, add=add, events=events, fill=fill, bc=bc,
                                  players=lambda bid, **q: call("GET", f"/vendor/1/bookings/{bid}/players", **q),
                                  details=lambda bid: rows("SELECT squad_details d FROM bookings WHERE id=:b", b=bid)[0]["d"],
                                  money=lambda bid: rows("""SELECT booking_type,amount,base_amount,controller_amount,waive_off_amount,settlement_status,payment_use_case
                                      FROM transactions WHERE booking_id=:b ORDER BY id""", b=bid),
                                  release=lambda bid, **q: call("GET", f"/vendor/1/booking/{bid}/release-quote", console_id=STATION, **q).json["quote"])
            db.session.rollback(); run(f"DROP SCHEMA {schema} CASCADE"); db.session.commit()
            db.session.remove(); db.engine.dispose()
    finally:
        for name in _ours():
            sys.modules.pop(name)
        sys.modules.update(saved)


def due(env, bid):
    return sum(r["amount"] for r in env.money(bid) if r["settlement_status"] == "pending")


def test_lists_players_and_marks_the_one_without_a_name(env):
    bid = env.start()
    got = env.players(bid).json
    assert got["player_count"] == 2 and got["can_add"] and got["max_players"] == 4
    assert [(p["position"], p["name"]) for p in got["players"]] == [(1, "aakash sasanwar"), (2, None)]
    card = env.call("GET", f"/vendor/1/bookings/{bid}/details").json["booking"]
    assert card["squad_players"] == 2 and [p["name"] for p in card["players"]] == ["aakash sasanwar", None]
    assert env.players(bid, headers={}).status_code == 401


def test_staff_fill_in_the_missing_name(env):
    bid = env.start()
    saved = env.call("PUT", f"/vendor/1/bookings/{bid}/players/2", {"name": " Vikas  Rao ", "phone": "9876500000"})
    assert saved.status_code == 200, saved.json
    assert saved.json["players"][1]["name"] == "Vikas Rao" and saved.json["players"][1]["user_id"]
    assert env.details(bid)["members"] == [{"name": "Vikas Rao", "phone": "9876500000"}]
    assert due(env, bid) == 280  # a name never changes the bill
    for position, body, status in ((3, {"name": "X"}, 404), (0, {"name": "X"}, 404), (2, {"name": " "}, 400), (2, {"name": "X", "phone": "12"}, 400)):
        assert env.call("PUT", f"/vendor/1/bookings/{bid}/players/{position}", body).status_code == status


def test_staff_correct_any_existing_player_without_touching_their_hash_account(env):
    bid = env.start(members=[{"name": "Vikas", "phone": "9876500000"}])
    edit = lambda position, **body: env.call("PUT", f"/vendor/1/bookings/{bid}/players/{position}", body)
    assert edit(2, name="Vikas Rao", phone="9876500001").json["players"][1]["phone"] == "9876500001"
    main = edit(1, name="Akash S", phone="9000009163")
    assert main.status_code == 200, main.json
    assert [(p["name"], p["phone"]) for p in main.json["players"]] == [("Akash S", "9000009163"), ("Vikas Rao", "9876500001")]
    assert env.one("SELECT username FROM vendor_1_dashboard WHERE book_id=:b", b=bid) == "Akash S"  # the floor
    assert env.one("SELECT name FROM users WHERE id=5") == "aakash sasanwar"
    assert env.one("SELECT phone FROM contact_info WHERE parent_id=5") == "9000009162"
    assert env.one("SELECT member_user_id FROM booking_squad_members WHERE booking_id=:b AND member_position=1", b=bid) == 5
    assert due(env, bid) == 280
    # The corrected names carry into an extension, for a group and for one player.
    longer = env.call("POST", f"/vendor/1/bookings/{bid}/extend", {"minutes": 60, "paymentType": "pay_at_cafe", "deskProfile": "level3", "deskPricingMode": "variants"})
    assert longer.status_code == 200, longer.json
    [new] = longer.json["booking_ids"]
    assert env.one("SELECT username FROM vendor_1_dashboard WHERE book_id=:b", b=new) == "Akash S"
    assert [p["name"] for p in env.players(new).json["players"]] == ["Akash S", "Vikas Rao"]


def test_a_single_player_can_be_corrected_and_stays_a_single_player(env):
    bid = env.start(players=1)
    saved = env.call("PUT", f"/vendor/1/bookings/{bid}/players/1", {"name": "Akash S", "phone": ""})
    assert saved.status_code == 200 and saved.json["player_count"] == 1 and saved.json["players"][0]["name"] == "Akash S"
    assert not (env.details(bid) or {}).get("members") and due(env, bid) == 140


def test_two_friends_join_for_the_whole_slot_and_pay_at_the_end(env):
    bid = env.start(elapsed=20)
    quote = env.players(bid, add=2).json["quote"]
    assert quote["rate"]["name"] == "Level 3" and (quote["rate"]["price_before"], quote["rate"]["price_after"]) == (280, 560)
    assert quote["options"]["whole"]["amount"] == 280 and 38 <= quote["options"]["remaining"]["minutes"] <= 40
    assert quote["options"]["remaining"]["amount"] == round(280 * quote["options"]["remaining"]["minutes"] / 60)
    added = env.add(bid, expected=280)
    assert added.status_code == 200, added.json
    assert [p["name"] for p in added.json["players"]] == ["aakash sasanwar", None, "Rahul", "Sameer"]
    assert due(env, bid) == 560
    join = env.money(bid)[-1]
    assert (join["booking_type"], join["base_amount"], join["payment_use_case"]) == ("pay_at_cafe", 280, "pay_at_cafe")
    details = env.details(bid)
    assert details["player_count"] == 4 and details["desk_pricing"]["slot_base_amount"] == 560
    assert details["player_joins"][0]["positions"] == [3, 4]
    name, event = env.events[-1]
    assert name == "booking_payment_update" and event["event"] == "players_added" and event["amount_added"] == 280
    settled = env.call("POST", f"/booking/{bid}/settle-pending", {"mode_of_payment": "upi"})
    assert settled.json["settled_amount"] == 560 and due(env, bid) == 0


def test_friends_who_pay_only_for_the_time_left_from_when_they_came(env):
    bid = env.start(elapsed=30)
    came = (datetime.now(env.bc.IST).replace(tzinfo=None, second=0, microsecond=0) - timedelta(minutes=15)).isoformat()
    left = env.players(bid, add=2, joined_at=came).json["quote"]["options"]["remaining"]
    assert left["minutes"] == 45 and left["amount"] == 210  # 280 x 45/60
    added = env.add(bid, mode="remaining", payment="upi", expected=210, joined_at=came)
    assert added.status_code == 200, added.json
    paid = env.money(bid)[-1]
    assert (paid["booking_type"], paid["amount"], paid["settlement_status"], paid["payment_use_case"]) == ("direct", 210, "completed", "upi")
    assert due(env, bid) == 280  # the first two still pay at the end


def test_the_same_click_twice_charges_once_and_a_changed_price_is_refused(env):
    bid = env.start()
    assert env.add(bid, expected=200).json["code"] == "price_changed"
    assert env.add(bid).status_code == 409 and due(env, bid) == 280
    first = env.add(bid, expected=280, request_id="r1").json
    again = env.add(bid, expected=280, request_id="r1").json
    assert again["already_recorded"] and again["transaction_ids"] == first["transaction_ids"]
    assert due(env, bid) == 560 and env.players(bid).json["player_count"] == 4


@pytest.mark.parametrize("change, code", [
    ({"names": ("Rahul", " ")}, "name_required"), ({"names": ("A", "B", "C")}, "too_many_players"), ({"mode": "half"}, "charge_mode_required"),
    ({"payment": "barter"}, "payment_required"), ({"payment": "monthly_credit", "expected": 280}, "no_credit_account"),
    ({"mode": "remaining", "joined_at": "2099-01-01T10:00:00"}, "invalid_joined_at")])
def test_refusals_change_nothing(env, change, code):
    bid = env.start()
    before = env.details(bid)
    refused = env.add(bid, **change)
    assert refused.status_code in (400, 409) and refused.json["code"] == code, refused.json
    assert env.details(bid) == before and due(env, bid) == 280
    assert env.one("SELECT count(*) FROM booking_squad_members WHERE booking_id=:b", b=bid) == 1


def test_cash_needs_an_open_shift(env):
    bid = env.start()
    env.run("UPDATE cafe_staff_shifts SET closed_at=now()"); env.db.session.commit()
    assert env.add(bid, payment="cash", expected=280).json["code"] == "shift_required"
    assert env.add(bid, payment="upi", expected=280).status_code == 200


def test_gamer_credit_adds_to_what_the_gamer_owes(env):
    bid = env.start()
    env.fill("monthly_credit_accounts", id=1, vendor_id=1, user_id=5, credit_limit=300, outstanding_amount=0, billing_cycle_day=1, is_active=True)
    env.db.session.commit()
    assert env.add(bid, payment="monthly_credit", expected=280).status_code == 200
    assert env.one("SELECT outstanding_amount FROM monthly_credit_accounts") == 280
    assert env.one("SELECT amount FROM monthly_credit_ledgers") == 280
    # Over the limit: a fresh session's friends are refused and nothing is owed for them.
    assert env.one("SELECT count(*) FROM monthly_credit_ledgers") == 1


def test_ending_early_gives_back_only_the_time_each_group_paid_for(env):
    bid = env.start(elapsed=40, payment="upi")
    came = (datetime.now(env.bc.IST).replace(tzinfo=None, second=0, microsecond=0) - timedelta(minutes=10)).isoformat()
    assert env.add(bid, mode="remaining", payment="upi", expected=140, joined_at=came).status_code == 200  # 280 x 30/60
    quote = env.release(bid)
    # 20 of 60 minutes unused: 280 x 20/60 + 140 x 20/30, rounded once.
    assert quote["unused_minutes"] == 20 and quote["paid_amount"] == 420 and quote["return_amount"] == 187
    assert quote["pending_reduction"] == 0


def test_unpaid_friends_who_leave_early_owe_less(env):
    bid = env.start(elapsed=30)
    assert env.add(bid, expected=280).status_code == 200  # whole slot
    quote = env.release(bid)
    assert quote["pending_amount"] == 560 and quote["pending_reduction"] == 280 and quote["return_amount"] == 0
    played = env.call("GET", f"/booking/{bid}/played-time-quote").json["quote"]
    assert played["booked_amount"] == 560 and 280 <= played["charge"] <= 300


def test_played_time_bills_a_time_left_join_on_its_own_window(env):
    bid = env.start(elapsed=45)
    came = (datetime.now(env.bc.IST).replace(tzinfo=None, second=0, microsecond=0) - timedelta(minutes=15)).isoformat()
    env.add(bid, mode="remaining", expected=140, joined_at=came)
    until = datetime.now(env.bc.IST).replace(tzinfo=None, second=0, microsecond=0).isoformat()
    items = env.call("GET", f"/booking/{bid}/played-time-quote", played_until=until).json["quote"]["items"]
    assert [(i["booked_amount"], i["charge"]) for i in items] == [(280, 210), (140, 70)]


def test_extra_time_and_extension_are_priced_for_everyone_playing(env):
    bid = env.start(elapsed=59)
    env.add(bid, expected=280)
    env.run("UPDATE vendor_1_dashboard SET end_time=end_time-interval '30 minutes', start_time=start_time-interval '30 minutes' WHERE book_id=:b", b=bid)
    env.db.session.commit()
    from services import overtime_quote
    from models.booking import Booking
    over = overtime_quote.quote(env.db.session, 1, env.db.session.get(Booking, bid), STATION)
    env.db.session.rollback()
    assert over["players"] == 4
    # Rs 140/h each: the Rs 100/h station price is for one player and must not cap the group.
    assert over["rate_per_hour"] == pytest.approx(560, abs=2), over
    sheet = env.call("POST", "/vendor/1/flex-booking/quote", {
        "gameId": GAME, "startAt": over["scheduled_end"] + "+05:30", "durationMinutes": 60, "extendsBookingId": bid, "players": 1,
        "deskProfile": "level3"})
    assert sheet.json["price"]["net_amount"] == 560 and sheet.json["players"] == 4, sheet.json
    longer = env.call("POST", f"/vendor/1/bookings/{bid}/extend", {"minutes": 60, "paymentType": "pay_at_cafe", "deskProfile": "level3", "deskPricingMode": "variants"})
    assert longer.status_code == 200, longer.json
    [new] = longer.json["booking_ids"]
    assert due(env, new) == 560
    details = env.details(new)
    assert details["player_count"] == 4 and details["extends_booking_id"] == bid and details["desk_pricing"]["profile"] == "level3"
    # Same people at the same places, the unnamed one included.
    for part in (bid, new):
        assert [p["name"] for p in env.players(part).json["players"]] == ["aakash sasanwar", None, "Rahul", "Sameer"]
    # Friends joining the longer visit pay for both hours.
    assert env.players(new, add=1).status_code == 200 and env.players(new).json["can_add"] is False


def test_a_solo_player_becomes_a_group_and_the_rate_is_found_for_old_group_bookings(env):
    solo = env.start(players=1)
    assert env.add(solo, names=("Rahul",), expected=140).status_code == 200
    assert [p["name"] for p in env.players(solo).json["players"]] == ["aakash sasanwar", "Rahul"]
    # Group bookings made before today did not keep their rate card.
    env.run("UPDATE bookings SET squad_details=CAST(CAST(squad_details AS jsonb) - 'desk_pricing' AS json) WHERE id=:b", b=solo); env.db.session.commit()
    assert env.players(solo, add=1).json["quote"]["options"]["whole"]["amount"] == 140
    assert env.add(solo, names=("Sameer",), expected=140).status_code == 200
    assert due(env, solo) == 420


def test_controllers_are_charged_when_the_rate_leaves_them_out(env):
    env.run("UPDATE desk_rate_cards SET definition=jsonb_set(definition,'{controllers_included}','false')")
    env.fill("controller_pricing_rules", id=1, vendor_id=1, available_game_id=GAME, base_price=30, is_active=True); env.db.session.commit()
    bid = env.start()
    assert due(env, bid) == 310
    whole = env.players(bid, add=2).json["quote"]["options"]["whole"]
    assert (whole["gaming"], whole["controllers"], whole["amount"]) == (280, 60, 340)
    assert env.add(bid, expected=340).status_code == 200
    assert [r["booking_type"] for r in env.money(bid)][-2:] == ["pay_at_cafe", "extra_controller"] and due(env, bid) == 650
    longer = env.call("POST", f"/vendor/1/bookings/{bid}/extend", {"minutes": 60, "paymentType": "pay_at_cafe", "deskProfile": "level3", "deskPricingMode": "variants"})
    assert longer.status_code == 200, longer.json
    assert due(env, longer.json["booking_ids"][0]) == 560  # a per-session controller is not charged twice


def test_no_rate_for_the_bigger_group_asks_staff_for_the_amount(env):
    env.run("UPDATE desk_rate_cards SET definition=jsonb_set(definition,'{rules,0,max_players}','2')"); env.db.session.commit()
    bid = env.start()
    assert "No rate covers 3 players" in env.players(bid, add=1).json["quote"]["price_missing"]
    assert env.add(bid, names=("Rahul",)).json["code"] == "amount_required"
    assert env.add(bid, names=("Rahul",), amount=100).status_code == 200 and due(env, bid) == 380


def test_member_discount_applies_to_friends_and_pcs_need_their_own_station(env):
    bid = env.start()
    env.run("""UPDATE bookings SET squad_details=CAST(jsonb_set(CAST(squad_details AS jsonb),'{membership}',CAST(:m AS jsonb)) AS json) WHERE id=:b""",
            b=bid, m='{"gaming_percent": 10}')
    env.db.session.commit()
    assert env.players(bid, add=2).json["quote"]["options"]["whole"]["amount"] == 252
    assert env.add(bid, expected=252).status_code == 200
    row = env.money(bid)[-1]
    assert (row["base_amount"], row["waive_off_amount"], row["amount"]) == (280, 28, 252)
    pc = env.start(players=1, desk=False, console=21, game=20)
    got = env.players(pc).json
    assert got["can_add"] is False and "own PC" in got["blocked_reason"]
    assert env.add(pc, names=("Rahul",), expected=0).status_code == 409


def test_an_ended_session_takes_nobody_new(env):
    bid = env.start()
    env.run("UPDATE vendor_1_dashboard SET book_status='completed'"); env.db.session.commit()
    assert env.players(bid).json["can_add"] is False and env.add(bid, expected=280).status_code == 409


def test_new_booking_paid_part_cash_part_upi(env):
    bid = env.start(players=2, minutes=60, payment="Cash", payments=[{"mode": "cash", "amount": 100}, {"mode": "upi", "amount": 180}])
    paid = env.rows("SELECT mode_of_payment, amount, settlement_status, reference_id FROM transactions WHERE booking_id=:b ORDER BY amount", b=bid)
    assert [(r["mode_of_payment"].lower(), r["amount"], r["settlement_status"]) for r in paid] == [("cash", 100, "completed"), ("upi", 180, "completed")]
    assert sum(1 for r in paid if str(r["reference_id"] or "").startswith("split:")) == 1


def paid_by(env, bid):
    card = env.call("GET", f"/vendor/1/bookings/{bid}/details").json["booking"]
    return [(p["name"], p["mode"], p["amount"]) for p in card["player_payments"]]


def shares(*rows):
    return [{"player": p, "name": n, "mode": m, "amount": a} for p, n, m, a in rows]


def test_each_squad_player_pays_their_own_share_when_booking(env):
    bid = env.start(players=3, minutes=60, payment="Cash", members=[{"name": "Dev", "phone": ""}],
                    payments=shares((1, "aakash", "cash", 140), (2, "Dev", "upi", 140), (3, None, "cash", 140)))
    # Two players paid cash: one cash row, still told apart by name.
    assert sorted((r["payment_use_case"], r["amount"]) for r in env.money(bid)) == [("cash", 280), ("upi", 140)]
    assert paid_by(env, bid) == [("aakash sasanwar", "cash", 140), ("Dev", "upi", 140), ("Player 3", "cash", 140)]


def test_shares_at_the_end_with_added_tax_edits_and_a_friend_who_paid_on_joining(env):
    bid = env.start(players=2, minutes=60, members=[{"name": "Dev", "phone": ""}])
    assert env.add(bid, names=("Riya",), payment="card", expected=140).status_code == 200
    settle = lambda pay: env.call("POST", f"/booking/{bid}/settle-pending", {"payments": pay, "booking_types": ["direct", "pay_at_cafe", "booking"], "waive_off_amount": 30})
    assert settle(shares((1, "a", "cash", 150), (2, "Dev", "upi", 90))).status_code == 409
    for bad in (0, "2", True, None):
        pay = shares((1, "a", "cash", 150), (bad, "Dev", "upi", 100))
        assert settle(pay).status_code == 400, bad
    done = settle(shares((1, "a", "cash", 150), (2, "Dev", "upi", 100)))
    assert done.status_code == 200, done.json
    assert paid_by(env, bid) == [("aakash sasanwar", "cash", 150), ("Dev", "upi", 100), ("Riya", "card", 140)]

    ids = [r["id"] for r in env.rows("SELECT id FROM transactions WHERE booking_id=:b", b=bid)]
    env.run("CREATE TABLE cafe_activity_audit(id serial, vendor_id int, actor_id varchar(80), actor_name varchar(120), action varchar(64), details json, created_at timestamp)")
    env.db.session.commit()
    seen = env.call("GET", "/vendor/1/desk-payments", ids=str(ids[0])).json["payment"]
    assert [p["name"] for p in seen["players"]] == ["aakash sasanwar", "Dev", "Riya"] and len(seen["player_payments"]) == 3
    put = lambda pay: env.call("PUT", "/vendor/1/desk-payments", {"transaction_ids": ids, "payments": pay})
    # Same totals each way, but another player paid them: still a change worth recording.
    swapped = put(shares((1, "a", "upi", 100), (2, "Dev", "cash", 150), (3, "Riya", "card", 140))).json
    assert swapped["changed"] and swapped["payment"]["history"][0]["to"] == \
        "aakash sasanwar UPI ₹100 + Dev Cash ₹150 + Riya Card ₹140, discount ₹30"
    assert paid_by(env, bid) == [("aakash sasanwar", "upi", 100), ("Dev", "cash", 150), ("Riya", "card", 140)]
    ids = swapped["payment"]["transaction_ids"]
    assert put(shares((1, "a", "upi", 100), (2, "Dev", "cash", 150), (3, "Riya", "card", 140))).json["changed"] is False
    # Edited without naming players: the old names no longer hold.
    assert put([{"mode": "cash", "amount": 390}]).status_code == 200 and paid_by(env, bid) == []
    assert "player_payments" not in env.details(bid)


def test_shares_follow_the_real_bill_and_the_right_booking():
    from services import player_payments as pp
    mine = pp.parse(shares((1, "A", "cash", 50), (2, "B", "cash", 25), (3, "C", "upi", 25)))
    fitted = pp.fit(mine, {"cash": 8850, "upi": 2950})  # GST added on top
    assert [(s["player"], s["paise"]) for s in fitted] == [(1, 5900), (2, 2950), (3, 2950)]
    assert sum(s["paise"] for s in pp.fit(pp.parse(shares((1, "A", "cash", 1), (2, "B", "cash", 1), (3, "C", "cash", 1))), {"cash": 1000})) == 1000
    assert pp.parse([{"mode": "cash", "amount": 5}]) == [] and pp.parse(None) == []
    # Details copied to another booking do not make its players look paid.
    copied = {"player_payments": [{"booking_id": 1, "player": 1, "name": "A", "mode": "cash", "amount": 5}]}
    assert pp.view({2: copied}, []) == [] and len(pp.view({1: copied}, [])) == 1


def test_two_bookings_paid_together_keep_each_players_total(env, monkeypatch):
    from services import player_payments as pp
    saved = {}
    monkeypatch.setattr(pp, "_save", lambda b, s, keep: saved.__setitem__(b, [(x["player"], x["mode"], x["paise"]) for x in s]))
    row = lambda b, mode, amount: {"booking_id": b, "mode_of_payment": mode, "amount": amount, "total_with_tax": 0}
    pp.spread([row(1, "cash", 100), row(2, "cash", 50), row(2, "upi", 50)],
              pp.parse(shares((1, "A", "cash", 75), (2, "B", "cash", 75), (3, "C", "upi", 50))), {"cash": 15000, "upi": 5000})
    assert saved == {1: [(1, "cash", 7500), (2, "cash", 2500)], 2: [(2, "cash", 5000), (3, "upi", 5000)]}


@pytest.mark.parametrize("players", [1, 2])
@pytest.mark.parametrize("choice", [False, True, None])
def test_whatsapp_can_be_switched_off_for_one_booking(env, players, choice):
    extra = {} if choice is None else {"whatsappConfirmation": choice}
    details = env.details(env.start(players=players, **extra)) or {}
    assert details.get("whatsapp_off") is (True if choice is False else None)


@pytest.mark.parametrize("cafe_default", [True, False])
def test_untouched_whatsapp_switch_follows_the_cafe_setting(env, monkeypatch, cafe_default):
    from services import whatsapp_automation
    monkeypatch.setattr(whatsapp_automation, "preferences", lambda vendor: {"desk_confirmation_default": cafe_default})
    off = lambda choice: (env.details(env.start(whatsappConfirmation=choice)) or {}).get("whatsapp_off")
    assert off("default") is (None if cafe_default else True)


def test_a_walkin_booked_by_name_again_stays_one_gamer(env):
    who = dict(players=1, desk=False, game=20, console=21, userId=None, phone="", email="")
    env.bc._ensure_vendor_booking_field_preferences_table()
    env.run("INSERT INTO vendor_booking_field_preferences(vendor_id,require_phone) VALUES (1,false)")
    env.db.session.commit()

    def booked_by(bid):
        # They have left: the station and its slots are free for the next booking.
        env.run("DELETE FROM vendor_1_dashboard"); env.run("DELETE FROM cafe_slot_reservations")
        env.run("UPDATE vendor_1_slot SET available_slot=2,is_available=true")
        env.run("UPDATE vendor_1_console_availability SET is_available=true"); env.db.session.commit()
        return env.one("SELECT user_id FROM bookings WHERE id=:b", b=bid)

    first = booked_by(env.start(name="Bhanu", **who))
    assert booked_by(env.start(name="bhanu", **who)) == first
    assert env.one("SELECT count(*) FROM users WHERE lower(name)='bhanu'") == 1
    assert booked_by(env.start(name="Bhanu", **{**who, "phone": "9845654785"})) != first  # a phone says who they are
    assert booked_by(env.start(name="Rahul", **who)) != first


def test_extra_time_setting_is_saved_and_changes_the_desk_quote(env):
    from services import overtime_quote
    from models.booking import Booking
    bid = env.start(elapsed=59)
    env.run("UPDATE vendor_1_dashboard SET end_time=end_time-interval '30 minutes', start_time=start_time-interval '30 minutes' WHERE book_id=:b", b=bid)
    env.db.session.commit()

    def amount():
        value = overtime_quote.quote(env.db.session, 1, env.db.session.get(Booking, bid), STATION)["amount"]
        env.db.session.rollback()
        return value

    url = "/vendor/1/extra-time/settings"
    before = env.call("GET", url).json
    assert before["settings"] == {"charge_extra_time": True, "round_off_minutes": 0} and before["schema_ready"] is False
    assert env.call("PUT", url, {"charge_extra_time": False}).status_code == 503
    env.run((ROOT / "sql/20261228_extra_time_setting.sql").read_text()); env.db.session.commit()
    assert amount() > 0
    assert env.call("PUT", url, {"charge_extra_time": "no"}).status_code == 400
    assert env.call("PUT", url, {"charge_extra_time": False}).json["settings"]["charge_extra_time"] is False
    assert env.call("GET", url).json["settings"]["charge_extra_time"] is False and amount() == 0
    env.call("PUT", url, {"charge_extra_time": True})
    assert amount() > 0


def test_staff_can_round_off_extra_time_within_the_cafe_limit(env):
    from services import overtime_quote
    from models.booking import Booking
    bid = env.start(elapsed=59)
    env.run("UPDATE vendor_1_dashboard SET end_time=end_time-interval '5 minutes', start_time=start_time-interval '5 minutes' WHERE book_id=:b", b=bid)
    env.db.session.commit()

    def quote():
        value = overtime_quote.quote(env.db.session, 1, env.db.session.get(Booking, bid), STATION)
        env.db.session.rollback()
        return value

    url = "/vendor/1/extra-time/settings"
    env.run((ROOT / "sql/20261228_extra_time_setting.sql").read_text()); env.db.session.commit()
    assert quote()["can_round_off"] is False  # before the migration: off, and the quote still works
    assert env.call("PUT", url, {"round_off_minutes": 5}).status_code == 503
    for _ in range(2):  # safe to run twice
        env.run((ROOT / "sql/20270101_extra_time_round_off.sql").read_text()); env.db.session.commit()
    assert env.call("GET", url).json["settings"] == {"charge_extra_time": True, "round_off_minutes": 0}
    for bad in (11, -1, "5", True, 2.5, None):
        assert env.call("PUT", url, {"round_off_minutes": bad}).status_code == 400

    priced = quote()
    minutes, amount = (priced["overtime_seconds"] + 30) // 60, priced["amount"]
    assert 2 <= minutes <= 9 and amount > 0 and priced["can_round_off"] is False
    slot = env.one("SELECT slot_id FROM bookings WHERE id=:b", b=bid)
    day = env.one("SELECT date FROM vendor_1_dashboard WHERE book_id=:b LIMIT 1", b=bid)
    user = env.one("SELECT user_id FROM bookings WHERE id=:b", b=bid)
    body = {"consoleNumber": STATION, "consoleType": "ps5", "date": str(day), "booking_id": bid, "slotId": slot, "userId": user,
            "username": "aakash", "gameId": GAME, "vendorId": 1, "modeOfPayment": "pending", "round_off": True,
            "played_until": priced["priced_until"], "reference_id": "settlement-round-off"}
    extras = lambda: env.one("SELECT count(*) FROM transactions WHERE booking_id=:b AND booking_type='extra'", b=bid)

    assert env.call("POST", "/extraBooking", body).status_code == 409 and extras() == 0  # switched off
    env.call("PUT", url, {"round_off_minutes": minutes - 1})
    assert env.call("POST", "/extraBooking", body).status_code == 409 and extras() == 0  # over the limit
    assert env.call("PUT", url, {"round_off_minutes": minutes}).json["settings"] == {"charge_extra_time": True, "round_off_minutes": minutes}
    env.call("PUT", url, {"charge_extra_time": True})
    assert env.call("GET", url).json["settings"]["round_off_minutes"] == minutes  # one setting never resets the other
    due = lambda: env.call("GET", f"/booking/{bid}/payment-summary").json["financial_summary"]["amount_due"]
    owed = due()
    done = env.call("POST", "/extraBooking", body)
    assert done.status_code == 201 and done.json["rounded_off_amount"] == amount
    assert env.call("POST", "/extraBooking", body).status_code == 200 and extras() == 1  # a retry records nothing new
    row = env.run("""SELECT amount, original_amount, waive_off_amount, settlement_status, mode_of_payment FROM transactions
        WHERE booking_id=:b AND booking_type='extra'""", b=bid).one()
    assert (float(row[0]), float(row[1]), float(row[2]), row[3], row[4]) == (0, amount, amount, "completed", "free")
    env.db.session.rollback()
    assert due() == owed and quote()["amount"] <= amount / minutes + 1  # nothing to pay, and not billed again


def test_breakdown_shows_each_players_times_and_price_of_an_extended_visit(env):
    """Booking #1505: a group books an hour, extends it, and a friend then joins for the time left."""
    bid = env.start(players=3, elapsed=50)
    look = lambda b, **q: env.call("GET", f"/vendor/1/bookings/{b}/breakdown", **q)
    longer = env.call("POST", f"/vendor/1/bookings/{bid}/extend", {"minutes": 30, "paymentType": "pay_at_cafe", "deskProfile": "level3", "deskPricingMode": "variants"})
    [new] = longer.json["booking_ids"]
    env.run("UPDATE vendor_1_dashboard SET book_status='current' WHERE book_id=:b", b=new); env.db.session.commit()
    left = env.players(new, add=1).json["quote"]["options"]["remaining"]
    assert env.add(new, names=("Abhay",), mode="remaining", expected=left["amount"]).status_code == 200
    got = look(bid)
    assert got.status_code == 200, got.json
    visit = got.json["breakdown"]
    assert visit == look(new).json["breakdown"] and visit["booking_ids"] == [bid, new] and visit["state"] == "playing"
    assert [p["amount"] for p in visit["players"]] == [210, 210, 210, left["amount"]]
    assert visit["total"] == visit["due"] == 630 + left["amount"] == sum(p["amount"] for p in visit["players"])
    first, *_, abhay = visit["players"]
    assert abhay["name"] == "Abhay" and abhay["joined_later"] and abhay["check_in"] > first["check_in"] and abhay["check_out"] is None
    assert [(l["kind"], l["amount"]) for l in visit["lines"]] == [("play", 420), ("extended", 210), ("joined", left["amount"])]

    # Ended: the same people leave at the time the desk ended it. The two halves of a split payment stay with who owed them.
    paid = env.call("POST", f"/booking/{bid}/settle-pending", {"payments": [{"mode": "cash", "amount": 100}, {"mode": "upi", "amount": 320}]})
    assert paid.status_code == 200, paid.json
    stop = visit["players"][3]["check_in"] + ":00"
    env.run("UPDATE vendor_1_dashboard SET book_status='completed'")
    env.run("UPDATE bookings SET squad_details=CAST(jsonb_set(squad_details::jsonb,'{released_at}',to_jsonb(CAST(:s AS text))) AS json)", s=stop)
    env.db.session.commit()
    done = look(bid, **{"with": str(new)}).json["breakdown"]
    assert done["state"] == "ended" and {p["check_out"] for p in done["players"]} == {stop[:16]}
    assert [p["amount"] for p in done["players"]] == [210, 210, 210, left["amount"]] and done["due"] == 210 + left["amount"]
    assert look(bid, headers={}).status_code == 401 and look(99999).status_code == 404


def test_food_goes_to_the_player_it_was_ordered_for_or_is_shared(env):
    bid = env.start(players=2, members=[{"name": "Abhay", "phone": "9876500000"}])
    env.fill("extra_service_categories", id=1, vendor_id=1, name="Snacks", is_active=True)
    env.fill("extra_service_menus", id=7, category_id=1, name="Maggi", price=60, is_active=True)
    order = lambda **who: env.call("POST", f"/booking/{bid}/add-meals", {"settle_on_release": True, "meals": [{"menu_item_id": 7, "quantity": 1}], **who})
    for who in ({"squad_member": {"member_position": 2}}, {"for_everyone": True}):
        made = order(**who)
        assert made.status_code == 200, made.json
    look = lambda: env.call("GET", f"/vendor/1/bookings/{bid}/breakdown").json["breakdown"]
    visit = look()
    assert [(p["amount"], p["food"]) for p in visit["players"]] == [(170, 30), (230, 90)] and visit["total"] == 400
    assert [(l["for_player"], l["positions"], l["amount"]) for l in visit["lines"] if l["kind"] == "food"] == [(True, [2], 60), (False, [1, 2], 60)]
    assert [e["member_name"] for e in env.details(bid)["member_meal_ledger"]] == ["Abhay"]  # food for everyone is nobody's
    # An older order has no transaction_id: it is found by its time and amount.
    env.run("UPDATE bookings SET squad_details=CAST(squad_details::jsonb #- '{member_meal_ledger,0,transaction_id}' AS json) WHERE id=:b", b=bid)
    env.db.session.commit()
    assert sorted(p["food"] for p in look()["players"]) == [30, 90]
    # Apps that name nobody still record it under the main person.
    assert order().status_code == 200 and look()["players"][0]["food"] == 90


def test_food_for_a_player_nobody_named_yet_is_not_put_on_the_main_person(env):
    bid = env.start(players=2, members=[{"name": "Abhay", "phone": "9876500000"}])
    assert env.add(bid, names=("Rahul",), expected=140, payment="upi").status_code == 200
    env.run("DELETE FROM booking_squad_members WHERE booking_id=:b AND member_position=3", b=bid); env.db.session.commit()
    env.fill("extra_service_categories", id=1, vendor_id=1, name="Snacks", is_active=True)
    env.fill("extra_service_menus", id=7, category_id=1, name="Maggi", price=60, is_active=True)
    made = env.call("POST", f"/booking/{bid}/add-meals", {"settle_on_release": True, "squad_member": {"member_position": 3}, "meals": [{"menu_item_id": 7, "quantity": 1}]})
    assert made.status_code == 200, made.json
    players = env.call("GET", f"/vendor/1/bookings/{bid}/breakdown").json["breakdown"]["players"]
    # Rahul's play is already paid by UPI, so only the food is left to collect for that player.
    assert [(p["amount"], p["due"]) for p in players] == [(140, 140), (140, 140), (200, 60)]


def test_breakdown_shares_food_sold_with_the_slot_and_keeps_discounts_apart():
    from datetime import datetime as dt
    from services.visit_breakdown import build
    row = lambda i, kind, amount, **k: {"id": i, "booking_id": 1, "booking_type": kind, "settlement_status": "pending", "amount": amount,
                                        "total_with_tax": 0, "meals_amount": 0, "reference_id": None, "created_at": dt(2027, 1, 2), **k}
    visit = build([{"id": 1, "start": dt(2027, 1, 2, 3), "end": dt(2027, 1, 2, 4), "details": {}}],
                  [row(1, "pay_at_cafe", 250, meals_amount=50), row(2, "extra", 101), row(3, "settlement_waive_off", -20), row(4, "direct", 90, settlement_status="cancelled")],
                  [{"position": 1, "name": "A"}, {"position": 2, "name": None}], "playing")
    assert [p["amount"] for p in visit["players"]] == [175.5, 175.5] and visit["total"] == 331
    assert [(l["kind"], l["amount"]) for l in visit["lines"]] == [("food", 50), ("play", 200), ("extra_time", 101), ("settlement_waive_off", -20)]


# --------------------------------------------------- one or two players leave, the rest play on


def _leaver(env):
    def leave(bid, *places, **body):
        quote = env.call("GET", f"/vendor/1/bookings/{bid}/players/checkout", players=",".join(map(str, places)),
                         **{k: v for k, v in body.items() if k == "left_at"}, **({"round_off": 1} if body.get("round_off") else {}))
        assert quote.status_code == 200, quote.json
        total = quote.json["quote"]["total"]
        if "mode" in body:
            body["payments"] = [{"mode": body.pop("mode"), "amount": total}]
        sent = {"players": list(places), "request_id": uuid.uuid4().hex, "expected_total": total, **body}
        return env.call("POST", f"/vendor/1/bookings/{bid}/players/checkout", sent), total, sent
    look = lambda bid: env.call("GET", f"/vendor/1/bookings/{bid}/breakdown").json["breakdown"]
    return leave, look


NAMED = [{"name": "Abhay", "phone": "9876500000"}, {"name": "Panav", "phone": "9876500001"}]


def test_a_player_leaves_and_pays_their_own_part_while_the_others_play_on(env):
    leave, look = _leaver(env)
    bid = env.start(players=3, elapsed=20, members=NAMED)
    made, total, sent = leave(bid, 2, mode="upi")
    assert made.status_code == 200 and total == 140 and made.json["playing"] == 2, made.json
    visit = look(bid)
    main, abhay, panav = visit["players"]
    assert visit["state"] == "playing" and visit["total"] == 420 and visit["due"] == 280
    assert abhay["state"] == "ended" and abhay["left_early"] and abhay["check_out"] and (abhay["amount"], abhay["due"]) == (140, 0)
    assert [(p["state"], p["amount"], p["due"]) for p in (main, panav)] == [("playing", 140, 140)] * 2
    assert sorted((r["settlement_status"], r["amount"]) for r in env.money(bid)) == [("completed", 140), ("pending", 280)]
    assert [(p["player"], p["mode"], p["amount"]) for p in env.details(bid)["player_payments"]] == [(2, "upi", 140)]
    # The same click again takes nothing more, and someone who left can't leave twice.
    again = env.call("POST", f"/vendor/1/bookings/{bid}/players/checkout", sent)
    assert again.json["already_recorded"] and due(env, bid) == 280
    assert env.call("POST", f"/vendor/1/bookings/{bid}/players/checkout", {**sent, "request_id": "x"}).json["code"] == "already_left"
    # An extension and the food for everyone are only for those still there.
    longer = env.call("POST", f"/vendor/1/bookings/{bid}/extend", {"minutes": 60, "paymentType": "pay_at_cafe", "deskProfile": "level3", "deskPricingMode": "variants"})
    assert longer.status_code == 200, longer.json
    [new] = longer.json["booking_ids"]
    assert due(env, new) == 280
    visit = look(bid)
    assert [p["amount"] for p in visit["players"]] == [280, 140, 280] and [p["due"] for p in visit["players"]] == [280, 0, 280]
    assert [p["name"] for p in env.players(new).json["players"]] == ["aakash sasanwar", "Abhay", "Panav"]
    # A friend who joins now is priced as the third player, not the fourth.
    assert env.players(new, add=1).json["quote"]["players_after"] == 3
    joined = env.add(new, names=("Rahul",), expected=280)
    assert joined.status_code == 200, joined.json
    assert [p["amount"] for p in look(new)["players"]] == [280, 140, 280, 280]


def test_a_friend_pays_for_the_player_who_leaves(env):
    leave, look = _leaver(env)
    bid = env.start(players=4, elapsed=20, members=NAMED)
    made, total, _ = leave(bid, 2, paid_by=3)
    assert made.status_code == 200 and made.json["collected"] == 0, made.json
    visit = look(bid)
    assert [p["due"] for p in visit["players"]] == [140, 0, 280, 140] and visit["due"] == 560 == due(env, bid)
    assert visit["players"][1]["paid_by"] == 3 and visit["players"][2]["paying_for"] == [{"position": 2, "amount": 140}]
    # That friend leaves too and pays for both, part cash and part UPI.
    made, total, _ = leave(bid, 3, payments=[{"mode": "cash", "amount": 100, "player": 3}, {"mode": "upi", "amount": 180, "player": 3}])
    assert made.status_code == 200 and total == 280, made.json
    assert [p["due"] for p in look(bid)["players"]] == [140, 0, 0, 140] and due(env, bid) == 280
    # Two can leave together, but the last ones end the session.
    assert env.call("GET", f"/vendor/1/bookings/{bid}/players/checkout", players="1,4").json["code"] == "last_player"
    # The rest is settled at the end as always.
    done = env.call("POST", f"/booking/{bid}/settle-pending", {"payments": [{"mode": "cash", "amount": 280}]})
    assert done.status_code == 200 and look(bid)["due"] == 0 and [p["due"] for p in look(bid)["players"]] == [0] * 4


def test_someone_checked_out_by_mistake_can_be_brought_back(env):
    leave, look = _leaver(env)
    bid = env.start(players=3, elapsed=20, members=NAMED)
    assert leave(bid, 2, paid_by=1)[0].status_code == 200
    back = env.call("DELETE", f"/vendor/1/bookings/{bid}/players/2/checkout")
    assert back.status_code == 200 and back.json["playing"] == 3, back.json
    assert [(p["state"], p["due"]) for p in look(bid)["players"]] == [("playing", 140)] * 3
    # Paid, back again, and only what comes after is theirs to pay.
    assert leave(bid, 2, mode="cash")[0].status_code == 200
    assert env.call("DELETE", f"/vendor/1/bookings/{bid}/players/2/checkout").status_code == 200
    longer = env.call("POST", f"/vendor/1/bookings/{bid}/extend", {"minutes": 60, "paymentType": "pay_at_cafe", "deskProfile": "level3", "deskPricingMode": "variants"})
    assert longer.status_code == 200 and [p["due"] for p in look(bid)["players"]] == [280, 140, 280]


def test_extra_time_is_charged_for_who_was_playing_in_each_part_of_it(env):
    from services import overtime_quote
    from models.booking import Booking
    leave, look = _leaver(env)
    bid = env.start(players=3, elapsed=120, members=NAMED)  # an hour over
    half = env.rows("SELECT date+start_time t FROM vendor_1_dashboard WHERE book_id=:b", b=bid)[0]["t"] + timedelta(minutes=90)
    made, total, _ = leave(bid, 2, mode="card", left_at=half.isoformat())
    assert made.status_code == 200 and total == 210, made.json  # the hour, and half an hour extra
    assert [p["due"] for p in look(bid)["players"]] == [140, 0, 140]  # their own extra time is still running
    over = overtime_quote.quote(env.db.session, 1, env.db.session.get(Booking, bid), STATION, played_until=half + timedelta(minutes=30))
    env.db.session.rollback()
    # Half an hour for three and half an hour for two, less what the one who left paid.
    assert (over["gross_amount"], over["already_recorded"], over["amount"], over["players"]) == (350, 70, 280, 2), over
    assert over["by_player"] == [{"position": 1, "amount": 140}, {"position": 3, "amount": 140}]


def test_an_uneven_share_is_paid_in_whole_rupees_and_the_bill_still_adds_up(env):
    leave, look = _leaver(env)
    bid = env.start(players=3, elapsed=10, members=NAMED)
    env.run("UPDATE transactions SET amount=500,total_with_tax=500,base_amount=500 WHERE booking_id=:b", b=bid); env.db.session.commit()
    made, total, _ = leave(bid, 3, mode="cash")
    assert made.status_code == 200 and total == 167, made.json
    visit = look(bid)
    assert [p["due"] for p in visit["players"]] == [166.5, 166.5, 0] and visit["due"] == 333 == due(env, bid) and visit["total"] == 500


def test_check_out_refusals_change_nothing(env):
    bid = env.start(players=2, elapsed=10, members=NAMED[:1])
    send = lambda b, **body: env.call("POST", f"/vendor/1/bookings/{b}/players/checkout", {"players": [2], "request_id": "r", "expected_total": 140, **body})
    assert send(bid).json["code"] == "payment_required"
    assert send(bid, expected_total=100, payments=[{"mode": "cash", "amount": 100}]).json["code"] == "price_changed"
    assert send(bid, paid_by=2).json["code"] == "invalid_paid_by"
    assert send(bid, payments=[{"mode": "cash", "amount": 90}]).status_code == 409
    assert send(bid, payments=[{"mode": "monthly_credit", "amount": 140}]).status_code == 400
    assert env.call("POST", f"/vendor/1/bookings/{bid}/players/checkout", {}, headers={}).status_code == 401
    env.run("UPDATE cafe_staff_shifts SET closed_at=now()"); env.db.session.commit()
    assert send(bid, payments=[{"mode": "cash", "amount": 140}]).status_code in (403, 409)
    assert due(env, bid) == 280 and "player_leaves" not in env.details(bid)


def test_running_extra_time_shows_each_playing_players_part(env):
    leave, look = _leaver(env)
    bid = env.start(players=3, elapsed=30, members=NAMED)
    assert look(bid)["extra_now"] is None
    booked_end = env.rows("SELECT date+end_time t FROM vendor_1_dashboard WHERE book_id=:b", b=bid)[0]["t"]
    env.run("UPDATE vendor_1_dashboard SET start_time=start_time-interval '45 minutes', end_time=end_time-interval '45 minutes' WHERE book_id=:b", b=bid)
    env.db.session.commit()
    visit = look(bid)  # 15 minutes over, Rs 140 an hour each
    assert visit["extra_now"]["minutes"] in (15, 16) and 105 <= visit["extra_now"]["amount"] <= 114, visit["extra_now"]
    assert len({p["extra"] for p in visit["players"]}) <= 2 and sum(p["extra"] for p in visit["players"]) == pytest.approx(visit["extra_now"]["amount"])
    assert visit["total"] == visit["due"] == 420  # charged by End session, not by looking
    # Left when the booked time ended: none of it is theirs, and the other two pay only for themselves.
    made, total, _ = leave(bid, 2, mode="upi", left_at=(booked_end - timedelta(minutes=45)).isoformat())
    assert made.status_code == 200 and total == 140, made.json
    visit = look(bid)
    assert visit["players"][1]["extra"] == 0 and 70 <= visit["extra_now"]["amount"] <= 76
    assert visit["players"][0]["extra"] == pytest.approx(visit["players"][2]["extra"], abs=0.01) == visit["extra_now"]["amount"] / 2


def _end(env, bid, at, left=None):
    """End session as the desk does it: the quote, then the charge. Returns the quote."""
    row = env.rows("SELECT b.slot_id,b.game_id,b.user_id FROM bookings b WHERE b.id=:b", b=bid)[0]
    times = {"left": ",".join(f"{p}@{t.isoformat()}" for p, t in left.items())} if left else {}
    quote = env.call("GET", f"/booking/{bid}/overtime-quote", console_id=STATION, played_until=at.isoformat(), **times)
    assert quote.status_code == 200, quote.json
    made = env.call("POST", "/extraBooking", {"consoleNumber": STATION, "consoleType": "PS5", "date": "2027-01-02", "slotId": row["slot_id"],
        "userId": row["user_id"], "username": "x", "gameId": row["game_id"], "modeOfPayment": "pending", "vendorId": 1, "booking_id": bid,
        "reference_id": uuid.uuid4().hex, "played_until": at.isoformat(),
        **({"left": [{"player": p, "left_at": t.isoformat()} for p, t in left.items()]} if left else {})})
    assert made.status_code in (200, 201), made.json
    return quote.json["quote"]


@pytest.mark.parametrize("way", ["abhay_first", "panav_first", "nobody_first", "abhay_pays_later", "only_panav_first"])
def test_every_order_of_checking_out_gives_each_player_the_same_amount(env, way):
    """One hour booked, 36 minutes over. Abhay left at the booked end, Panav 12 minutes later, two stayed."""
    leave, look = _leaver(env)
    bid = env.start(players=4, elapsed=100, members=NAMED)
    booked_end = env.rows("SELECT date+end_time t FROM vendor_1_dashboard WHERE book_id=:b", b=bid)[0]["t"]
    abhay, panav, at = booked_end, booked_end + timedelta(minutes=12), booked_end + timedelta(minutes=36)
    if way == "abhay_first":
        assert leave(bid, 2, mode="cash", left_at=abhay.isoformat())[1] == 140
        assert leave(bid, 3, mode="upi", left_at=panav.isoformat())[1] == 168
        quote = _end(env, bid, at)
    elif way == "panav_first":
        assert leave(bid, 3, mode="upi", left_at=panav.isoformat())[1] == 168
        assert leave(bid, 2, mode="cash", left_at=abhay.isoformat())[1] == 140
        quote = _end(env, bid, at)
    elif way == "nobody_first":
        quote = _end(env, bid, at, {2: abhay, 3: panav})
        assert quote["amount"] == 196 and [p["amount"] for p in quote["by_player"]] == [84, 0, 28, 84]
        [extra] = [line for line in look(bid)["lines"] if line["kind"] == "extra_time"]
        assert extra["amount"] == 196 and [(p["position"], p["amount"]) for p in extra["parts"]] == [(1, 84), (3, 28), (4, 84)]
    elif way == "abhay_pays_later":
        made, total, _ = leave(bid, 2, pay_later=True, left_at=abhay.isoformat())
        assert made.status_code == 200 and made.json["collected"] == 0, made.json
        assert [p["due"] for p in look(bid)["players"]] == [140] * 4
        quote = _end(env, bid, at, {3: panav})
    else:
        assert leave(bid, 3, paid_by=1, left_at=panav.isoformat())[1] == 168
        quote = _end(env, bid, at, {2: abhay})
    visit = look(bid)
    assert [p["amount"] for p in visit["players"]] == [224, 140, 168, 224], visit
    assert visit["total"] == 756 and visit["due"] == sum(p["due"] for p in visit["players"]) == due(env, bid)
    assert [p["check_out"][-5:] for p in visit["players"] if p.get("left_early")] == [t.isoformat()[11:16] for t in (abhay, panav)]
    # Nothing more to charge, whoever asks again.
    assert _end(env, bid, at)["amount"] == 0
    if visit["due"]:
        paid = env.call("POST", f"/booking/{bid}/settle-pending", {"payments": [{"mode": "cash", "amount": visit["due"]}]})
        assert paid.status_code == 200, paid.json
    assert [p["amount"] for p in look(bid)["players"]] == [224, 140, 168, 224] and look(bid)["due"] == 0


def test_extra_time_paid_on_leaving_is_not_charged_again_when_the_rest_extend(env):
    leave, look = _leaver(env)
    bid = env.start(players=3, elapsed=80, members=NAMED)
    booked_end = env.rows("SELECT date+end_time t FROM vendor_1_dashboard WHERE book_id=:b", b=bid)[0]["t"]
    assert leave(bid, 2, mode="cash", left_at=(booked_end + timedelta(minutes=15)).isoformat())[1] == 175
    longer = env.call("POST", f"/vendor/1/bookings/{bid}/extend", {"minutes": 60, "paymentType": "pay_at_cafe", "deskProfile": "level3", "deskPricingMode": "variants"})
    assert longer.status_code == 200, longer.json
    # The extension covers those minutes for the two who stay; what Abhay paid stays.
    assert [(p["amount"], p["due"]) for p in look(bid)["players"]] == [(280, 280), (175, 0), (280, 280)]


def test_someone_has_to_play_until_the_end(env):
    bid = env.start(players=2, elapsed=90, members=NAMED[:1])
    at = env.rows("SELECT date+end_time t FROM vendor_1_dashboard WHERE book_id=:b", b=bid)[0]["t"].isoformat()
    assert env.call("GET", f"/booking/{bid}/overtime-quote", left=f"1@{at},2@{at}").status_code == 400
    assert env.call("GET", f"/booking/{bid}/overtime-quote", left="2@soon").status_code == 400
