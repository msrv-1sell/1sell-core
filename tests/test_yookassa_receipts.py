import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from src.core.db import session_scope
from checkout_legacy_test_support import YooKassaTestConnector
from src.core.payments.receipts import load_receipt
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.repositories.users import UsersRepository

from test_agent_checkout import PREFIX, checkout, grant, headers
from test_agent_yookassa_purchase import buy
from test_saas_order_checkout import ORDERS, order_body, storefront
from test_storefront_order_payment import GUEST_SESSION


CONTACT = "buyer@example.test"
FISCAL = {
    "mode": "with_payment",
    "vat_code": 1,
    "payment_subject": "commodity",
    "payment_mode": "full_payment",
}


def profile(shop_id, fiscal=None):
    config = {
        "provider": "yookassa-test", "shop_id": shop_id, "secret_ref": "RECEIPT_TEST_SECRET",
        "return_url": "https://example.test/checkout/return",
    }
    if fiscal is not None:
        config["receipt"] = fiscal
    return config


def configure(monkeypatch, profiles):
    monkeypatch.setenv("RECEIPT_TEST_SECRET", "synthetic")
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps(profiles))


@pytest.fixture
def provider(monkeypatch):
    calls, attempts, payments = [], [], {}
    controls = {"lose_response": False, "registration": "pending", "before_request": None}

    def mock_client(connector):
        def handle(request):
            calls.append((connector.shop_id, request.method, request.url.path))
            if controls["before_request"]:
                controls["before_request"]()
            if request.url.path == "/v3/me":
                return httpx.Response(200, json={"account_id": connector.shop_id, "test": True})
            if request.method == "POST":
                assert request.url.path == "/v3/payments"
                payload = json.loads(request.content, parse_float=Decimal)
                key = request.headers["Idempotence-Key"]
                attempts.append((connector.shop_id, key, payload))
                assert key == payload["metadata"]["payment_id"]
                remote_id = f"remote-{connector.shop_id}"
                payments[connector.shop_id, remote_id] = {
                    "id": remote_id, "test": True, "status": "pending",
                    "metadata": payload["metadata"], "amount": payload["amount"],
                    "confirmation": {"type": "redirect", "confirmation_url": "https://example.test/pay"},
                }
                if controls["lose_response"]:
                    raise httpx.ReadTimeout("response lost", request=request)
            else:
                remote_id = request.url.path.removeprefix("/v3/payments/")
            return httpx.Response(200, json={
                **payments[connector.shop_id, remote_id],
                "receipt_registration": controls["registration"],
            })

        return httpx.Client(base_url="https://sandbox.invalid/v3/", transport=httpx.MockTransport(handle))

    monkeypatch.setattr(YooKassaTestConnector, "_client", mock_client)
    return calls, attempts, controls


def open_guest(client, host, offer, email=None):
    response = client.post(ORDERS, headers=host, json={**order_body(offer), "guest_email": email})
    assert response.status_code == 201, response.text
    order_id = response.json()["id"]
    return order_id, f"{ORDERS}/{order_id}/checkout/payment", {
        **host, GUEST_SESSION: response.headers[GUEST_SESSION],
    }


def assert_receipt(body, *, quantity, total):
    receipt = body["receipt"]
    assert receipt["customer"] == {"email": CONTACT}
    assert receipt["items"] == [{
        "description": "Test product", "quantity": Decimal(quantity),
        "amount": {"value": "19.99", "currency": "RUB"},
        **{key: FISCAL[key] for key in ("vat_code", "payment_subject", "payment_mode")},
    }]
    assert sum(Decimal(item["amount"]["value"]) * item["quantity"] for item in receipt["items"]) == Decimal(total)
    assert body["amount"] == {"value": total, "currency": "RUB"}


