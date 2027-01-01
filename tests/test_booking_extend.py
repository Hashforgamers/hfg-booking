"""POST /api/vendor/<v>/bookings/<id>/extend: the route's own rules, with newBooking,
the flex quote and the database stubbed (their behaviour is covered by the flex and
desk-console Postgres tests)."""
import importlib.util
import sys
import types
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest
from flask import Flask, jsonify

ROOT = Path(__file__).resolve().parents[1]


def _module(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


class Session:
    def commit(self):
        pass

    def __init__(self, station="PC 02"):
        self.station = station
        self.rollbacks = 0

    def execute(self, *_a, **_k):
        return types.SimpleNamespace(scalar=lambda: self.station)

    def rollback(self):
        self.rollbacks += 1

    def get(self, _model, uid):
        return types.SimpleNamespace(id=uid, name="Kara")


@pytest.fixture
def env(monkeypatch):
    state = types.SimpleNamespace(copied=[], payloads=[], quotes=[], permissions=[], now=datetime(2030, 1, 1, 21, 40),
                                  station={"console_id": 12, "available": True, "max_minutes_available": 120},
                                  next_at=None, booking_result=None)
    session = Session()
    db = types.SimpleNamespace(session=session)

    def permission(*perms):
        state.permissions.append(perms)
        return lambda f: f

    def build_quote(vendor_id, body):
        state.quotes.append(body)
        return {"stations": [state.station], "price": {"basis": "rate_card", "base_amount": 50.0}}

    def new_booking(vendor_id, payload=None):
        state.payloads.append(payload)
        if state.booking_result:
            return state.booking_result()
        return jsonify(success=True, booking_ids=[99], extends_booking_id=payload["extendsBookingId"]), 200

    contact = types.SimpleNamespace(query=types.SimpleNamespace(filter_by=lambda **k: types.SimpleNamespace(
        first=lambda: types.SimpleNamespace(email="kara@example.com", phone="9000006567"))))
    for name, mod in {
        "db": _module("db", __path__=[]),
        "db.extensions": _module("db.extensions", db=db),
        "services": _module("services", __path__=[str(ROOT / "services")]),
        "controllers": _module("controllers", __path__=[str(ROOT / "controllers")]),
        "services.vendor_access": _module("services.vendor_access", require_vendor_permission=permission),
        "controllers.booking_controller": _module("controllers.booking_controller", new_booking=new_booking),
        "controllers.flex_booking_controller": _module("controllers.flex_booking_controller", build_quote=build_quote,
                                                       now_ist=lambda: state.now),
        "services.desk_consoles": _module("services.desk_consoles", chain_ids=lambda v, b: [int(b)],
                                          blocking_start=lambda v, c, spans, skip: state.next_at),
        "services.session_players": _module("services.session_players", member_rows=lambda *a: [],
                                             copy_members=lambda *a: state.copied.append(a)),
        "services.player_checkout": _module("services.player_checkout", gone_from=lambda b: set(),
                                            copy_leaves=lambda *a: None),
        "models": _module("models", __path__=[]),
        "models.user": _module("models.user", User=object),
        "models.contactInfo": _module("models.contactInfo", ContactInfo=contact),
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "services.flex_timing", raising=False)
    spec = importlib.util.spec_from_file_location("tested_booking_extend", ROOT / "controllers/booking_extend_controller.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Kara on PC 02, booked 20:30-21:30 and still playing at 21:40 (10 min overtime).
    state.target = {"book_id": 7, "user_id": 5, "game_id": 1, "console_id": 12, "book_status": "current",
                    "squad_details": {}, "game_name": "PC", "console": 12,
                    "starts": datetime(2030, 1, 1, 20, 30), "ends": datetime(2030, 1, 1, 21, 30)}
    monkeypatch.setattr(module, "extension_target", lambda v, b: state.target and dict(state.target))
    app = Flask(__name__)
    app.register_blueprint(module.booking_extend_blueprint, url_prefix="/api")
    state.client, state.module, state.session = app.test_client(), module, session
    return state


URL = "/api/vendor/1/bookings/7/extend"


def test_requires_booking_manage_permission(env):
    assert ("booking.manage",) in env.permissions


def test_extension_starts_at_booked_end_on_own_station_covering_overtime(env):
    res = env.client.post(URL, json={"minutes": 30, "paymentType": "cash", "deskProfile": "pc_hour"})
    assert res.status_code == 200, res.json
    quote, payload = env.quotes[0], env.payloads[0]
    # Starts at the booked end (21:30), not "now", so the 10 overtime minutes are inside the paid window.
    assert quote["startAt"] == payload["startAt"] == "2030-01-01T21:30:00+05:30"
    assert quote["extendsBookingId"] == payload["extendsBookingId"] == 7
    assert payload["flexConsoleIds"] == payload["deskConsoleIds"] == [12]
    assert payload["timingMode"] == "flex" and payload["durationMinutes"] == 30
    assert payload["userId"] == 5 and payload["name"] == "Kara" and payload["phone"] == "9000006567"
    assert env.copied == [(1, [7], 7, 99)]  # same players, same names
    ext = res.json["extension"]
    assert ext["ends_at"] == "2030-01-01T22:00:00+05:30" and ext["overtime_covered_minutes"] == 10
    assert ext["station"] == "PC 02"


def test_price_is_the_new_booking_quote(env):
    env.client.post(URL, json={"minutes": 30, "paymentType": "cash", "deskProfile": "pc_hour", "pricingGame": ""})
    # newBooking re-checks deskSubtotal against the same flex quote it charges.
    assert env.payloads[0]["deskSubtotal"] == 50.0
    assert env.quotes[0]["deskProfile"] == "pc_hour"


def test_later_booking_caps_with_clear_message(env):
    env.station = {"console_id": 12, "available": False, "max_minutes_available": 0}
    env.next_at = datetime(2030, 1, 1, 21, 45)
    res = env.client.post(URL, json={"minutes": 30, "paymentType": "cash"})
    assert res.status_code == 409
    assert res.json["code"] == "station_booked"
    assert res.json["message"] == "PC 02 is booked by another player from 9:45 PM — max +15m"
    assert res.json["max_minutes"] == 15 and not env.payloads


def test_not_found_and_not_extendable(env):
    env.target = None
    assert env.client.post(URL, json={"minutes": 30}).status_code == 404
    env.target = {"book_status": "completed"}
    res = env.client.post(URL, json={"minutes": 30})
    assert res.status_code == 409 and res.json["code"] == "not_extendable"


def test_invalid_minutes(env):
    assert env.client.post(URL, json={"minutes": "x"}).status_code == 400
    assert env.client.post(URL, json={"minutes": 0}).status_code == 400


def test_race_after_quote_maps_to_station_booked(env):
    env.booking_result = lambda: (jsonify(success=False, message="This station is booked by another player from 9:45 PM."), 400)
    res = env.client.post(URL, json={"minutes": 30, "paymentType": "cash"})
    assert res.status_code == 409 and res.json["code"] == "station_booked"
