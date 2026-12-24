"""The mobile app's cafe booking checkout, end to end on a disposable PostgreSQL schema (DESK_TEST_URI).

Requests carry exactly what the app sends (HFG-frontend feature/retention-sprint);
only Razorpay and the token decryption are replaced.
"""
import hashlib
import hmac
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from sqlalchemy import text

from test_admin_bookings_db import env  # noqa: F401  (fixture)

PS5, PC = 10, 50


@pytest.fixture
def shop(env, monkeypatch):
    from controllers import booking_controller, slot_controller
    from services import security
    app = env.client.application
    monkeypatch.setitem(app.config, "JWT_SECRET_KEY", "s" * 40)
    monkeypatch.setitem(app.config, "ENCRYPT_PRIVATE_KEY", "unused")
    monkeypatch.setattr(security, "decode_user", lambda value, key: value)
    monkeypatch.setattr(booking_controller, "_send_booking_mail_async", lambda *a, **k: None)
    monkeypatch.setattr(booking_controller, "_send_vendor_booking_mail_async", lambda *a, **k: None)
    monkeypatch.setattr(slot_controller, "_expected_blocks_for_date", lambda *a: None)
    monkeypatch.setitem(app.extensions, "scheduler", SimpleNamespace(enqueue_in=lambda *a, **k: None))
    run, fill, day = env.run, env.fill, env.tomorrow
    fill("available_games", id=PC, vendor_id=1, game_name="PC", total_slot=4, single_slot_price=50)
    for c in range(1, 5):
        fill("consoles", id=50 + c, vendor_id=1, model_number=f"PC0{c}", console_number=c, console_type="pc")
        fill("available_game_console", available_game_id=PC, console_id=50 + c)
    for h in range(24):
        fill("slots", id=500 + h, gaming_type_id=PC, start_time=time(h), end_time=time((h + 1) % 24), available_slot=4)
    run("INSERT INTO vendor_1_slot SELECT 1,id,:d,4,true FROM slots WHERE gaming_type_id=50", d=day)
    run("CREATE TABLE vendor_1_promo_detail(booking_id int, transaction_id int, promo_code text, discount_applied text, actual_price numeric)")
    run("CREATE TABLE IF NOT EXISTS payment_method(pay_method_id int, method_name text)")
    run("CREATE TABLE IF NOT EXISTS payment_vendor_map(vendor_id int, pay_method_id int)")
    for n, name in enumerate(("hash_wallet", "payment_gateway", "hash_global_pass", "cafe_specific_pass", "pay_at_cafe"), 1):
        run("INSERT INTO payment_method(pay_method_id,method_name) VALUES(:n,:m)", n=n, m=name)
        run("INSERT INTO payment_vendor_map(vendor_id,pay_method_id) VALUES(1,:n)", n=n)
    run("CREATE TABLE IF NOT EXISTS cafe_payment_policies(vendor_id int, settings json)")
    run("CREATE TABLE IF NOT EXISTS desk_rate_cards(vendor_id int, game_id int, profile text, rates json, definition json, is_active boolean, archived boolean)")
    run("CREATE TABLE IF NOT EXISTS desk_pricing_settings(vendor_id int, game_id int, mode text)")
    for uid, name in ((6, "Ravi"), (7, "Meera")):
        fill("users", id=uid, fid=f"f{uid}", name=name, game_username=name.lower(), parent_type="user", platform="app")
    fill("hash_wallets", id=1, user_id=5, balance=1000)
    fill("extra_service_categories", id=1, vendor_id=1, name="Snacks", is_active=True)
    fill("extra_service_menus", id=1, category_id=1, name="Fries", price=100, is_active=True)
    env.db.session.commit()

    payments = {}

    class Client:
        def __init__(self, **_):
            self.payment = SimpleNamespace(fetch=lambda pid: dict(payments[pid]))
            self.order = SimpleNamespace(fetch=lambda oid: {"notes": {"user_id": "5"}})
    monkeypatch.setattr(booking_controller.razorpay, "Client", Client)

    def headers(user=5):
        now = int(datetime.now(timezone.utc).timestamp())
        token = jwt.encode({"uuid": str(user), "iat": now, "exp": now + 600}, "s" * 40, algorithm="HS256")
        return {"Authorization": f"Bearer {token}"}

    def post(path, body, user=5):
        env.db.session.rollback()
        r = env.client.post(path, json=body, headers=headers(user))
        env.db.session.rollback()
        return r

    def hold(slots, game=PS5, user=5, **extra):
        return post("/api/bookings", {"slot_id": slots, "game_id": game, "book_date": day.isoformat(),
                                      "is_pay_at_cafe": False, **extra}, user)

    def ids(response):
        assert response.status_code == 200, response.json
        return [b["booking_id"] for b in response.json["bookings"]]

    def paid(paise, pid="pay_1", **more):
        payments[pid] = {"id": pid, "status": "captured", "currency": "INR", "order_id": "order_" + pid, "amount": paise, **more}
        return pid

    def confirm(booking_ids, mode="payment_gateway", user=5, **extra):
        return post("/api/bookings/confirm", {"booking_id": booking_ids, "book_date": day.isoformat(), "payment_mode": mode,
                                              "extra_services": [], "use_pass": False, **extra}, user)

    def open_slots(game=PS5):
        env.db.session.rollback()
        slot_controller._slots_single_cache.clear()
        r = env.client.get(f"/api/getSlots/vendor/1/game/{game}/{day.strftime('%Y%m%d')}")
        assert r.status_code == 200, r.json
        return {s["slot_id"]: s for s in r.json["slots"]}

    def offer(price, start, end, first=day, last=day, game=PS5):
        fill("console_pricing_offers", vendor_id=1, available_game_id=game, default_price=100, offered_price=price,
             start_date=first, start_time=start, end_date=last, end_time=end, offer_name="Happy hour", is_active=True)
        env.db.session.commit()

    booking_controller._READ_MICROCACHE.clear()
    return SimpleNamespace(**vars(env), post=post, hold=hold, ids=ids, paid=paid, confirm=confirm, open_slots=open_slots, offer=offer,
                           headers=headers, day=day, bc=booking_controller, app=app,
                           left=lambda slot: env.one("SELECT available_slot FROM vendor_1_slot WHERE slot_id=:s AND date=:d", s=slot, d=day),
                           status=lambda b: env.one("SELECT status FROM bookings WHERE id=:b", b=b),
                           wallet=lambda: env.one("SELECT balance FROM hash_wallets WHERE user_id=5"))


