from __future__ import annotations

import atexit
import hashlib
import hmac
import json
import os
import shutil
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

_RUNTIME = Path(tempfile.mkdtemp(prefix="dai_v46_lemon_"))
atexit.register(lambda: shutil.rmtree(_RUNTIME, ignore_errors=True))

os.environ.update({
    "APP_ENV": "development",
    "CLOUD_MODE": "false",
    "APP_DATA_DIR": str(_RUNTIME),
    "AUTH_SECRET": "test-auth-secret-abcdefghijklmnopqrstuvwxyz",
    "OWNER_EMAIL": "owner@example.test",
    "EMAIL_VERIFICATION_DEV_CODE_ENABLED": "true",
    "PASSWORD_RESET_DEV_CODE_ENABLED": "true",
    "PAYMENT_TEST_MODE": "false",
    "STRIPE_SECRET_KEY": "",
    "STRIPE_WEBHOOK_SECRET": "",
    "TRANSLATION_PROVIDER": "none",
})

from app import main as main_module  # noqa: E402


def _register(client: TestClient, email: str = "buyer@example.test") -> str:
    r = client.post("/api/auth/register", json={
        "name": "Buyer",
        "email": email,
        "password": "LocalTest9!",
        "device_fingerprint": "lemon-test",
    })
    assert r.status_code == 200, r.text
    code = r.json()["development_code"]
    r = client.post("/api/auth/email-verification/confirm", json={
        "email": email,
        "code": code,
        "device_fingerprint": "lemon-test",
    })
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _signed(payload: dict) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sig = hmac.new(
        main_module.LEMON_SQUEEZY_WEBHOOK_SECRET.encode("utf-8"),
        raw,
        hashlib.sha256,
    ).hexdigest()
    return raw, {"content-type": "application/json", "x-signature": sig, "x-event-name": payload["meta"]["event_name"]}


def _event(name: str, data_type: str, object_id: str, attrs: dict, custom: dict | None = None) -> dict:
    meta = {"event_name": name}
    if custom is not None:
        meta["custom_data"] = custom
    return {"meta": meta, "data": {"type": data_type, "id": object_id, "attributes": attrs}}