def test_guest_receipt_reuses_committed_snapshot_and_key(storefront, monkeypatch, provider, caplog):
    client, shop, offer, host, _, _, _ = storefront
    calls, attempts, controls = provider
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE prices SET currency = 'RUB' WHERE offer_id = :offer"), {"offer": offer})
    order_id, endpoint, guest = open_guest(client, host, offer, CONTACT)
    configure(monkeypatch, {shop: profile("123", FISCAL)})
    controls["lose_response"] = True

    def snapshot_is_committed():
        with session_scope(tenant_id=shop) as session:
            row = session.execute(text("""
                SELECT r.payment_id, r.receipt FROM yookassa_payment_receipts r
                JOIN agent_stock_reservations s USING (order_id, tenant_id, payment_id)
                WHERE r.order_id = :order
            """), {"order": order_id}).one()
            assert row.receipt["customer"] == {"email": CONTACT}

    controls["before_request"] = snapshot_is_committed
    pending = client.post(endpoint, headers=guest)
    assert pending.status_code == 200 and pending.json()["payment_status"] == "pending"
    assert CONTACT not in pending.text
    assert len(attempts) == 1
    assert_receipt(attempts[0][2], quantity="1", total="19.99")

    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE orders SET guest_email = 'changed@example.test' WHERE id = :order"), {
            "order": order_id,
        })
        session.execute(text("UPDATE products SET title = 'Changed title' WHERE tenant_id = :shop"), {"shop": shop})
    configure(monkeypatch, {shop: profile("456")})
    controls["lose_response"] = False
    recovered = client.post(endpoint, headers=guest)
    assert recovered.status_code == 200 and recovered.json()["payment_status"] == "requires_action"
    assert recovered.json()["payment_id"] == pending.json()["payment_id"] == attempts[0][1]
    assert attempts == [attempts[0], attempts[0]]
    assert CONTACT not in recovered.text

    controls["registration"] = "succeeded"
    read = client.get(endpoint, headers=guest)
    assert read.json() == recovered.json()
    with session_scope(tenant_id=shop) as session:
        status = session.scalar(text("""
            SELECT registration_status FROM yookassa_payment_receipts WHERE payment_id = :payment
        """), {"payment": attempts[0][1]})
        assert status == "succeeded"
    assert CONTACT not in caplog.text
    assert calls[0] == ("123", "GET", "/v3/me")


@pytest.mark.parametrize("problem", ["profile", "missing_email", "invalid_email", "sum"])
def test_guest_receipt_unavailable_before_provider_and_can_retry(storefront, monkeypatch, provider, problem):
    client, shop, offer, host, _, _, _ = storefront
    calls, attempts, _ = provider
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE prices SET currency = 'RUB' WHERE offer_id = :offer"), {"offer": offer})
    email = {"missing_email": None, "invalid_email": "not-an-email"}.get(problem, CONTACT)
    order_id, endpoint, guest = open_guest(client, host, offer, email)
    fiscal = dict(FISCAL)
    if problem == "profile":
        del fiscal["vat_code"]
    if problem == "sum":
        # The exact product is 9.99999, which rounds to the stored total.
        with session_scope(tenant_id=shop) as session:
            session.execute(text("UPDATE order_items SET qty = 1.001, price = 9.99 WHERE order_id = :order"), {
                "order": order_id,
            })
            session.execute(text("UPDATE orders SET total = 10.00 WHERE id = :order"), {"order": order_id})
    configure(monkeypatch, {shop: profile("123", fiscal)})
    refused = client.post(endpoint, headers=guest)
    assert refused.status_code == 200 and refused.json()["payment_status"] == "unavailable"
    assert refused.json()["payment_id"] is None
    assert refused.json()["reservation_state"] == "held"
    assert not calls

    configure(monkeypatch, {shop: profile("123", FISCAL)})
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE orders SET guest_email = :email, total = 19.99 WHERE id = :order"), {
            "order": order_id, "email": CONTACT,
        })
        session.execute(text("UPDATE order_items SET qty = 1, price = 19.99 WHERE order_id = :order"), {
            "order": order_id,
        })
    assert client.post(endpoint, headers=guest).json()["payment_status"] == "requires_action"
    assert_receipt(attempts[0][2], quantity="1", total="19.99")