def give_pass(shop, mode, **owned):
    shop.fill("cafe_passes", id=1, vendor_id=1, name="Pass", price=500, is_active=True, days_valid=30, pass_mode=mode,
              total_hours=10, hour_calculation_mode="actual_duration")
    today = datetime.now().date()
    shop.fill("user_passes", id=9, user_id=5, cafe_pass_id=1, is_active=True, pass_mode=mode,
              valid_from=today - timedelta(days=2), valid_to=today + timedelta(days=20), **owned)
    shop.db.session.commit()


def test_a_paid_booking_is_confirmed(shop):
    b = shop.ids(shop.hold([110, 111]))
    r = shop.confirm(b, payment_id=shop.paid(20000))
    assert r.status_code == 200, r.json
    assert r.json["confirmed_ids"] == b and r.json["amount_paid"] == 200 and shop.left(110) == 1


# --- passes and full vouchers -------------------------------------------------

def test_the_apps_pass_payload_books_with_a_date_pass(shop):
    give_pass(shop, "date_based")
    b = shop.ids(shop.hold([110]))
    r = shop.confirm(b, mode="none", payment_id=None, use_pass=True, user_pass_id="9")
    assert r.status_code == 200, r.json
    assert r.json["pass_used_type"] == "date_based" and r.json["amount_paid"] == 0


def test_the_apps_pass_payload_books_with_an_hour_pass(shop):
    give_pass(shop, "hour_based", pass_uid="HFG-1", total_hours=10, remaining_hours=10)
    b = shop.ids(shop.hold([110, 111]))
    r = shop.confirm(b, mode="none", payment_id=None, use_pass=True, user_pass_id="9")
    assert r.status_code == 200, r.json
    assert r.json["pass_used_type"] == "hour_based" and r.json["remaining_hours"] == 8


def test_someone_elses_hour_pass_is_refused(shop):
    give_pass(shop, "hour_based", pass_uid="HFG-1", total_hours=10, remaining_hours=10)
    b = shop.ids(shop.hold([110], user=6))
    r = shop.confirm(b, mode="none", user=6, use_pass=True, user_pass_id="9")
    assert r.status_code in (400, 404) and shop.status(b[0]) == "pending_verified"
    assert shop.one("SELECT remaining_hours FROM user_passes WHERE id=9") == 10


def test_no_payment_without_a_pass_is_refused(shop):
    b = shop.ids(shop.hold([110]))
    assert shop.confirm(b, mode="none").status_code == 400
    assert shop.status(b[0]) == "pending_verified"


