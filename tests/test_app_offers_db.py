"""App offers: the Hash app and website pay less, desk and kiosk pay the normal price (DESK_TEST_URI)."""
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import jwt
import pytest

from test_admin_bookings_db import env  # noqa: F401  (fixture)
from test_app_checkout_db import PC, PS5, app_total, shop  # noqa: F401  (fixture)

SQL = (Path(__file__).resolve().parents[1] / "sql/20261226_app_booking_offers.sql").read_text()
DESK, WEB = {"X-Client-Source": "dashboard"}, {"X-Client-Source": "app", "X-HFG-Channel": "web"}


@pytest.fixture
def cafe(shop):
    shop.run(SQL); shop.run(SQL); shop.db.session.commit()
    now = datetime.now(shop.bc.IST).replace(tzinfo=None)

    def app_offer(percent=30, starts=now - timedelta(hours=1), ends=datetime.combine(shop.day, time(12))):
        shop.fill("app_booking_offers", vendor_id=1, name="App 30", percent_off=percent, starts_at=starts, ends_at=ends)
        shop.db.session.commit()

    def prices(headers=None, game=PS5):
        shop.db.session.rollback()
        day = shop.day.strftime("%Y%m%d")
        one = shop.client.get(f"/api/getSlots/vendor/1/game/{game}/{day}", headers=headers).json; assert "slots" in one, one; one = one["slots"]
        batch = shop.client.post("/api/getSlotsBatch/vendor/1", headers=headers, json={"game_ids": [game], "dates": [day]}).json[day]
        listed = {s["slot_id"]: s["single_slot_price"] for s in one}
        assert listed == {s["slot_id"]: s["single_slot_price"] for s in batch}
        return listed

    def owner(vendor=1):
        now = int(datetime.now(timezone.utc).timestamp())
        token = jwt.encode({"sub": {"id": vendor, "type": "vendor"}, "iat": now, "exp": now + 600}, "s" * 40, algorithm="HS256")
        return {"Authorization": f"Bearer {token}", **DESK}

    shop.app_offer, shop.prices, shop.owner = app_offer, prices, owner
    return shop


def rate_card(cafe, amount=120):
    cafe.run("""INSERT INTO desk_rate_cards(vendor_id,game_id,profile,definition,is_active,archived) VALUES(1,10,'room',CAST(:d AS json),true,false)""",
             d='{"name":"Room","game_variant":"","controllers_included":true,"rules":[{"amount":"%s","per_player":true,"max_minutes":null,'
               '"max_players":4,"min_minutes":1,"min_players":1,"unit_minutes":60}]}' % amount)
    cafe.run("INSERT INTO desk_pricing_settings(vendor_id,game_id,mode) VALUES(1,10,'variants')")
    cafe.db.session.commit()


def test_only_the_app_and_the_website_see_the_lower_price(cafe):
    cafe.app_offer()
    for hash_channel in (None, WEB):
        assert cafe.prices(hash_channel)[111] == 70 and cafe.prices(hash_channel, game=PC)[511] == 35
    for other in (DESK, {"X-Client-Source": "kiosk"}, {**DESK, "X-HFG-Channel": "web"}, {"Origin": "https://example.test"}):
        assert set(cafe.prices(other).values()) == {100}


def test_the_offer_ends_at_noon_of_play_time(cafe):
    cafe.app_offer()
    listed = cafe.prices()
    assert listed[111] == 70 and listed[112] == 100   # 11:00-12:00 is in, 12:00-13:00 is not


def test_app_checkout_pays_what_it_shows_across_the_end(cafe):
    cafe.app_offer()
    assert app_total(cafe, [111, 112]) == 170
    b = cafe.ids(cafe.hold([111, 112]))
    r = cafe.confirm(b, payment_id=cafe.paid(17000))
    assert r.status_code == 200 and r.json["amount_paid"] == 170, r.json


def test_wallet_is_charged_the_offer_price(cafe):
    cafe.app_offer()
    assert cafe.confirm(cafe.ids(cafe.hold([110])), mode="wallet").status_code == 200 and cafe.wallet() == 930


