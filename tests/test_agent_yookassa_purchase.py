import json
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from src.core.db import session_scope
from checkout_legacy_test_support import YooKassaTestConnector

from test_agent_checkout import PREFIX, checkout, grant, headers


PROVIDER = "yookassa-test"
REDIRECT = "https://yoomoney.ru/checkout/example"


@pytest.fixture
def sandbox_checkout(checkout, monkeypatch):
    client, shop, _, marker = checkout
    monkeypatch.setenv("AGENT_PAYMENT_PROVIDER", PROVIDER)
    monkeypatch.setenv("YOOKASSA_TEST_TENANT_ID", shop)
    monkeypatch.setenv("YOOKASSA_TEST_SHOP_ID", "123")
    monkeypatch.setenv("YOOKASSA_TEST_SECRET_KEY", "test_key")
    monkeypatch.setenv("YOOKASSA_TEST_RETURN_URL", "http://localhost:13000/account")
    buyer_token = f"buyer-123-{marker}"
    buyer = headers(shop, buyer_token)
    agent = headers(shop, grant(client, shop, buyer_token))
    quoted = client.post(f"{PREFIX}/quotes", headers=agent, json={
        "items": [{"offer_id": f"alt-{marker}", "qty": "2"}],
    })
    assert quoted.status_code == 201, quoted.text
    quote_id = quoted.json()["id"]

    calls = []
    attempts = []
    payment = {}
    controls = {
        "test_shop": True, "lose_response": False, "fail_read": False,
        "read_override": {}, "create_override": {},
    }

    def handle(request):
        assert request.headers["Authorization"] == "Basic MTIzOnRlc3Rfa2V5"
        calls.append((request.method, request.url.path))
        if request.url.path == "/v3/me":
            return httpx.Response(200, json={"account_id": "123", "test": controls["test_shop"]})
        if request.method == "POST":
            assert request.url.path == "/v3/payments"
            body = json.loads(request.content)
            key = request.headers["Idempotence-Key"]
            attempts.append((key, body))
            assert body["amount"] == {"value": "39.98", "currency": "RUB"}
            assert body["capture"] is True
            assert key == body["metadata"]["payment_id"]
            payment.update(
                id="provider-123", test=True, status="pending", amount=body["amount"],
                metadata=body["metadata"],
                confirmation={"type": "redirect", "confirmation_url": REDIRECT},
            )
            if controls["lose_response"]:
                raise httpx.ReadTimeout("response lost", request=request)
        else:
            assert request.url.path == "/v3/payments/provider-123"
            if controls["fail_read"]:
                raise httpx.ReadTimeout("read failed", request=request)
            return httpx.Response(200, json={**payment, **controls["read_override"]})
        return httpx.Response(200, json={**payment, **controls["create_override"]})

    original_client = YooKassaTestConnector._client

    def transport(connector):
        if connector._transport is None:
            connector._transport = httpx.MockTransport(handle)
        return original_client(connector)

    monkeypatch.setattr(YooKassaTestConnector, "_client", transport)
    url = f"{PREFIX}/quotes/{quote_id}"
    yield client, buyer, agent, url, calls, attempts, controls

    with session_scope() as session:
        session.execute(text("SELECT set_config('app.tenant_id', :shop, true)"), {"shop": shop})
        order_id = session.scalar(
            text("SELECT order_id FROM agent_checkout_quotes WHERE id = :id"), {"id": quote_id},
        )
        if order_id is not None:
            session.execute(text("DELETE FROM payments WHERE order_id = :id"), {"id": order_id})
            session.execute(text("DELETE FROM order_items WHERE order_id = :id"), {"id": order_id})
            session.execute(text("DELETE FROM orders WHERE id = :id"), {"id": order_id})


def buy(client, url, agent, key="purchase"):
    return client.post(f"{url}/purchase", headers={**agent, "Idempotency-Key": key})


