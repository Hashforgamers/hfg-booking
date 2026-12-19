"""Rate limits and proxied client IP for demo traffic (shared demo_mode module)."""
import importlib
import time

import jwt
import pytest
from flask import Flask

def _module():
    # The shared module lives in a different package in each backend.
    for name in ("app.services.demo_mode", "services.demo_mode", "utils.demo_mode"):
        try:
            return importlib.import_module(name)
        except Exception:
            continue
    raise ImportError("demo_mode")


def _token(**extra):
    claims = {"sub": {"id": 41, "type": "vendor"}, "demo": True, "scope": "demo_read",
              "exp": int(time.time()) + 600, "iat": int(time.time())}
    claims.update(extra)
    return jwt.encode(claims, "x" * 32, algorithm="HS256")


@pytest.fixture
def guarded(monkeypatch):
    dm = _module()
    monkeypatch.setattr(dm, "_rl_memory", {})
    monkeypatch.setattr(dm, "_rl_redis", None)
    monkeypatch.setattr(dm, "_rl_redis_ready", True)
    monkeypatch.setenv("DEMO_RATE_LIMIT_PER_TOKEN", "3")
    monkeypatch.setenv("DEMO_RATE_LIMIT_PER_IP", "5")
    monkeypatch.delenv("DEMO_PROXY_SECRET", raising=False)
    app = Flask("rl")
    dm.install_demo_guard(app)

    @app.get("/api/cafe/41/ping")
    def ping():
        return {"ok": True}

    return dm, app.test_client()


def test_demo_token_is_limited_with_retry_after(guarded):
    _, client = guarded
    headers = {"Authorization": "Bearer " + _token(jti="a")}
    assert [client.get("/api/cafe/41/ping", headers=headers).status_code for _ in range(3)] == [200] * 3
    blocked = client.get("/api/cafe/41/ping", headers=headers)
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.get_json()["demo"] is True


def test_ip_limit_covers_many_demo_tokens(guarded):
    _, client = guarded
    codes = [client.get("/api/cafe/41/ping", headers={"Authorization": "Bearer " + _token(jti=str(i))}).status_code
             for i in range(6)]
    assert codes == [200] * 5 + [429]


def test_non_demo_traffic_is_not_counted(guarded):
    _, client = guarded
    assert all(client.get("/api/cafe/41/ping").status_code == 200 for _ in range(10))


def test_forwarded_ip_trusted_only_with_proxy_secret(guarded, monkeypatch):
    dm, _ = guarded
    app = Flask("ip")
    spoof = {"X-Hash-Client-IP": "9.9.9.9", "X-Hash-Proxy-Secret": "wrong"}
    with app.test_request_context("/", headers=spoof, environ_base={"REMOTE_ADDR": "1.2.3.4"}):
        assert dm.client_ip() == "1.2.3.4"
    monkeypatch.setenv("DEMO_PROXY_SECRET", "s3cret")
    with app.test_request_context("/", headers=spoof, environ_base={"REMOTE_ADDR": "1.2.3.4"}):
        assert dm.client_ip() == "1.2.3.4"
    ok = {"X-Hash-Client-IP": "9.9.9.9", "X-Hash-Proxy-Secret": "s3cret"}
    with app.test_request_context("/", headers=ok, environ_base={"REMOTE_ADDR": "1.2.3.4"}):
        assert dm.client_ip() == "9.9.9.9"