def test_a_full_voucher_books_for_free_and_a_partial_one_does_not(shop):
    shop.fill("vouchers", id=1, code="FREE", user_id=5, discount_percentage=100, is_active=True)
    shop.fill("vouchers", id=2, code="TEN", user_id=5, discount_percentage=10, is_active=True)
    shop.db.session.commit()
    b = shop.ids(shop.hold([110, 111]))
    for code in ("TEN", "NOPE", None):
        assert shop.confirm(b, mode="voucher", payment_id="VOUCHER_1", voucher_code=code).status_code == 400, code
    assert {shop.status(i) for i in b} == {"pending_verified"}
    r = shop.confirm(b, mode="voucher", payment_id="VOUCHER_1", voucher_code="FREE")
    assert r.status_code == 200 and r.json["amount_paid"] == 0, r.json
    assert shop.one("SELECT is_active FROM vouchers WHERE id=1") is False
    assert shop.one("SELECT mode_of_payment FROM transactions LIMIT 1") == "free"


# --- squads -------------------------------------------------------------------

def test_a_squad_holds_and_pays_for_each_pc_once(shop):
    squad = {"enabled": True, "player_count": 2, "members": []}
    quote = shop.client.get("/api/bookings/pricing-estimate", query_string={
        "vendor_id": 1, "game_id": PC, "consoleType": "pc", "squadEnabled": "true", "playerCount": 2}).json["pricing_engine"]
    held = shop.hold([510, 510, 511, 511], game=PC, squad_details=squad)     # the app repeats a slot per PC
    b = shop.ids(held)
    assert len(b) == 2 and shop.left(510) == 2 and shop.left(511) == 2
    r = shop.confirm(b, payment_id=shop.paid(round(quote["estimated_final_amount"] * 2 * 100)), squad_details=squad)
    assert r.status_code == 200, r.json
    # The units held survive confirmation, so a cancel gives both PCs back.
    assert shop.one("SELECT squad_details->>'slot_units' FROM bookings WHERE id=:b", b=b[0]) == "2"


def test_a_squad_cannot_pay_for_fewer_pcs_than_it_holds(shop):
    squad = {"enabled": True, "player_count": 4, "members": []}
    b = shop.ids(shop.hold([510], game=PC, squad_details=squad))
    r = shop.confirm(b, payment_id=shop.paid(9000), squad_details={**squad, "player_count": 2})
    assert r.status_code == 400 and "smaller" in r.json["message"]


def test_cancelling_a_squad_payment_frees_every_slot(shop):
    slots = [510, 510, 511, 511]
    b = shop.ids(shop.hold(slots, game=PC, squad_details={"enabled": True, "player_count": 2, "members": []}))
    for booking_id, slot_id in zip(b, slots):        # how the app pairs them: the second booking gets slot 510
        shop.post("/api/release_slot", {"bookings": [{"slot_id": slot_id, "booking_id": booking_id, "book_date": "2026-01-01"}]})
    assert (shop.left(510), shop.left(511)) == (4, 4)


def test_release_ignores_a_slot_of_another_console_type(shop):
    b = shop.ids(shop.hold([110]))
    shop.post("/api/release_slot", {"bookings": [{"slot_id": 510, "booking_id": b[0], "book_date": shop.day.isoformat()}]})
    assert shop.status(b[0]) == "pending_verified"


def test_a_squad_voucher_costs_what_the_app_showed(shop):
    shop.fill("vouchers", id=2, code="TEN", user_id=5, discount_percentage=10, is_active=True); shop.db.session.commit()
    squad = {"enabled": True, "player_count": 3, "members": []}
    q = shop.client.get("/api/bookings/pricing-estimate", query_string={
        "vendor_id": 1, "game_id": PC, "consoleType": "pc", "squadEnabled": "true", "playerCount": 3}).json["pricing_engine"]
    assert q["squad_discount_amount"] > 0
    shown = q["slot_base_total"] - q["slot_base_total"] * 0.10 - q["squad_discount_amount"]
    b = shop.ids(shop.hold([510] * 3, game=PC, squad_details=squad))
    r = shop.confirm(b, payment_id=shop.paid(int(shown * 100)), squad_details=squad, voucher_code="TEN")
    assert r.status_code == 200, r.json


# --- holds and availability ---------------------------------------------------

def test_slot_listing_does_not_hand_out_a_held_console(shop):
    shop.ids(shop.hold([110])); shop.ids(shop.hold([110], user=6))
    assert shop.left(110) == 0
    assert shop.open_slots()[110]["available_slot"] == 0 and shop.left(110) == 0
    assert shop.hold([110], user=7).status_code == 400


