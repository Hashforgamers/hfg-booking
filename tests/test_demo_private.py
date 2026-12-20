"""Demo tokens never see private integrations, bank, tax or owner contact data."""
import importlib
import time

import jwt
from flask import Flask, jsonify


def _module():
    for name in ("app.services.demo_mode", "services.demo_mode", "utils.demo_mode"):
        try:
            return importlib.import_module(name)
        except Exception:
            continue
    raise ImportError("demo_mode")


DEMO = "Bearer " + jwt.encode({"sub": {"id": 41, "type": "vendor"}, "demo": True, "scope": "demo_read",
                               "exp": int(time.time()) + 600, "iat": int(time.time())}, "x" * 32, algorithm="HS256")
OWNER = "Bearer " + jwt.encode({"sub": {"id": 41, "type": "vendor"},
                                "exp": int(time.time()) + 600, "iat": int(time.time())}, "x" * 32, algorithm="HS256")


def _client():
    dm = _module()
    app = Flask("private")
    dm.install_demo_guard(app)

    @app.get("/api/vendor/41/bank-details")
    def bank():
        return {"success": True, "bankDetails": {"accountNumber": "123456789"}}

    @app.get("/api/vendor/41/bank-details/history")
    def bank_history():
        return {"success": True, "history": [{"accountNumber": "123"}]}

    @app.get("/api/vendor/41/profile")
    def profile():
        return jsonify(cafe_name="Vortex", owner_email="real@example.com", contactPhone="9876543210",
                       documents=[{"documentUrl": "https://files/kyc.pdf", "type": "pan"}],
                       staff=[{"name": "A", "phone": "9999999999", "upi_receipts": 12}], gstin="29ABCDE1234F1Z5")

    return app.test_client()


def test_bank_details_read_as_not_set_up():
    client = _client()
    assert client.get("/api/vendor/41/bank-details", headers={"Authorization": DEMO}).status_code == 404
    assert client.get("/api/vendor/41/bank-details/history", headers={"Authorization": DEMO}).get_json()["history"] == []
    assert client.get("/api/vendor/41/bank-details", headers={"Authorization": OWNER}).status_code == 200


def test_contact_tax_and_document_fields_are_masked_for_demo_only():
    client = _client()
    data = client.get("/api/vendor/41/profile", headers={"Authorization": DEMO}).get_json()
    assert data["cafe_name"] == "Vortex"
    assert data["owner_email"] == data["contactPhone"] == data["gstin"] == data["staff"][0]["phone"] == "••••••"
    assert data["documents"][0]["documentUrl"] is None
    assert data["staff"][0]["upi_receipts"] == 12
    real = client.get("/api/vendor/41/profile", headers={"Authorization": OWNER}).get_json()
    assert real["owner_email"] == "real@example.com"
