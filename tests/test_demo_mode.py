"""Public demo: demo cafes are hidden from the Hash app and read-only for demo tokens."""
import os

import jwt
import pytest
from flask import Flask, jsonify

os.environ.setdefault("DEMO_VENDOR_IDS", "41,98")

from utils.demo_mode import install_demo_guard, install_public_hide  # noqa: E402


def bearer(**claims):
    return {"Authorization": "Bearer " + jwt.encode(claims, "k" * 32, algorithm="HS256")}


@pytest.fixture
def client():
    app = Flask(__name__)

    @app.get("/api/getSlots/vendor/<int:vendor_id>/game/<int:game_id>/<date>")
    def slots(vendor_id, game_id, date):
        return jsonify(vendor_id=vendor_id)

    @app.post("/api/getSlotsBatch/vendor/<int:vendor_id>")
    def batch(vendor_id):
        return jsonify(vendor_id=vendor_id)

    @app.post("/api/bookings")
    def book():
        return jsonify(ok=True)

    @app.post("/api/vendor/<int:vendor_id>/desk/booking")
    def desk(vendor_id):
        return jsonify(ok=True)

    install_public_hide(app, (r"^/api/getSlots/vendor/\d+", r"^/api/getSlotsBatch/vendor/\d+", r"^/api/bookings$"))
    install_demo_guard(app)
    return app.test_client()


def test_gamers_cannot_see_or_book_demo_cafes(client):
    assert client.get("/api/getSlots/vendor/41/game/1/20261219").status_code == 404
    assert client.get("/api/getSlots/vendor/7/game/1/20261219").status_code == 200
    gamer = bearer(sub="firebase-uid")
    assert client.get("/api/getSlots/vendor/98/game/1/20261219", headers=gamer).status_code == 404
    assert client.post("/api/bookings", json={"vendor_id": 41}, headers=gamer).status_code == 404
    assert client.post("/api/bookings", json={"vendor_id": 7}, headers=gamer).status_code == 200


def test_demo_dashboard_reads_slots_but_cannot_book(client):
    demo = bearer(sub={"id": 41, "type": "vendor"}, demo=True, scope="demo_read")
    assert client.get("/api/getSlots/vendor/41/game/1/20261219", headers=demo).status_code == 200
    assert client.post("/api/getSlotsBatch/vendor/41", json={}, headers=demo).status_code == 200
    blocked = client.post("/api/vendor/41/desk/booking", json={}, headers=demo)
    assert blocked.status_code == 403 and blocked.json["demo"] is True


def test_real_owner_still_works_on_demo_cafe(client):
    owner = bearer(sub={"id": 41, "type": "vendor"})
    assert client.get("/api/getSlots/vendor/41/game/1/20261219", headers=owner).status_code == 200
    assert client.post("/api/vendor/41/desk/booking", json={}, headers=owner).status_code == 200


def test_whatsapp_enqueue_skips_demo_cafes():
    from services import whatsapp_automation
    # Returns before touching the database for a demo cafe.
    assert whatsapp_automation.enqueue(41, "+919999999999", {}, [], "k", "n") is None


def test_cafe_dashboard_without_token_still_sees_demo_slots(client):
    headers = {"X-Client-Source": "dashboard"}
    assert client.get("/api/getSlots/vendor/41/game/1/20261219", headers=headers).status_code == 200


def test_demo_token_reads_desk_rates_like_an_owner():
    from services.vendor_access import permits
    demo = {"sub": {"id": 41, "type": "vendor"}, "demo": True, "scope": "demo_read"}
    assert permits(demo, 41, ["booking.manage"])
    assert not permits(demo, 7, ["booking.manage"])
    assert not permits({"sub": {"id": 41, "type": "vendor"}, "scope": "cafe_gamer"}, 41, ["booking.manage"])


def test_demo_token_for_a_non_demo_cafe_is_refused():
    from services.vendor_access import permits
    assert not permits({"sub": {"id": 7, "type": "vendor"}, "demo": True, "scope": "demo_read"}, 7, ["booking.manage"])