def test_lemonsqueezy_checkout_and_subscription_lifecycle(monkeypatch):
    monkeypatch.setattr(main_module, "LEMON_SQUEEZY_API_KEY", "ls-test-api-key")
    monkeypatch.setattr(main_module, "LEMON_SQUEEZY_STORE_ID", "42")
    monkeypatch.setattr(main_module, "LEMON_SQUEEZY_WEBHOOK_SECRET", "test-webhook-secret")
    monkeypatch.setattr(main_module, "LEMON_SQUEEZY_TEST_MODE", True)
    monkeypatch.setattr(main_module, "STRIPE_SECRET_KEY", "")
    monkeypatch.setattr(main_module, "STRIPE_WEBHOOK_SECRET", "")
    monkeypatch.setattr(main_module, "PAYMENT_TEST_MODE", False)
    monkeypatch.setattr(main_module, "LEMON_SQUEEZY_VARIANTS", {
        "starter_monthly": "101", "starter_yearly": "102",
        "professional_monthly": "201", "professional_yearly": "202",
        "business_monthly": "301", "business_yearly": "302",
        "credits_1000": "401", "credits_5000": "402", "credits_20000": "403",
    })
    calls = []

    def fake_api(path: str, payload: dict | None = None, method: str = "GET") -> dict:
        calls.append((path, payload, method))
        assert path == "checkouts"
        assert method == "POST"
        assert payload["data"]["relationships"]["store"]["data"]["id"] == "42"
        assert payload["data"]["relationships"]["variant"]["data"]["id"] == "101"
        assert payload["data"]["attributes"]["custom_price"] == 1900
        assert payload["data"]["attributes"]["test_mode"] is True
        return {
            "data": {
                "type": "checkouts",
                "id": "checkout-abc",
                "attributes": {"url": "https://example.lemonsqueezy.com/checkout/test"},
            }
        }

    monkeypatch.setattr(main_module, "_lemonsqueezy_api_request", fake_api)

    with TestClient(main_module.app) as client:
        config = client.get("/api/payments/config")
        assert config.status_code == 200
        cfg = config.json()
        assert cfg["provider"] == "lemonsqueezy"
        assert cfg["configured"] is True
        assert cfg["webhook_configured"] is True
        assert cfg["missing_variants"] == []
        assert [x["id"] for x in cfg["payment_methods"]] == ["card"]

        token = _register(client)
        auth = {"Authorization": f"Bearer {token}"}
        checkout = client.post("/api/payments/checkout", headers=auth, json={
            "plan_id": "starter_monthly",
            "customer_name": "ignored",
            "customer_email": "ignored@example.test",
            "locale": "zh",
            "payment_method": "card",
        })
        assert checkout.status_code == 200, checkout.text
        body = checkout.json()
        assert body["provider"] == "lemonsqueezy"
        assert body["checkout_url"].startswith("https://example.lemonsqueezy.com/")
        payment_number = body["payment_number"]
        assert calls

        common_custom = {
            "payment_number": payment_number,
            "plan_id": "starter_monthly",
            "customer_email": "buyer@example.test",
            "credits": "2000",
        }
        order = _event("order_created", "orders", "9001", {
            "store_id": 42,
            "status": "paid",
            "test_mode": True,
            "user_email": "buyer@example.test",
            "total": 1900,
        }, common_custom)
        raw, headers = _signed(order)
        r = client.post("/api/payments/lemonsqueezy/webhook", content=raw, headers=headers)
        assert r.status_code == 200, r.text

        # Exact replay must not double-credit.
        r = client.post("/api/payments/lemonsqueezy/webhook", content=raw, headers=headers)
        assert r.status_code == 200, r.text

        subscription = _event("subscription_created", "subscriptions", "555", {
            "store_id": 42,
            "order_id": 9001,
            "status": "active",
            "renews_at": "2026-10-13T00:00:00.000000Z",
            "ends_at": None,
            "test_mode": True,
        }, common_custom)
        raw, headers = _signed(subscription)
        r = client.post("/api/payments/lemonsqueezy/webhook", content=raw, headers=headers)
        assert r.status_code == 200, r.text

        status = client.get(f"/api/payments/status?payment_number={payment_number}", headers=auth).json()
        assert status["status"] == "paid"
        assert status["provider"] == "lemonsqueezy"

        wallet = client.get("/api/wallet", headers=auth).json()
        assert wallet["subscription_credits"] == 2000
        assert wallet["plan_id"] == "starter_monthly"
        assert wallet["plan_status"] == "active"
        assert wallet["current_period_end"] == "2026-10-13T00:00:00.000000Z"

        licenses = client.get("/api/licenses", headers=auth).json()["licenses"]
        assert len(licenses) == 1
        assert licenses[0]["status"] == "active"
        assert licenses[0]["expires_at"] == "2026-10-13T00:00:00.000000Z"

        renewal = _event("subscription_payment_success", "subscription-invoices", "inv-2", {
            "store_id": 42,
            "subscription_id": 555,
            "billing_reason": "renewal",
            "status": "paid",
            "test_mode": True,
        })
        raw, headers = _signed(renewal)
        r = client.post("/api/payments/lemonsqueezy/webhook", content=raw, headers=headers)
        assert r.status_code == 200, r.text
        r = client.post("/api/payments/lemonsqueezy/webhook", content=raw, headers=headers)
        assert r.status_code == 200, r.text
        assert client.get("/api/wallet", headers=auth).json()["subscription_credits"] == 2000

        cancelled = _event("subscription_cancelled", "subscriptions", "555", {
            "store_id": 42,
            "status": "cancelled",
            "cancelled": True,
            "ends_at": "2026-11-13T00:00:00.000000Z",
            "test_mode": True,
        }, common_custom)
        raw, headers = _signed(cancelled)
        r = client.post("/api/payments/lemonsqueezy/webhook", content=raw, headers=headers)
        assert r.status_code == 200, r.text
        wallet = client.get("/api/wallet", headers=auth).json()
        assert wallet["plan_status"] == "cancelled"
        assert wallet["subscription_credits"] == 2000
        licenses = client.get("/api/licenses", headers=auth).json()["licenses"]
        assert licenses[0]["status"] == "active"
        assert licenses[0]["expires_at"] == "2026-11-13T00:00:00.000000Z"

        expired = _event("subscription_expired", "subscriptions", "555", {
            "store_id": 42,
            "status": "expired",
            "ends_at": "2026-11-13T00:00:00.000000Z",
            "test_mode": True,
        }, common_custom)
        raw, headers = _signed(expired)
        r = client.post("/api/payments/lemonsqueezy/webhook", content=raw, headers=headers)
        assert r.status_code == 200, r.text
        wallet = client.get("/api/wallet", headers=auth).json()
        assert wallet["plan_status"] == "expired"
        assert wallet["subscription_credits"] == 0
        assert client.get("/api/licenses", headers=auth).json()["licenses"][0]["status"] == "expired"

        bad = client.post(
            "/api/payments/lemonsqueezy/webhook",
            content=b'{}',
            headers={"content-type": "application/json", "x-signature": "bad"},
        )
        assert bad.status_code == 400