def test_exact_bill_for_the_newer_app(cafe):
    cafe.app_offer()
    ask = lambda headers=None: cafe.client.get("/api/bookings/pricing-estimate", headers=headers, query_string={
        "vendor_id": 1, "game_id": PS5, "book_date": cafe.day.isoformat(), "slot_ids": "111,112"}).json["checkout"]["total"]
    assert ask() == 170 and ask(DESK) == 200


def test_rate_card_devices_get_the_app_offer(cafe):
    rate_card(cafe)
    cafe.app_offer()
    assert cafe.prices()[110] == 84 and cafe.prices(DESK)[110] == 120
    r = cafe.confirm(cafe.ids(cafe.hold([110])), payment_id=cafe.paid(8400))
    assert r.status_code == 200, r.json


def test_it_does_not_add_up_with_a_normal_offer(cafe):
    cafe.offer(80, time(10), time(12))
    cafe.app_offer()
    assert cafe.prices()[110] == 70 and cafe.prices(DESK)[110] == 80


@pytest.mark.parametrize("slot", [510, 512])
def test_a_squad_on_the_released_app_is_booked_at_the_price_it_was_quoted(cafe, slot):
    # It asks without a day, so it is quoted the price running now even for a slot after the offer.
    cafe.app_offer()
    squad = {"enabled": True, "player_count": 2, "members": []}
    quote = cafe.client.get("/api/bookings/pricing-estimate", query_string={
        "vendor_id": 1, "game_id": PC, "consoleType": "pc", "squadEnabled": "true", "playerCount": 2}).json["pricing_engine"]
    assert quote["slot_base_total"] == 70
    b = cafe.ids(cafe.hold([slot, slot], game=PC, squad_details=squad))
    r = cafe.confirm(b, payment_id=cafe.paid(round(quote["estimated_final_amount"] * 100)), squad_details=squad)
    assert r.status_code == 200, r.json


def test_a_solo_payment_cannot_take_the_offer_outside_its_time(cafe):
    cafe.app_offer()
    assert cafe.confirm(cafe.ids(cafe.hold([112])), payment_id=cafe.paid(7000)).status_code == 400


@pytest.mark.parametrize("squad", [{}, {"squad_details": {"enabled": True, "player_count": 3, "members": []}}])
def test_the_website_pays_what_it_quotes(cafe, squad):
    cafe.app_offer()
    day = cafe.day.isoformat()
    send = lambda path, body, who=WEB: cafe.client.post(path, json={**body, **squad}, headers={**cafe.headers(), **who})
    ask = {"vendor_id": 1, "game_id": PC, "book_date": day, "slot_id": [511, 512]}
    quote = lambda who: send("/api/bookings/pricing-preview", ask, who).json["pricing_engine"]
    assert quote(WEB)["slot_base_total"] == (35 + 50) * (3 if squad else 1)     # the offer ends between the two slots
    assert quote(DESK)["slot_base_total"] == 100 * (3 if squad else 1)
    b = cafe.ids(send("/api/bookings", {"slot_id": [511, 512], "game_id": PC, "book_date": day, "is_pay_at_cafe": False}))
    total = quote(WEB)["final_amount"]
    confirm = lambda pid: send("/api/bookings/confirm", {"booking_id": b, "book_date": day, "payment_mode": "payment_gateway", "payment_id": pid})
    assert confirm(cafe.paid(round(total * 100) - 500, "low")).status_code == 400
    r = confirm(cafe.paid(round(total * 100), "exact"))
    assert r.status_code == 200 and r.json["amount_paid"] == total, r.json


def test_website_wallet_and_pay_at_cafe_get_the_offer(cafe):
    cafe.app_offer()
    day = cafe.day.isoformat()
    send = lambda path, body: cafe.client.post(path, json=body, headers={**cafe.headers(), **WEB})
    hold = lambda slot, at_cafe: cafe.ids(send("/api/bookings", {
        "slot_id": [slot], "game_id": PS5, "book_date": day, "is_pay_at_cafe": at_cafe}))
    paid = send("/api/bookings/confirm", {"booking_id": hold(110, False), "book_date": day, "payment_mode": "wallet", "payment_id": "WALLET_1"})
    assert paid.status_code == 200 and cafe.wallet() == 930, paid.json
    b = hold(111, True)
    r = cafe.client.post("/api/pay-at-cafe/accept", json={"booking_id": b[0], "vendor_id": 1}, headers=cafe.owner())
    assert r.status_code == 200 and cafe.one("SELECT amount FROM transactions WHERE booking_id=:b", b=b[0]) == 70