def test_sandbox_purchase_reconciles_verified_payment(sandbox_checkout):
    client, buyer, agent, url, calls, attempts, controls = sandbox_checkout
    endpoint = f"{url}/purchase"
    assert buy(client, url, agent).status_code == 409
    assert not calls
    assert client.post(f"{url}/confirm", headers=buyer).status_code == 200
    started = buy(client, url, agent)
    assert started.status_code == 200, started.text
    pending = started.json()
    assert pending["payment_status"] == "requires_action"
    assert pending["next_action"]["redirect_url"] == REDIRECT

    integration = headers(buyer["X-Tenant-Id"], "integration-key")
    for provider in ("dev", PROVIDER):
        assert client.post("/api/v1/payments/intents", headers=integration, json={
            "order_id": pending["order_id"], "amount": "39.98", "currency": "RUB",
            "provider": provider,
        }).status_code == 400
    assert client.post(f"/api/v1/payments/webhook/{PROVIDER}", headers=integration, json={
        "payment_id": pending["payment_id"], "status": "succeeded",
    }).status_code == 400

    other_grant = grant(client, buyer["X-Tenant-Id"], buyer["Authorization"].removeprefix("Bearer "))
    before = len(calls)
    assert client.get(endpoint, headers=headers(buyer["X-Tenant-Id"], other_grant)).status_code == 404
    assert len(calls) == before

    def journal():
        with session_scope(tenant_id=buyer["X-Tenant-Id"]) as session:
            return session.execute(text("""
                SELECT operation, operation_id, first_seen_at, last_seen_at, resolved_at
                FROM payment_discrepancies WHERE order_id = :order
            """), {"order": pending["order_id"]}).all()

    controls["fail_read"] = True
    assert client.get(endpoint, headers=buyer).json() == pending
    assert journal() == []
    controls["fail_read"] = False
    for mismatch in (
        {"test": False}, {"id": "foreign-payment"}, {"metadata": {}},
        {"amount": {"value": "39.99", "currency": "RUB"}},
        {"amount": {"value": "39.98", "currency": "USD"}},
    ):
        controls["read_override"] = {"status": "succeeded", **mismatch}
        assert client.get(endpoint, headers=buyer).json() == pending
    opened, = journal()
    assert (opened.operation, opened.operation_id, opened.resolved_at) == ("payment", pending["payment_id"], None)
    assert opened.last_seen_at > opened.first_seen_at
    controls["read_override"] = {"status": "succeeded"}
    controls["fail_read"] = True
    assert client.get(endpoint, headers=buyer).json() == pending
    assert journal() == [opened]
    controls["fail_read"] = False
    paid = {**pending, "payment_status": "succeeded", "next_action": None}
    assert client.get(endpoint, headers=agent).json() == paid
    resolved, = journal()
    assert resolved[:4] == opened[:4]
    assert resolved.resolved_at >= opened.last_seen_at
    before = len(calls)
    assert client.get(endpoint, headers=buyer).json() == paid
    assert buy(client, url, agent, "new-key").json() == paid
    assert len(calls) == before
    assert len(attempts) == 1

    with session_scope() as session:
        session.execute(
            text("SELECT set_config('app.tenant_id', :shop, true)"), {"shop": buyer["X-Tenant-Id"]},
        )
        row = session.execute(text("""
            SELECT o.status, p.status, p.amount, p.currency, p.provider
            FROM orders o JOIN payments p ON p.order_id = o.id WHERE o.id = :id
        """), {"id": paid["order_id"]}).one()
        assert tuple(row) == ("paid", "succeeded", Decimal("39.98"), "RUB", PROVIDER)


@pytest.mark.parametrize("expire", [False, True])
def test_retry_keeps_provider_and_identity(sandbox_checkout, monkeypatch, expire):
    client, buyer, agent, url, _, attempts, controls = sandbox_checkout
    assert client.post(f"{url}/confirm", headers=buyer).status_code == 200
    controls["lose_response"] = True
    assert buy(client, url, agent).status_code == 503
    pending = client.get(f"{url}/purchase", headers=buyer).json()
    assert pending["payment_status"] == "pending"
    assert pending["payment_id"] == attempts[0][0]
    assert pending["order_id"] == attempts[0][1]["metadata"]["order_id"]

    monkeypatch.setenv("AGENT_PAYMENT_PROVIDER", "dev")
    monkeypatch.setenv("YOOKASSA_TEST_RETURN_URL", "https://example.com/changed-return")
    controls["lose_response"] = False
    with monkeypatch.context() as config:
        config.setenv("YOOKASSA_TEST_SHOP_ID", "456")
        assert buy(client, url, agent, "changed-shop").status_code == 503
        assert len(attempts) == 1

    if expire:
        with session_scope() as session:
            session.execute(text("""
                UPDATE agent_checkout_quotes
                SET payment_reserved_at = now() - interval '24 hours 1 minute'
                WHERE id = :id
            """), {"id": url.rsplit("/", 1)[-1]})
        assert buy(client, url, agent, "retry").status_code == 503
        assert len(attempts) == 1
        assert client.get(f"{url}/purchase", headers=buyer).json() == pending
    else:
        retried = buy(client, url, agent, "retry")
        assert retried.status_code == 200, retried.text
        assert retried.json()["payment_id"] == pending["payment_id"]
        assert retried.json()["order_id"] == pending["order_id"]
        assert retried.json()["payment_status"] == "requires_action"
        assert len(attempts) == 2 and attempts[0] == attempts[1]


def test_wrong_tenant_or_live_shop_cannot_reserve(sandbox_checkout, monkeypatch):
    client, buyer, agent, url, calls, attempts, controls = sandbox_checkout
    assert client.post(f"{url}/confirm", headers=buyer).status_code == 200
    with monkeypatch.context() as config:
        config.delenv("YOOKASSA_TEST_TENANT_ID")
        assert buy(client, url, agent).status_code == 503
        assert not calls
    controls["test_shop"] = False
    assert buy(client, url, agent).status_code == 503
    assert calls == [("GET", "/v3/me")]
    assert not attempts
    assert client.get(f"{url}/purchase", headers=buyer).status_code == 404


def test_create_response_cannot_finalize_payment(sandbox_checkout):
    client, buyer, agent, url, _, attempts, controls = sandbox_checkout
    assert client.post(f"{url}/confirm", headers=buyer).status_code == 200
    controls["create_override"] = {"status": "succeeded", "test": False}
    assert buy(client, url, agent).status_code == 503
    assert client.get(f"{url}/purchase", headers=buyer).json()["payment_status"] == "pending"

    controls["create_override"] = {"status": "succeeded"}
    assert buy(client, url, agent, "retry").json()["payment_status"] == "pending"
    assert attempts[0] == attempts[1]
    controls["read_override"] = {"status": "succeeded"}
    assert client.get(f"{url}/purchase", headers=buyer).json()["payment_status"] == "succeeded"
