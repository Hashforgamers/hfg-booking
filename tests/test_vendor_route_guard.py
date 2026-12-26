"""Open cafe routes are only reported until VENDOR_ROUTES_ENFORCED is on."""
import importlib
import logging
import time

import jwt
import pytest
from flask import Flask

SECRET = "s" * 40


def _module():
    for name in ("utils.vendor_route_guard", "services.vendor_route_guard"):
        try:
            return importlib.import_module(name)
        except ModuleNotFoundError:
            continue
    raise ImportError("vendor_route_guard")


guard = _module()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(guard, "_logged", {})
    monkeypatch.delenv("VENDOR_ROUTES_ENFORCED", raising=False)
    app = Flask("guard")
    app.config["JWT_SECRET_KEY"] = SECRET
    guard.install_vendor_route_guard(app, [(("PUT",), r"^/api/vendor/(?P<vendor>\d+)/settings$"),
                                            (("GET",), r"^/api/vendor/(?P<vendor>\d+)/customers$", guard.ALWAYS)])

    @app.route("/api/vendor/<int:vendor_id>/settings", methods=["GET", "PUT"])
    def settings(vendor_id):
        return {"vendor": vendor_id}

    @app.route("/api/vendor/<int:vendor_id>/customers")
    def customers(vendor_id):
        return {"vendor": vendor_id}

    return app.test_client()


def _headers(secret=SECRET, **claims):
    return {"Authorization": "Bearer " + jwt.encode({"exp": int(time.time()) + 60, **claims}, secret, algorithm="HS256")}


OWNER = {"sub": {"id": 7, "type": "vendor"}}


def test_reports_once_and_lets_the_request_through(client, caplog):
    with caplog.at_level(logging.WARNING):
        assert [client.put("/api/vendor/7/settings").status_code for _ in range(3)] == [200] * 3
    assert len([r for r in caplog.records if "open_route PUT" in r.getMessage()]) == 1


def test_signed_in_cafes_are_not_reported(client, caplog):
    staff = {"scope": "vendor_access", "vendor_id": 7, "sub": "staff-1"}
    with caplog.at_level(logging.WARNING):
        for claims in (OWNER, staff):
            assert client.put("/api/vendor/7/settings", headers=_headers(**claims)).status_code == 200
        assert client.get("/api/vendor/7/settings").status_code == 200
    assert not caplog.records


def test_enforcement_accepts_only_this_cafes_token(client, monkeypatch):
    monkeypatch.setenv("VENDOR_ROUTES_ENFORCED", "true")
    put = lambda headers=None: client.put("/api/vendor/7/settings", headers=headers).status_code
    assert put() == 401
    assert put(_headers(secret="x" * 40, **OWNER)) == 401
    assert put(_headers(sub={"id": 8, "type": "vendor"})) == 401
    assert put(_headers(sub="7", scope="cafe_gamer")) == 401
    assert put(_headers(**OWNER)) == 200
    assert client.get("/api/vendor/7/settings").status_code == 200


def test_private_routes_are_refused_without_the_switch(client):
    get = lambda headers=None: client.get("/api/vendor/7/customers", headers=headers).status_code
    assert get() == 401
    assert get(_headers(sub={"id": 8, "type": "vendor"})) == 401
    assert get(_headers(sub={"id": 7, "type": "user"})) == 401
    assert get(_headers(**OWNER)) == 200
