import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text

from src.core.db import session_scope
from src.core.payments.checkout_config import resolve_checkout_payment, resolve_storefront_payment, reserved_payment_connector
from src.core.payments.connectors import get_connector
from checkout_legacy_test_support import YooKassaError, YooKassaTestConnector

from test_agent_checkout import checkout
from test_agent_yookassa_purchase import buy, sandbox_checkout


@pytest.fixture
def profiles(monkeypatch):
    config = {
        tenant: {
            "provider": "yookassa-test",
            "shop_id": shop,
            "return_url": f"https://{tenant}.example/return",
            "secret_ref": ref,
        }
        for tenant, shop, ref in (
            ("shop-a", "101", "SHOP_A_TEST_SECRET"),
            ("shop-b", "202", "SHOP_B_TEST_SECRET"),
        )
    }
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps(config))
    monkeypatch.setenv("SHOP_A_TEST_SECRET", "synthetic_a")
    monkeypatch.setenv("SHOP_B_TEST_SECRET", "synthetic_b")
    return config


def mock_yookassa(monkeypatch, handler):
    client = YooKassaTestConnector._client

    def mock_client(connector):
        connector._transport = httpx.MockTransport(handler)
        return client(connector)

    monkeypatch.setattr(YooKassaTestConnector, "_client", mock_client)


def test_two_tenant_profiles(profiles, monkeypatch):
    auth = {
        "101": "Basic MTAxOnN5bnRoZXRpY19h",
        "202": "Basic MjAyOnN5bnRoZXRpY19i",
    }
    verified = []

    def handle(request):
        assert request.method == "GET" and request.url.path == "/v3/me"
        shop = next(shop for shop, header in auth.items() if header == request.headers["Authorization"])
        verified.append(shop)
        return httpx.Response(200, json={"account_id": shop, "test": True})

    mock_yookassa(monkeypatch, handle)
    for tenant, profile in profiles.items():
        config = resolve_checkout_payment(tenant, currency="RUB")
        assert vars(config) == {**profile, "receipt": None}
    assert verified == ["101", "202"]

    with pytest.raises(ValueError, match="invalid_payment_currency"):
        resolve_checkout_payment("shop-b", currency="USD")
    with pytest.raises(ValueError, match="payment_provider_unavailable"):
        resolve_checkout_payment("unconfigured", currency="RUB")
    with monkeypatch.context() as missing:
        missing.delenv("SHOP_B_TEST_SECRET")
        with pytest.raises(ValueError, match="payment_provider_unavailable"):
            resolve_checkout_payment("shop-b", currency="RUB")
    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(ValueError, match="payment_provider_unavailable"):
        resolve_checkout_payment("shop-a", currency="RUB")
    assert verified == ["101", "202"]


def test_emulator_and_malformed_config(monkeypatch):
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", '{"shop-a":{"provider":"dev"}}')
    config = resolve_checkout_payment("shop-a", currency="EUR")
    assert (config.provider, config.secret_ref, config.shop_id, config.return_url) == (
        "dev", None, None, None,
    )
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", "invalid json")
    with pytest.raises(ValueError, match="payment_provider_unavailable"):
        resolve_checkout_payment("shop-a", currency="RUB")


def test_production_settings_allow_only_explicit_verified_test_shop(profiles, monkeypatch):
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("YOOKASSA_TEST_ENABLED", raising=False)
    with pytest.raises(ValueError, match="payment_provider_unavailable"):
        resolve_storefront_payment("shop-a", order_id="order-1", currency="RUB")

    monkeypatch.setenv("YOOKASSA_TEST_ENABLED", "1")
    with pytest.raises(ValueError, match="payment_provider_unavailable"):
        get_connector("dev")
    with pytest.raises(ValueError, match="payment_provider_unavailable"):
        get_connector("yookassa-test")

    calls = []
    test_shop = True

    def handle(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"account_id": "101", "test": test_shop})

    mock_yookassa(monkeypatch, handle)
    web_config = resolve_storefront_payment("shop-a", order_id="order-1", currency="RUB")
    assert web_config.return_url == "https://shop-a.example/return?order_id=order-1"
    assert resolve_checkout_payment("shop-a", currency="RUB").shop_id == "101"
    test_shop = False
    with pytest.raises(YooKassaError, match="yookassa_test_shop_required"):
        resolve_checkout_payment("shop-a", currency="RUB")

    reservation = SimpleNamespace(
        tenant_id="shop-a", payment_provider="yookassa-test", payment_secret_ref=web_config.secret_ref,
        payment_shop_id=web_config.shop_id, payment_return_url=web_config.return_url,
    )
    with pytest.raises(YooKassaError, match="yookassa_test_shop_required"):
        reserved_payment_connector(reservation).create_intent(
            payment_id="pi_test", order_id="order-1", amount=12, currency="RUB", metadata={},
        )
    assert calls == [("GET", "/v3/me")] * 3


