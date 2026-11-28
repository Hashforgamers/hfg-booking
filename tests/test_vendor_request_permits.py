"""request_permits: staff-only extras on public endpoints (Pay at Cafe contact fields)."""
import importlib.util
import sys
import time
import types
from pathlib import Path

import jwt
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]


def load(monkeypatch, active=True):
    session = types.SimpleNamespace(execute=lambda *a, **k: types.SimpleNamespace(first=lambda: (1,) if active else None))
    monkeypatch.setitem(sys.modules, "db", types.ModuleType("db"))
    ext = types.ModuleType("db.extensions"); ext.db = types.SimpleNamespace(session=session)
    monkeypatch.setitem(sys.modules, "db.extensions", ext)
    spec = importlib.util.spec_from_file_location("tested_vendor_access", ROOT / "services/vendor_access.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod


def token(**claims):
    now = int(time.time())
    return jwt.encode({"iat": now, "exp": now + 60, **claims}, "k" * 32, algorithm="HS256")


def check(mod, vendor, header):
    app = Flask(__name__); app.config["JWT_SECRET_KEY"] = "k" * 32
    with app.test_request_context(headers={"Authorization": header} if header else {}):
        return mod.request_permits(vendor, "booking.manage")


def test_only_this_cafes_staff_with_permission(monkeypatch):
    mod = load(monkeypatch)
    staff = token(scope="vendor_access", vendor_id=7, jti="j", staff={"permissions": ["booking.manage"]})
    assert check(mod, 7, f"Bearer {staff}") is True
    assert check(mod, 8, f"Bearer {staff}") is False           # another cafe
    cashier = token(scope="vendor_access", vendor_id=7, jti="j", staff={"permissions": ["reports.view"]})
    assert check(mod, 7, f"Bearer {cashier}") is False
    assert check(mod, 7, None) is False                         # public caller keeps the old shape
    assert check(mod, 7, "Bearer not-a-token") is False
    owner = token(sub={"id": 7, "type": "vendor"})
    assert check(mod, 7, f"Bearer {owner}") is True


def test_closed_staff_session_is_refused(monkeypatch):
    mod = load(monkeypatch, active=False)
    staff = token(scope="vendor_access", vendor_id=7, jti="j", staff={"permissions": ["booking.manage"]})
    assert check(mod, 7, f"Bearer {staff}") is False