def test_slot_listing_does_not_hand_out_a_requested_console(shop):
    b = shop.ids(shop.hold([110], is_pay_at_cafe=True))
    shop.run("UPDATE bookings SET created_at=now()-interval '3 hours' WHERE id=:b", b=b[0]); shop.db.session.commit()
    assert shop.open_slots()[110]["available_slot"] == 1 and shop.left(110) == 1


def test_an_abandoned_hold_is_still_healed(shop):
    b = shop.ids(shop.hold([110]))
    shop.run("UPDATE bookings SET created_at=now()-interval '1 hour' WHERE id=:b", b=b[0]); shop.db.session.commit()
    assert shop.open_slots()[110]["available_slot"] == 2


# --- retries ------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["payment_gateway", "wallet"])
def test_a_repeated_confirm_returns_the_booking_and_charges_once(shop, mode):
    b = shop.ids(shop.hold([110]))
    extra = {"payment_id": shop.paid(10000)} if mode == "payment_gateway" else {"payment_id": "WALLET_1"}
    first, again = shop.confirm(b, mode=mode, **extra), shop.confirm(b, mode=mode, **extra)
    assert (first.status_code, again.status_code) == (200, 200), again.json
    assert again.json["confirmed_ids"] == b and again.json["amount_paid"] == 100
    assert shop.one("SELECT count(*) FROM transactions WHERE booking_id=:b", b=b[0]) == 1
    assert shop.wallet() == (900 if mode == "wallet" else 1000)


def test_two_confirms_at_the_same_moment_book_once(shop):
    b = shop.ids(shop.hold([110]))
    pid = shop.paid(10000)
    body = {"booking_id": b, "book_date": shop.day.isoformat(), "payment_mode": "payment_gateway", "payment_id": pid}

    def send(_):
        return shop.app.test_client().post("/api/bookings/confirm", json=body, headers=shop.headers())
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(send, range(4)))
    assert [a.status_code for a in answers] == [200] * 4, [a.json for a in answers]
    assert sum(1 for a in answers if not a.json.get("already_confirmed")) == 1
    assert shop.one("SELECT count(*) FROM transactions WHERE booking_id=:b", b=b[0]) == 1


def test_a_second_payment_for_a_confirmed_booking_is_not_swallowed(shop):
    b = shop.ids(shop.hold([110]))
    assert shop.confirm(b, payment_id=shop.paid(10000)).status_code == 200
    assert shop.confirm(b, payment_id=shop.paid(10000, "pay_2")).status_code == 409
    other = shop.ids(shop.hold([111]))
    assert shop.confirm(other, payment_id="pay_1").status_code == 409


def test_a_repeated_hold_replaces_the_first(shop):
    first = shop.ids(shop.hold([110])); second = shop.ids(shop.hold([110]))
    assert shop.left(110) == 1 and shop.status(first[0]) == "verification_failed" and shop.status(second[0]) == "pending_verified"


def test_a_repeated_pay_at_cafe_request_returns_the_first(shop):
    first, again = shop.hold([110], is_pay_at_cafe=True), shop.hold([110], is_pay_at_cafe=True)
    assert again.status_code == 200 and shop.ids(again) == shop.ids(first) and shop.left(110) == 1
    twice = shop.ids(shop.hold([111, 111], is_pay_at_cafe=True))
    assert len(twice) == 1 and shop.left(111) == 1
    shop.run("UPDATE bookings SET created_at=now()-interval '1 hour'"); shop.db.session.commit()
    assert shop.hold([110], is_pay_at_cafe=True).json["error"] == "already_booked"


# --- payment finished after the hold ended ------------------------------------

def test_a_paid_booking_survives_an_expired_hold(shop):
    b = shop.ids(shop.hold([110]))
    shop.post("/api/release_slot", {"bookings": [{"slot_id": 110, "booking_id": b[0], "book_date": shop.day.isoformat()}]})
    assert shop.status(b[0]) == "verification_failed" and shop.left(110) == 2
    r = shop.confirm(b, payment_id=shop.paid(10000))
    assert r.status_code == 200, r.json
    assert shop.left(110) == 1


def test_an_expired_hold_whose_console_is_gone_stays_unbooked(shop):
    b = shop.ids(shop.hold([110]))
    shop.post("/api/release_slot", {"bookings": [{"slot_id": 110, "booking_id": b[0], "book_date": shop.day.isoformat()}]})
    shop.ids(shop.hold([110], user=6)); shop.ids(shop.hold([110], user=7))
    r = shop.confirm(b, payment_id=shop.paid(10000))
    assert r.status_code == 409 and shop.status(b[0]) == "verification_failed" and shop.left(110) == 0