def test_legacy_reservation_without_secret_reference(monkeypatch):
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("YOOKASSA_TEST_TENANT_ID", "legacy")
    monkeypatch.setenv("YOOKASSA_TEST_SHOP_ID", "123")
    monkeypatch.setenv("YOOKASSA_TEST_SECRET_KEY", "synthetic_legacy")
    monkeypatch.setenv("YOOKASSA_TEST_RETURN_URL", "https://legacy.example/return")
    reservation = SimpleNamespace(tenant_id="legacy", payment_provider="yookassa-test", payment_secret_ref=None, payment_shop_id="123")
    assert reserved_payment_connector(reservation).shop_id == "123"
    reservation.tenant_id = "other"
    with pytest.raises(ValueError, match="payment_provider_unavailable"):
        reserved_payment_connector(reservation)


def test_reservation_pins_tenant_profile(sandbox_checkout, profiles, monkeypatch):
    client, buyer, agent, url, *_ = sandbox_checkout
    tenant = buyer["X-Tenant-Id"]
    profile = profiles["shop-a"]
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({tenant: profile}))
    attempts = []
    read_override = {}

    def handle(request):
        assert request.headers["Authorization"] == "Basic MTAxOnN5bnRoZXRpY19h"
        if request.url.path == "/v3/me":
            return httpx.Response(200, json={"account_id": "101", "test": True})
        if request.method == "POST":
            assert request.url.path == "/v3/payments"
            attempts.append((request.headers["Idempotence-Key"], json.loads(request.content)))
            if len(attempts) == 1:
                raise httpx.ReadTimeout("response lost", request=request)
            status = "pending"
        else:
            assert request.url.path == "/v3/payments/provider-101"
            status = "succeeded"
        body = attempts[-1][1]
        return httpx.Response(200, json={
            "id": "provider-101", "test": True, "status": status,
            "amount": body["amount"], "metadata": body["metadata"], **read_override,
        })

    mock_yookassa(monkeypatch, handle)
    assert client.post(f"{url}/confirm", headers=buyer).status_code == 200
    assert buy(client, url, agent).status_code == 503
    with session_scope() as session:
        session.execute(text("SELECT set_config('app.tenant_id', :tenant, true)"), {"tenant": tenant})
        stored = session.execute(text("""
            SELECT payment_provider, payment_shop_id, payment_return_url, payment_secret_ref
            FROM agent_checkout_quotes WHERE id = :id
        """), {"id": url.rsplit("/", 1)[-1]}).one()
        assert tuple(stored) == tuple(profile[field] for field in (
            "provider", "shop_id", "return_url", "secret_ref",
        ))

    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({tenant: profiles["shop-b"]}))
    response = buy(client, url, agent, "retry")
    assert response.status_code == 200, response.text
    pending = response.json()
    assert pending["payment_status"] == "pending"
    assert attempts[0] == attempts[1]
    key, body = attempts[1]
    assert body["amount"] == {"value": "39.98", "currency": "RUB"}
    assert body["confirmation"]["return_url"] == profile["return_url"]
    assert key == pending["payment_id"]
    assert body["metadata"] == {"payment_id": key, "order_id": pending["order_id"]}

    for mismatch in (
        {"test": False},
        {"amount": {"value": "39.99", "currency": "RUB"}},
        {"amount": {"value": "39.98", "currency": "USD"}},
        {"metadata": {**body["metadata"], "order_id": "another-order"}},
    ):
        read_override.update(mismatch)
        assert client.get(f"{url}/purchase", headers=buyer).json() == pending
        read_override.clear()
    assert client.get(f"{url}/purchase", headers=buyer).json()["payment_status"] == "succeeded"
