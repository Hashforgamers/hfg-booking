"""Super admin > Offers: Hash's runs across cafes and gamer vouchers (DESK_TEST_URI)."""
from datetime import datetime, time, timedelta
from pathlib import Path

import pytest

from test_admin_bookings_db import H, env  # noqa: F401  (fixture)
from test_app_checkout_db import app_total, shop  # noqa: F401  (fixture)

SQL = (Path(__file__).resolve().parents[1] / "sql/20261226_app_booking_offers.sql").read_text()
OFFERS, VOUCHERS = "/api/admin/app-offers", "/api/admin/vouchers"


@pytest.fixture
def desk(shop):
    shop.run(SQL)
    shop.run("UPDATE vendors SET display_name='Two Arena' WHERE id=2")
    shop.db.session.commit()
    now = datetime.now(shop.bc.IST).replace(tzinfo=None)
    window = {"starts_at": (now - timedelta(minutes=5)).isoformat(), "ends_at": datetime.combine(shop.day, time(12)).isoformat()}

    def call(method, path, body=None, headers=H):
        shop.db.session.rollback()
        response = shop.client.open(path, method=method, json=body, headers=headers)
        shop.db.session.rollback()
        return response

    shop.call = call
    shop.offer = lambda vendors, **more: call("POST", OFFERS, {"vendor_ids": vendors, "name": "Hash week", "percent_off": 30,
                                                              "actor": "Asha", **window, **more})
    return shop


def test_needs_the_admin_key(desk):
    for method, path in (("GET", OFFERS), ("POST", OFFERS), ("POST", OFFERS + "/1/end"), ("GET", VOUCHERS), ("POST", VOUCHERS),
                         ("GET", VOUCHERS + "/gamers"), ("POST", VOUCHERS + "/1/cancel")):
        assert desk.call(method, path, {} if method == "POST" else None, headers={}).status_code == 401


def test_a_run_lowers_the_app_price_at_every_cafe_and_ends_everywhere(desk):
    assert desk.call("GET", OFFERS).json["runs"] == []
    made = desk.offer([1, 2])
    assert made.status_code == 201 and made.json["created"] == 2 and made.json["skipped"] == [], made.json
    seen = desk.call("GET", OFFERS).json
    assert [c["cafe_name"] for c in seen["cafes"]] == ["Cafe 1", "Two Arena"]
    run = seen["runs"][0]
    assert run["status"] == "running" and run["created_by"] == "Asha" and len(run["cafes"]) == 2 and seen["cafe_offers"] == []
    assert app_total(desk, [111]) == 70
    assert desk.run("SELECT count(*) FROM cafe_activity_audit WHERE action='hash_admin.app_offer_created'").scalar() == 2
    one = desk.call("POST", f"{OFFERS}/{run['id']}/end", {"vendor_id": 2})
    assert one.json["ended"] == 1
    assert desk.call("POST", f"{OFFERS}/{run['id']}/end", {}).json["ended"] == 1
    assert desk.call("POST", f"{OFFERS}/{run['id']}/end", {}).status_code == 409
    assert desk.call("GET", OFFERS).json["runs"][0]["status"] == "ended"
    assert app_total(desk, [111]) == 100


def test_cafes_with_their_own_offer_are_skipped_and_reported(desk):
    desk.fill("app_booking_offers", vendor_id=1, name="Own", percent_off=10, starts_at=datetime.now() - timedelta(days=1),
              ends_at=datetime.now() + timedelta(days=9))
    desk.db.session.commit()
    made = desk.offer([1, 2, 99]).json
    assert made["created"] == 1 and {s["vendor_id"] for s in made["skipped"]} == {1, 99}
    assert [o["name"] for o in desk.call("GET", OFFERS).json["cafe_offers"]] == ["Own"]
    again = desk.offer([1])
    assert again.status_code == 409 and "already covers" in again.json["message"]
    assert len(desk.call("GET", OFFERS).json["runs"]) == 1  # the refused run left nothing behind


def test_bad_offers_are_refused(desk):
    for bad in ({"percent_off": 0}, {"percent_off": 95}, {"name": " "}, {"ends_at": "2020-01-01T00:00"}, {"vendor_ids": []},
                {"vendor_ids": ["1"]}, {"vendor_ids": [True]}):
        assert desk.offer([1], **bad).status_code == 400, bad


def test_a_voucher_reaches_one_gamer_and_can_be_cancelled(desk):
    gamers = desk.call("GET", VOUCHERS + "/gamers?search=98765").json["gamers"]
    assert [g["user_id"] for g in gamers] == [5] and desk.call("GET", VOUCHERS + "/gamers?search=a").json["gamers"] == []
    give = lambda **more: desk.call("POST", VOUCHERS, {"user_ids": [5, 6], "discount_percentage": 20, "reason": "Late start", "actor": "Asha", **more})
    for bad in ({"discount_percentage": 101}, {"reason": ""}, {"user_ids": [404]}, {"user_ids": []}):
        assert give(**bad).status_code == 400
    given = give().json["vouchers"]
    assert len({v["code"] for v in given}) == 2 and all(len(v["code"]) <= 20 for v in given)
    listed = desk.call("GET", VOUCHERS + "?state=hash").json
    assert listed["total"] == 2 and listed["vouchers"][0]["source"] == "hash" and listed["vouchers"][0]["state"] == "active"
    mine = next(v for v in given if v["user_id"] == 5)
    booking = desk.ids(desk.hold([111]))
    paid = desk.confirm(booking, payment_id=desk.paid(8000), voucher_code=mine["code"])
    assert paid.status_code == 200 and paid.json["amount_paid"] == 80, paid.json
    assert desk.call("POST", f"{VOUCHERS}/{mine['id']}/cancel", {}).status_code == 409   # used
    other = next(v for v in given if v["user_id"] == 6)
    assert desk.call("POST", f"{VOUCHERS}/{other['id']}/cancel", {}).status_code == 200
    states = {v["user_id"]: v["state"] for v in desk.call("GET", VOUCHERS).json["vouchers"]}
    assert states == {5: "used", 6: "cancelled"}


def test_a_referral_voucher_cannot_be_cancelled(desk):
    desk.fill("vouchers", id=900, code="REF1", user_id=5, discount_percentage=100, is_active=True)
    desk.db.session.commit()
    assert desk.call("GET", VOUCHERS + "?search=ref").json["vouchers"][0]["source"] == "referral"
    assert desk.call("POST", VOUCHERS + "/900/cancel", {}).status_code == 409