def test_an_expired_hold_is_not_revived_without_a_payment(shop):
    b = shop.ids(shop.hold([110]))
    shop.post("/api/release_slot", {"bookings": [{"slot_id": 110, "booking_id": b[0], "book_date": shop.day.isoformat()}]})
    assert shop.confirm(b, mode="wallet").status_code == 409 and shop.wallet() == 1000


# --- the price the app shows --------------------------------------------------

def app_total(shop, slots, game=PS5):
    """Total on the app's summary screen for a solo booking."""
    engine = shop.client.get("/api/bookings/pricing-estimate", query_string={
        "vendor_id": 1, "game_id": game, "consoleType": "ps5", "squadEnabled": "false", "playerCount": 1}).json["pricing_engine"]
    if engine["slot_base_total"] > 0:
        return engine["slot_base_total"] * len(slots)
    listed = shop.open_slots(game)
    return sum(listed[s]["single_slot_price"] for s in slots)


def test_an_offer_at_play_time_is_what_the_app_shows_and_pays(shop):
    shop.offer(60, time(10), time(11))
    assert app_total(shop, [110, 111]) == 160
    b = shop.ids(shop.hold([110, 111]))
    r = shop.confirm(b, payment_id=shop.paid(16000))
    assert r.status_code == 200, r.json


def test_the_estimate_gives_the_exact_bill_for_named_slots(shop):
    shop.offer(60, time(10), time(11))
    ask = lambda **q: shop.client.get("/api/bookings/pricing-estimate", query_string={
        "vendor_id": 1, "game_id": PS5, "book_date": shop.day.isoformat(), **q})
    bill = ask(slot_ids="110,111").json["checkout"]
    assert bill["total"] == 160 and [s["price"] for s in bill["slot_prices"]] == [60, 100]
    assert ask(slot_ids="510").status_code == 400 and ask(slot_ids="x").status_code == 400
    assert "checkout" not in ask().json and ask().json["pricing_engine"]["slot_base_total"] == 100


def test_an_offer_running_now_is_not_quoted_for_tomorrow(shop):
    today = datetime.now().date()
    shop.offer(60, time(0), time(0, 1), first=today - timedelta(days=2), last=shop.day)
    # Covers everything up to tomorrow 00:01, so not tomorrow's 10:00 slot.
    assert app_total(shop, [110]) == 100


def test_paise_rounding_never_loses_a_paid_booking(shop):
    shop.fill("vouchers", id=1, code="TW", user_id=5, discount_percentage=20, is_active=True); shop.db.session.commit()
    slots = [110, 111, 112]
    b = shop.ids(shop.hold(slots))
    r = shop.confirm(b, payment_id=shop.paid(32000), voucher_code="TW", extra_services=[{"item_id": 1, "quantity": 1}])
    assert r.status_code == 200, r.json


def test_a_wrong_amount_is_still_refused(shop):
    b = shop.ids(shop.hold([110, 111]))
    for n, amount in enumerate((19000, 19990, 20010, 21000)):
        assert shop.confirm(b, payment_id=shop.paid(amount, f"pay_x{n}")).status_code == 400, amount
    assert shop.left(110) == 1


# --- my bookings --------------------------------------------------------------

def my_bookings(shop):
    shop.db.session.rollback()
    r = shop.client.get("/api/users/bookings", headers=shop.headers())
    return {b["booking_id"]: b for b in r.json}


def test_my_bookings_show_the_new_booking_with_its_code_and_food(shop):
    assert my_bookings(shop) == {}
    b = shop.ids(shop.hold([110]))
    assert my_bookings(shop)[b[0]]["status"] == "pending_verified"
    r = shop.confirm(b, payment_id=shop.paid(20000), extra_services=[{"item_id": 1, "quantity": 1}])
    assert r.status_code == 200, r.json
    row = my_bookings(shop)[b[0]]
    assert row["status"] == "confirmed" and len(row["access_code"]) == 6
    assert row["book_date"] == shop.day.isoformat()
    food = row["extra_services"][0]
    assert (food["name"], food["quantity"], food["price"], food["total_price"]) == ("Fries", 1, 100.0, 100.0)
    # The app reads these into Dart doubles: a bare 100 would crash its list.
    raw = shop.client.get("/api/users/bookings", headers=shop.headers()).get_data(as_text=True).replace(" ", "")
    assert '"price":100.0' in raw and '"total_price":100.0' in raw
    assert row["slot"]["location"] == ""                      # null would show as "Mumbai"
    shop.run("""CREATE TABLE physical_address(id serial, parent_id int, parent_type text, "addressLine1" text, "addressLine2" text,
        state text, pincode text, is_active boolean)""")
    shop.run("INSERT INTO physical_address VALUES(1,1,'vendor','12 Link Road','','Karnataka','560001',true)"); shop.db.session.commit()
    shop.bc._READ_MICROCACHE.clear()
    row, = shop.client.get("/api/users/bookings", headers=shop.headers()).json
    assert row["slot"]["location"] == "12 Link Road, Karnataka, 560001"
    # The app casts cafe_name to a map; a string would crash its booking list.
    assert row["slot"]["gaming_type_id"]["cafe_name"]["cafe_name"] == "Cafe 1"