def test_ending_the_offer_does_not_break_a_checkout_in_progress(cafe):
    cafe.app_offer()
    b = cafe.ids(cafe.hold([110]))
    offer = cafe.client.get("/api/vendor/1/app-offers", headers=cafe.owner()).json["offers"][0]
    assert cafe.client.delete(f"/api/vendor/1/app-offers/{offer['id']}", headers=cafe.owner()).status_code == 200
    assert cafe.prices()[110] == 100
    assert cafe.confirm(b, payment_id=cafe.paid(7000)).status_code == 200


def test_pay_at_cafe_from_the_app_keeps_the_offer_when_accepted(cafe):
    cafe.app_offer()
    b = cafe.ids(cafe.hold([110], is_pay_at_cafe=True))
    pending = cafe.client.get("/api/pay-at-cafe/pending/1?refresh=1", headers=cafe.owner()).json
    assert "70" in str(pending) , pending
    r = cafe.client.post("/api/pay-at-cafe/accept", json={"booking_id": b[0], "vendor_id": 1}, headers=cafe.owner())
    assert r.status_code == 200, r.json
    assert cafe.one("SELECT amount FROM transactions WHERE booking_id=:b", b=b[0]) == 70


def test_prices_work_before_the_migration(shop, monkeypatch):
    from services import app_offers
    monkeypatch.setattr(app_offers, "_table_ready", False)
    assert set(s["single_slot_price"] for s in shop.open_slots().values()) == {100}
    assert shop.confirm(shop.ids(shop.hold([110])), payment_id=shop.paid(10000)).status_code == 200


def test_the_owner_creates_and_ends_an_offer(cafe):
    url, body = "/api/vendor/1/app-offers", {"name": "New Year", "percent_off": 30,
        "starts_at": f"{cafe.day}T00:00", "ends_at": f"{cafe.day}T12:00"}
    post = lambda who=None, **more: cafe.client.post(url, json={**body, **more}, headers=who or cafe.owner())
    assert post(cafe.owner(2)).status_code == 403 and post(DESK).status_code == 401
    for bad in ({"percent_off": 0}, {"percent_off": 95}, {"percent_off": True}, {"name": " "}, {"ends_at": body["starts_at"]},
                {"starts_at": "x"}, {"starts_at": "2020-01-01T00:00", "ends_at": "2020-01-02T00:00"}):
        assert post(**bad).status_code == 400, bad
    made = post()
    assert made.status_code == 201 and made.json["offer"]["status"] == "scheduled"
    assert post(name="Again").status_code == 400                       # overlapping
    listed = cafe.client.get(url, headers=cafe.owner()).json
    assert [o["name"] for o in listed["offers"]] == ["New Year"]
    assert {d["device"]: d["price"] for d in listed["devices"]} == {"PS5": 100, "PC": 50}
    end = lambda vendor: cafe.client.delete(f"/api/vendor/{vendor}/app-offers/{made.json['offer']['id']}", headers=cafe.owner(vendor))
    assert end(2).status_code == 404 and end(1).status_code == 200 and end(1).status_code == 404
    assert cafe.client.get(url, headers=cafe.owner()).json["offers"] == []


def test_the_website_can_read_only_the_running_offer(cafe):
    live = lambda: cafe.client.get("/api/vendor/1/app-offers/live", headers=WEB).json   # no sign-in
    now = datetime.now(cafe.bc.IST).replace(tzinfo=None)
    assert live() == {"offer": None}
    cafe.app_offer(starts=now + timedelta(days=5), ends=now + timedelta(days=6))
    assert live() == {"offer": None}
    ends = datetime.combine(cafe.day, time(12))
    cafe.app_offer(ends=ends)
    assert live() == {"offer": {"name": "App 30", "percent_off": 30, "ends_at": ends.isoformat(timespec="minutes"), "prices": [
        {"game_id": PS5, "price": 100, "offer_price": 70}, {"game_id": PC, "price": 50, "offer_price": 35}]}}
    cafe.run("UPDATE app_booking_offers SET ended_at=now()"); cafe.db.session.commit()
    assert live() == {"offer": None}
