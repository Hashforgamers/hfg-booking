"""Routes that no client uses and that anyone on the internet could call."""
import time

import jwt
import pytest
from flask import Flask

from controllers import booking_controller, game_controller

SECRET = "s" * 40


@pytest.fixture
def client(monkeypatch):
    cancelled = []
    monkeypatch.setattr(game_controller.BookingService, "cancel_booking", lambda booking_id: cancelled.append(booking_id))
    app = Flask(__name__)
    app.config["JWT_SECRET_KEY"] = SECRET
    app.register_blueprint(game_controller.game_blueprint, url_prefix="/api")
    app.register_blueprint(booking_controller.booking_blueprint, url_prefix="/api")
    client = app.test_client()
    client.cancelled = cancelled
    return client


def test_cancelling_by_id_needs_the_cafes_sign_in(client):
    assert client.delete("/api/bookings/12").status_code == 401
    gamer = jwt.encode({"sub": "5", "scope": "cafe_gamer", "vendor_id": 7, "iat": int(time.time()),
                        "exp": int(time.time()) + 60}, SECRET, algorithm="HS256")
    assert client.delete("/api/bookings/12", headers={"Authorization": f"Bearer {gamer}"}).status_code == 403
    assert client.cancelled == []


def test_console_status_takes_only_a_numeric_cafe(client):
    assert client.get("/api/vendor/1_X;DROP TABLE a/getConsoleStatus/1").status_code == 404


def test_the_unused_render_job_route_is_gone(client):
    assert client.post("/api/jobs/render/create").status_code == 404