# --- paid but not booked ------------------------------------------------------

@pytest.fixture
def alerts(shop, monkeypatch):
    from services import mail_service, payment_alerts
    jobs, mails = {}, []

    def enqueue_in(delay, func, *args, job_id=None, **_):
        if func in (payment_alerts.alert_if_not_booked, payment_alerts.alert_if_food_not_added):
            jobs[job_id] = lambda: func(*args)
    monkeypatch.setitem(shop.app.extensions, "scheduler", SimpleNamespace(enqueue_in=enqueue_in))
    monkeypatch.setattr(mail_service, "send_email", lambda subject, to, body, html_fragment=None: mails.append((subject, to, html_fragment)))
    monkeypatch.setenv("PAYMENT_ALERT_EMAIL", "ops@example.test")
    return SimpleNamespace(jobs=jobs, mails=mails)


def test_support_hears_about_a_payment_without_a_booking(shop, alerts):
    b = shop.ids(shop.hold([110]))
    pid = shop.paid(5000)                                     # wrong amount: refused
    assert shop.confirm(b, payment_id=pid).status_code == 400
    assert shop.confirm(b, payment_id=pid).status_code == 400
    assert len(alerts.jobs) == 1 and not alerts.mails         # one check, however often the app tries
    alerts.jobs["paid-not-booked-pay_1"]()
    (subject, to, page), = alerts.mails
    assert "pay_1" in subject and to == ["ops@example.test"]
    for part in ("\u20b950.00", "Asha Rao", "9876543210", f"Booking #{b[0]}", "Cafe 1", "10:00-11:00"):
        assert part in page, part


def test_a_payment_that_was_never_confirmed_is_reported_from_its_capture(shop, alerts):
    b = shop.ids(shop.hold([110]))
    pid = shop.paid(10000)
    shop.app.config["RAZORPAY_KEY_SECRET"] = "secret"
    sign = hmac.new(b"secret", f"order_{pid}|{pid}".encode(), hashlib.sha256).hexdigest()
    r = shop.post("/api/capture_payment", {"razorpay_payment_id": pid, "razorpay_order_id": f"order_{pid}",
                                           "razorpay_signature": sign, "booking_id": b[0]})
    assert r.status_code == 200, r.json
    alerts.jobs["paid-not-booked-pay_1"]()
    assert len(alerts.mails) == 1


def test_no_alert_for_a_booked_or_refunded_payment(shop, alerts):
    b = shop.ids(shop.hold([110]))
    assert shop.confirm(b, payment_id=shop.paid(10000)).status_code == 200
    b = shop.ids(shop.hold([111]))
    assert shop.confirm(b, payment_id=shop.paid(5000, "pay_2", amount_refunded=5000)).status_code == 400
    assert len(alerts.jobs) == 2
    for job in alerts.jobs.values():
        job()
    assert alerts.mails == []


def test_a_broken_queue_does_not_stop_a_paid_booking(shop, monkeypatch):
    b = shop.ids(shop.hold([110]))

    def down(*a, **k):
        raise ConnectionError("redis")
    monkeypatch.setitem(shop.app.extensions, "scheduler", SimpleNamespace(enqueue_in=down))
    assert shop.confirm(b, payment_id=shop.paid(10000)).status_code == 200


# --- food for a booking the gamer already has ---------------------------------