def test_agent_receipt_requires_confirmed_contact_and_keeps_retry_payload(checkout, monkeypatch, provider):
    client, shop, _, marker = checkout
    calls, attempts, controls = provider
    configure(monkeypatch, {shop: profile("123", FISCAL)})
    buyer_token = f"receipt-buyer-{marker}"
    with session_scope(tenant_id=shop) as session:
        buyer_id = UsersRepository(session).create(CONTACT)
        AccessTokensRepository(session).create(
            buyer_id, buyer_token, datetime.now(timezone.utc) + timedelta(minutes=10),
        )
    quote_id = None
    try:
        buyer = headers(shop, buyer_token)
        agent = headers(shop, grant(client, shop, buyer_token))
        quote = client.post(f"{PREFIX}/quotes", headers=agent, json={
            "items": [{"offer_id": f"alt-{marker}", "qty": "2"}],
        })
        assert quote.status_code == 201, quote.text
        quote_id = quote.json()["id"]
        url = f"{PREFIX}/quotes/{quote_id}"
        assert client.post(f"{url}/confirm", headers=buyer).status_code == 200
        assert buy(client, url, agent).status_code == 503
        assert client.get(f"{url}/purchase", headers=buyer).status_code == 404
        assert not calls

        with session_scope(tenant_id=shop) as session:
            UsersRepository(session).confirm(buyer_id)

        def snapshot_is_committed():
            with session_scope(tenant_id=shop) as session:
                assert session.scalar(text("""
                    SELECT r.receipt->'customer'->>'email' FROM yookassa_payment_receipts r
                    JOIN agent_checkout_quotes q USING (order_id, tenant_id, payment_id)
                    WHERE q.id = :quote
                """), {"quote": quote_id}) == CONTACT

        controls.update(lose_response=True, before_request=snapshot_is_committed)
        assert buy(client, url, agent).status_code == 503
        assert_receipt(attempts[0][2], quantity="2", total="39.98")
        with session_scope(tenant_id=shop) as session:
            session.execute(text("UPDATE users SET is_confirmed = false WHERE id = :buyer"), {"buyer": buyer_id})
        configure(monkeypatch, {shop: profile("456")})
        controls["lose_response"] = False
        recovered = buy(client, url, agent, "retry")
        assert recovered.status_code == 200 and recovered.json()["payment_status"] == "requires_action"
        assert recovered.json()["payment_id"] == attempts[0][1]
        assert attempts == [attempts[0], attempts[0]]
        assert CONTACT not in recovered.text
    finally:
        with session_scope(tenant_id=shop) as session:
            order_id = session.scalar(text("SELECT order_id FROM agent_checkout_quotes WHERE id = :quote"), {
                "quote": quote_id,
            })
            if order_id is not None:
                for table in ("payments", "order_items", "orders"):
                    column = "id" if table == "orders" else "order_id"
                    session.execute(text(f"DELETE FROM {table} WHERE {column} = :order"), {"order": order_id})
            session.execute(text("DELETE FROM access_tokens WHERE user_id = :buyer"), {"buyer": buyer_id})
            session.execute(text("DELETE FROM users WHERE id = :buyer"), {"buyer": buyer_id})


def test_receipt_settings_are_isolated_between_storefronts(storefront, monkeypatch, provider):
    client, shop, offer, host, foreign, _, _ = storefront
    _, attempts, _ = provider
    other = f"other-{shop}"
    other_offer = f"offer-{uuid4().hex}"
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE prices SET currency = 'RUB' WHERE offer_id = :offer"), {"offer": offer})
    with session_scope(tenant_id=other) as session:
        params = {"offer": other_offer, "tenant": other}
        session.execute(text("""
            INSERT INTO products (id, external_id, title, tenant_id)
            VALUES (:offer, :offer, 'Other product', :tenant)
        """), params)
        session.execute(text("INSERT INTO offers (id, product_id, sku) VALUES (:offer, :offer, :offer)"), params)
        session.execute(text("""
            INSERT INTO prices (offer_id, price_type, amount, currency)
            VALUES (:offer, 'regular', 19.99, 'RUB')
        """), params)
        session.execute(text("INSERT INTO stocks (offer_id, warehouse_id, qty) VALUES (:offer, 'main', 1)"), params)
    other_order = None
    try:
        configure(monkeypatch, {shop: profile("123", FISCAL), other: profile("456")})
        order_id, endpoint, guest = open_guest(client, host, offer, CONTACT)
        other_order, other_endpoint, other_guest = open_guest(client, foreign, other_offer)
        assert client.post(endpoint, headers={**guest, **foreign}).status_code == 404
        assert client.post(endpoint, headers=guest).json()["payment_status"] == "requires_action"
        assert client.post(other_endpoint, headers=other_guest).json()["payment_status"] == "requires_action"
        assert [attempt[0] for attempt in attempts] == ["123", "456"]
        assert_receipt(attempts[0][2], quantity="1", total="19.99")
        assert "receipt" not in attempts[1][2]
        with session_scope(tenant_id=other) as session:
            assert load_receipt(session, tenant_id=other, order_id=order_id, payment_id=attempts[0][1]) is None
    finally:
        with session_scope(tenant_id=other) as session:
            params = {"order": other_order, "offer": other_offer}
            for query in (
                "DELETE FROM payments WHERE order_id = :order",
                "DELETE FROM order_items WHERE order_id = :order",
                "DELETE FROM orders WHERE id = :order",
                "DELETE FROM stocks WHERE offer_id = :offer",
                "DELETE FROM prices WHERE offer_id = :offer",
                "DELETE FROM offers WHERE id = :offer",
                "DELETE FROM products WHERE id = :offer",
            ):
                session.execute(text(query), params)