@pytest.fixture
def food(shop, monkeypatch):
    """The app's own requests: BookingFoodOrderService._collectMealPayment and addMealsToBooking."""
    from services import gamer_food_orders
    orders = {}

    def open_order(url, headers=None, json=None, timeout=None):
        order = {**json, "id": f"order_f{len(orders) + 1}", "payments": []}
        orders[order["id"]] = order
        return SimpleNamespace(ok=True, status_code=200, json=lambda: {k: v for k, v in order.items() if k != "payments"})
    monkeypatch.setattr(shop.bc.requests, "post", open_order)
    gateway = SimpleNamespace(order=SimpleNamespace(payments=lambda oid: {"items": orders[oid]["payments"]}, fetch=lambda oid: orders[oid]),
                              payment=SimpleNamespace(fetch=lambda pid: next(p for o in orders.values() for p in o["payments"] if p["id"] == pid)))
    monkeypatch.setattr(gamer_food_orders.razorpay, "Client", lambda **_: gateway)
    from services import mail_service
    monkeypatch.setattr(mail_service, "meals_added_mail", lambda **_: None)
    shop.app.config["RAZORPAY_KEY_SECRET"] = "secret"

    def order(booking, paise=10000, user=5, **extra):
        return shop.post("/api/create_order", {"amount": paise, "currency": "INR", "receipt": f"meal_{booking}_1793683967098", **extra}, user)

    def pay(order_id, **more):
        orders[order_id]["payments"].append({"id": "pay_" + order_id, "order_id": order_id, "status": "captured", "currency": "INR",
                                             "amount": orders[order_id]["amount"], **more})

    def add(booking, qty=1, user=5, mode="upi", later=False):
        return shop.post(f"/api/booking/{booking}/add-meals", {"meals": [{"menu_item_id": 1, "quantity": qty}],
                                                               "settle_on_release": later, "mode_of_payment": "pending" if later else mode}, user)

    def capture(order_id):
        sign = hmac.new(b"secret", f"{order_id}|pay_{order_id}".encode(), hashlib.sha256).hexdigest()
        return shop.post("/api/capture_payment", {"razorpay_payment_id": f"pay_{order_id}", "razorpay_order_id": order_id,
                                                  "razorpay_signature": sign})
    bill = lambda: shop.db.session.execute(text("""SELECT mode_of_payment, payment_use_case, settlement_status, source_channel, amount,
        reference_id FROM transactions WHERE booking_type='additional_meals'""")).all()
    return SimpleNamespace(orders=orders, order=order, pay=pay, add=add, capture=capture, bill=bill)


@pytest.mark.parametrize("mode", ["upi", "card", "credit"])
def test_food_paid_in_the_app_is_added_once_as_an_online_payment(shop, food, mode):
    b = shop.book(10)
    r = food.order(b)
    assert r.status_code == 200, r.json
    assert r.json["notes"]["purpose"] == "booking_meal" and r.json["notes"]["booking_id"] == str(b)
    food.pay(r.json["id"])
    assert food.capture(r.json["id"]).status_code == 200
    r = food.add(b, mode=mode)
    assert r.status_code == 200, r.json
    assert food.bill() == [("payment_gateway", "payment_gateway", "completed", "app", 100.0, "pay_order_f1")]
    # The same payment does not buy a second plate.
    r = food.add(b, mode=mode)
    assert r.status_code == 409 and r.json["code"] == "food_payment_not_found" and len(food.bill()) == 1


def test_food_paid_in_the_app_is_added_when_its_capture_call_was_lost(shop, food):
    b = shop.book(10)
    food.pay(food.order(b).json["id"])
    assert food.add(b).status_code == 200


def test_food_is_not_added_unpaid_or_underpaid(shop, food):
    b = shop.book(10)
    oid = food.order(b).json["id"]
    assert food.add(b).status_code == 409                       # opened, not paid
    food.pay(oid, status="failed")
    assert food.add(b).status_code == 409
    food.pay(oid)
    assert food.add(b, qty=2).status_code == 409                # paid for one, asks for two
    assert not food.bill() and shop.one("SELECT count(*) FROM booking_extra_services") == 0


def test_a_food_payment_cannot_pay_for_a_booking(shop, food, monkeypatch):
    b = shop.book(10)
    oid = food.order(b).json["id"]
    food.pay(oid)
    held = shop.ids(shop.hold([111]))
    assert shop.confirm(held, payment_id=f"pay_{oid}").status_code == 400
    assert shop.status(held[0]) == "pending_verified"


def test_a_food_order_needs_the_gamers_own_open_booking(shop, food):
    b, gone, held = shop.book(10), shop.book(11, status="cancelled"), shop.ids(shop.hold([112]))[0]
    past = shop.book(9, day=shop.tomorrow - timedelta(days=2))
    for booking, user, status, code in ((b, 6, 403, "not_your_booking"), (gone, 5, 409, "booking_over"),
                                        (held, 5, 409, "booking_not_confirmed"), (past, 5, 409, "booking_over")):
        for r in (food.order(booking, user=user), food.add(booking, user=user), food.add(booking, user=user, later=True)):
            assert (r.status_code, r.json["code"]) == (status, code), (booking, r.json)
    assert not food.orders and not food.bill()


def test_food_in_a_running_session_goes_on_the_bill(shop, food):
    b = shop.book(9, day=shop.tomorrow - timedelta(days=2), status="checked_in", desk="current")
    r = food.add(b, later=True)
    assert r.status_code == 200, r.json
    assert food.bill() == [("pending", "pay_at_cafe", "pending", "app", 100.0, None)]
    assert shop.one("SELECT app_fee_amount FROM transactions WHERE booking_type='additional_meals'") == 0
    assert r.json["payment_status"]["amount_due"] == 100


def test_a_cafe_can_switch_app_food_orders_off_and_staff_still_bill_food(shop, food):
    b = shop.book(10)
    shop.run("INSERT INTO cafe_payment_policies VALUES(1, '{\"food_ordering\": false, \"food_collection\": \"cafe\"}')")
    shop.db.session.commit()
    for r in (food.order(b), food.add(b, later=True)):
        assert r.status_code == 403 and r.json["code"] == "food_ordering_off", r.json
    now = int(datetime.now(timezone.utc).timestamp())
    staff = jwt.encode({"staff": {"id": 1, "name": "Desk"}, "vendor_id": 1, "iat": now, "exp": now + 600}, "s" * 40, algorithm="HS256")
    for headers in ({"Authorization": f"Bearer {staff}"}, {}):
        r = shop.client.post(f"/api/booking/{b}/add-meals", headers=headers,
                             json={"meals": [{"menu_item_id": 1, "quantity": 1}], "settle_on_release": False, "mode_of_payment": "upi"})
        assert r.status_code == 200, r.json
    shop.db.session.rollback()
    assert [(t[0], t[3]) for t in food.bill()] == [("upi", "dashboard")] * 2


def test_an_expired_gamer_token_cannot_order_as_nobody(shop, food):
    b = shop.book(10)
    old = jwt.encode({"uuid": "6", "iat": 1, "exp": 2}, "s" * 40, algorithm="HS256")
    r = shop.client.post(f"/api/booking/{b}/add-meals", headers={"Authorization": f"Bearer {old}"},
                         json={"meals": [{"menu_item_id": 1, "quantity": 1}]})
    assert r.status_code == 401 and not food.bill()


def test_support_hears_about_paid_food_that_was_not_added(shop, food, alerts):
    b = shop.book(10)
    unpaid, lost, added = (food.order(b).json["id"] for _ in range(3))
    food.pay(lost)
    alerts.jobs[f"paid-no-food-{unpaid}"]()
    assert not alerts.mails
    alerts.jobs[f"paid-no-food-{lost}"]()
    (subject, _, page), = alerts.mails
    assert f"pay_{lost}" in subject and "food" in page and f"Booking #{b}" in page and "\u20b9100.00" in page
    food.pay(added)
    assert food.add(b).status_code == 200
    alerts.jobs[f"paid-no-food-{added}"]()
    assert len(alerts.mails) == 1


def test_my_bookings_keeps_the_day_of_play_after_food_was_added_today(shop, food):
    b = shop.book(10)
    assert shop.client.get("/api/users/bookings", headers=shop.headers()).json[0]["extra_services"] == []
    assert food.add(b, later=True).status_code == 200
    # Seen at once, not when the list's cache runs out.
    assert [x["name"] for x in shop.client.get("/api/users/bookings", headers=shop.headers()).json[0]["extra_services"]] == ["Fries"]
    shop.bc._READ_MICROCACHE.clear()
    shop.run("UPDATE transactions SET created_at='2020-01-01' WHERE booking_type='booking'"); shop.db.session.commit()
    row, = shop.client.get("/api/users/bookings", headers=shop.headers()).json
    assert row["book_date"] == shop.day.isoformat()


def test_the_consoles_list_uses_the_cafes_day(shop, monkeypatch):
    from controllers import game_controller

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):                                  # Monday 20:00 in UTC, Tuesday 01:30 at the cafe
            return datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc).astimezone(tz) if tz else datetime(2026, 12, 21, 20, 0)
    monkeypatch.setattr(game_controller, "datetime", Clock)
    for day, is_open in (("mon", False), ("tue", True)):
        shop.fill("opening_days", id=1 if is_open else 2, vendor_id=1, day=day, is_open=is_open)
    shop.db.session.commit()
    game_controller._GAMES_BY_VENDOR_CACHE.clear()
    consoles = shop.client.get("/api/games/vendor/1").json
    assert "'shop_open': True" in str(consoles) and "'shop_open': False" not in str(consoles)
