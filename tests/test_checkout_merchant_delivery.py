"""Saved-address merchant delivery over the real neutral checkout routes."""

import json
from base64 import urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from importlib.metadata import version
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from sqlalchemy import text

from src.core.db import session_scope
from src.core.repositories.access_tokens import AccessTokensRepository
from test_agent_checkout import checkout  # noqa: F401
from test_checkout_providers import publish
from test_sale_terms_acceptance import configured_sale
from test_saas_order_checkout import ORDERS, storefront  # noqa: F401


FRONT = "/internal/v1/storefront/checkout-adapters"
MERCHANT = "merchant-delivery"


@pytest.fixture
def merchant(storefront, monkeypatch):
    client, tenant, offer, host, foreign, _, _ = storefront
    assert version("onesell-merchant-delivery") == "0.1.0.dev1"
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1", "1")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_CURRENCY_SCALES", '{"RUB":2,"JPY":0}')
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_INSTALLED", "shipping:merchant-delivery@0.1.0.dev1")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_SHOPS", json.dumps({tenant: ["shipping:merchant-delivery"]}))
    monkeypatch.setenv("CHECKOUT_PROVIDER_ENCRYPTION_KEY", urlsafe_b64encode(bytes(range(32))).decode())
    terms = publish(tenant, configured_sale())
    tokens = [token_urlsafe(32) for _ in range(2)]
    users = []
    addresses = []
    with session_scope(tenant_id=tenant) as session:
        for index, token in enumerate(tokens):
            user = session.scalar(text("INSERT INTO users (email,is_confirmed) VALUES (:email,true) RETURNING id"),
                                  {"email": f"merchant-{tenant}-{index}@example.test"})
            users.append(user)
            AccessTokensRepository(session).create(user, token, datetime.now(timezone.utc) + timedelta(minutes=5))
            addresses.append(session.scalar(text("""
                INSERT INTO user_addresses (tenant_id, user_id, display, country, city, street, house, meta)
                VALUES (:tenant, :user, 'Noncanonical display', 'RU', 'Новосибирск', 'Тестовая', '1',
                        '{"locality":"Посторонняя зона"}')
                RETURNING id
            """), {"tenant": tenant, "user": user}))
        session.execute(text("INSERT INTO seller_memberships (tenant_id,user_id,role) VALUES (:tenant,:user,'owner')"),
                        {"tenant": tenant, "user": users[0]})
        session.execute(text("UPDATE stocks SET qty=12 WHERE offer_id=:offer"), {"offer": offer})
    buyer, other = ({**host, "Authorization": f"Bearer {token}"} for token in tokens)
    try:
        yield client, tenant, offer, host, foreign, buyer, other, addresses, terms
    finally:
        with session_scope(tenant_id=tenant) as session:
            for name in ("checkout_adapter_quotes", "checkout_adapter_profiles"):
                session.execute(text(f"DELETE FROM {name} WHERE tenant_id=:tenant"), {"tenant": tenant})


def configure(merchant, *, country="RU", currency="RUB", locality="Новосибирск", fee=42599, threshold=150000):
    client, tenant, _, _, _, buyer, *_ = merchant
    identity = uuid4()
    response = client.put(f"/internal/v1/seller/shops/{tenant}/checkout-adapters/{identity}", headers=buyer, json={
        "expected_version": None, "kind": "shipping", "adapter_id": MERCHANT, "adapter_version": "0.1.0.dev1",
        "country": country, "currency": currency, "secrets": {},
        "settings": {"zone-locality": locality, "fee-minor-units": fee, "free-from-minor-units": threshold,
                     "min-days": 1, "max-days": 2},
    })
    assert response.status_code == 200, response.text
    return {"profile_id": str(identity), "profile_version": response.json()["version"], "method_id": "door"}


def price(tenant, offer, amount, currency):
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("UPDATE prices SET amount=:amount,currency=:currency WHERE offer_id=:offer"),
                        {"offer": offer, "amount": amount, "currency": currency})


def order_body(offer, quote, terms):
    return {"items": [{"offer_id": offer, "qty": 1, "price": "0.01"}], "total": "0.01",
            "fulfillment_method": "carrier", "shipping_quote_id": quote,
            "sale_terms_acceptance": {"version": terms}}


def test_merchant_quote_uses_owned_address_and_exact_server_subtotal(merchant):
    client, tenant, offer, host, foreign, buyer, other, (address, foreign_buyer_address), terms = merchant
    choice = configure(merchant)
    request = {**choice, "destination": {"address_id": address}, "items": [{"offer_id": offer, "qty": 1}]}
    endpoint = FRONT + "/shipping/quotes"
    assert client.post(endpoint, headers=host, json=request).status_code == 401
    assert client.post(endpoint, headers=other, json=request).status_code == 404
    assert client.post(endpoint, headers=buyer, json={**request, "destination": {"address_id": foreign_buyer_address}}).status_code == 404
    other_shop = client.post(endpoint, headers={**buyer, **foreign}, json=request)
    assert other_shop.status_code == 503
    assert other_shop.json()["error"]["code"] == "checkout_adapter_profile_unavailable"
    assert client.post(endpoint, headers=buyer, json={**request, "destination": "Новосибирск"}).status_code == 422
    assert client.post(endpoint, headers=buyer, json={**request, "subtotal_money": {"currency": "RUB", "minor_units": 0}}).status_code == 422
    listed = client.get(FRONT, headers=buyer).json()["choices"]
    assert listed[0]["address_source"] == "saved_account"
    assert client.get(FRONT, headers=host).json()["choices"] == []

    price(tenant, offer, Decimal("1499.99"), "RUB")
    before = client.post(endpoint, headers=buyer, json=request)
    assert before.status_code == 200, before.text
    paid = before.json()
    assert paid["money"] == {"currency": "RUB", "minor_units": 42599, "scale": 2}
    assert paid["total_money"]["minor_units"] == 192598
    assert paid["eta"] == {"min_days": 1, "max_days": 2}
    assert paid["parcels"] == [] and "Тестовая" not in before.text
    price(tenant, offer, Decimal("1500.00"), "RUB")
    stale = client.post(ORDERS, headers=buyer, json=order_body(offer, paid["quote_id"], terms))
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "checkout_shipping_quote_price_changed"

    free = client.post(endpoint, headers=buyer, json=request)
    assert free.status_code == 200, free.text
    assert free.json()["money"]["minor_units"] == 0
    body = order_body(offer, free.json()["quote_id"], terms)
    assert client.post(ORDERS, headers=other, json=body).status_code == 409
    assert client.post(ORDERS, headers=buyer, json={**body, "recipient_address": "override"}).status_code == 409
    assert client.post(ORDERS, headers=buyer, json={**body, "shipping_address_id": foreign_buyer_address}).status_code == 422
    headers = {**buyer, "Idempotency-Key": "merchant-free-order"}
    order = client.post(ORDERS, headers=headers, json=body)
    assert order.status_code == 201, order.text
    saved = order.json()
    assert saved["total"] == 1500 and saved["shipping_address_id"] == address
    with session_scope(tenant_id=tenant) as session:
        shipping = session.scalar(text("SELECT shipping FROM order_deliveries WHERE tenant_id=:tenant AND order_id=:order"),
                                  {"tenant": tenant, "order": saved["id"]})
        assert shipping["method"] == "delivery" and shipping["fee"] == "0.00"
        assert shipping["address"] == {"display": "RU, Новосибирск, Тестовая 1"}
        assert session.scalar(text("SELECT count(*) FROM checkout_adapter_operations WHERE order_id=:order"),
                              {"order": saved["id"]}) == 0
        session.execute(text("UPDATE user_addresses SET street='Новое название' WHERE id=:id"), {"id": address})
    detail = client.get(f"/api/v1/seller/shops/{tenant}/orders/detail", headers=buyer, params={"order_id": saved["id"]})
    assert detail.status_code == 200 and detail.json()["money"] == {"currency": "RUB", "minor_units": 150000, "scale": 2}
    assert detail.json()["shipping"]["money"] == {"currency": "RUB", "minor_units": 0, "scale": 2}
    repeated = client.post(ORDERS, headers=headers, json=body)
    assert repeated.status_code == 201 and repeated.json()["id"] == saved["id"]
    seller = f"/internal/v1/seller/shops/{tenant}/checkout-adapters/orders/{saved['id']}/shipments"
    assert client.post(seller, headers=buyer).status_code == 404


def test_address_edits_and_out_of_zone_cannot_reuse_quote_with_jpy(merchant, monkeypatch):
    client, tenant, offer, _, foreign, buyer, other, (address, _), terms = merchant
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("UPDATE user_addresses SET country='JP',city='東京' WHERE id=:id"), {"id": address})
    price(tenant, offer, Decimal("1200"), "JPY")
    choice = configure(merchant, country="JP", currency="JPY", locality="東京", fee=120, threshold=2000)
    request = {**choice, "destination": {"address_id": address}, "items": [{"offer_id": offer, "qty": 1}]}
    endpoint = FRONT + "/shipping/quotes"
    result = client.post(endpoint, headers=buyer, json=request)
    assert result.status_code == 200, result.text
    assert result.json()["money"] == {"currency": "JPY", "minor_units": 120, "scale": 0}
    assert result.json()["total_money"]["minor_units"] == 1320
    fresh = client.post(endpoint, headers=buyer, json=request)
    assert fresh.status_code == 200, fresh.text
    ordered = client.post(ORDERS, headers=buyer, json=order_body(offer, fresh.json()["quote_id"], terms))
    assert ordered.status_code == 201, ordered.text
    order_id = ordered.json()["id"]
    with monkeypatch.context() as policy:
        policy.setenv("CHECKOUT_ADAPTERS_V1_CURRENCY_SCALES", '{"JPY":2}')
        policy.delenv("CHECKOUT_ADAPTERS_V1")
        detail = client.get(f"/api/v1/seller/shops/{tenant}/orders/detail", headers=buyer, params={"order_id": order_id})
        assert detail.status_code == 200, detail.text
        assert detail.json()["money"] == {"currency": "JPY", "minor_units": 1320, "scale": 0}
        assert detail.json()["shipping"]["money"] == {"currency": "JPY", "minor_units": 120, "scale": 0}
        orders_path = f"/api/v1/seller/shops/{tenant}/orders"
        listed = client.get(orders_path, headers=buyer, params={"channel": "web"})
        assert listed.status_code == 200 and len(listed.json()) == 1, listed.text
        summary = listed.json()[0]
        assert summary["id"] == order_id and summary["currency"] == "JPY"
        assert summary["money"] == detail.json()["money"]
        assert summary["shipping"]["money"] == detail.json()["shipping"]["money"]
        history_url = "/api/v1/account/orders?limit=50"
        buyer_url = f"/api/v1/orders/{order_id}"
        history = client.get(history_url, headers=buyer)
        single = client.get(buyer_url, headers=buyer)
        assert history.status_code == single.status_code == 200
        assert history.headers["Cache-Control"] == single.headers["Cache-Control"] == "private, no-store"
        assert single.json()["payment_status"] is None
        assert single.json()["currency"] == history.json()[0]["currency"] == "JPY"
        assert single.json()["money"] == history.json()[0]["money"] == detail.json()["money"]
        private_fields = {"shipping", "reserved_currency", "payment_id", "merchant_address"}
        assert private_fields.isdisjoint(single.json()) and private_fields.isdisjoint(history.json()[0])
        assert single.headers["X-Sale-Terms-Version"] == terms
        assert client.get(buyer_url, headers=other).status_code == 404
        assert client.get(buyer_url, headers={**buyer, **foreign}).status_code == 404
        assert client.get(history_url, headers=other).json() == []
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("UPDATE user_addresses SET city='大阪' WHERE id=:id"), {"id": address})
    rejected = client.post(ORDERS, headers=buyer, json=order_body(offer, result.json()["quote_id"], terms))
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "checkout_shipping_quote_address_changed"
    zone = client.post(endpoint, headers=buyer, json=request)
    assert zone.status_code == 422 and zone.json()["error"]["code"] == "shipping_destination_out_of_zone"
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("DELETE FROM user_addresses WHERE id=:id"), {"id": address})
    missing = client.post(endpoint, headers=buyer, json=request)
    assert missing.status_code == 404
    deleted = client.post(ORDERS, headers=buyer, json=order_body(offer, result.json()["quote_id"], terms))
    assert deleted.status_code == 409 and deleted.json()["error"]["code"] == "shipping_quote_invalid"
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT count(*) FROM orders WHERE tenant_id=:tenant"), {"tenant": tenant}) == 1


def test_seller_settings_expose_only_admitted_server_currency_scales(merchant, monkeypatch):
    client, tenant, _, _, _, buyer, other, *_ = merchant
    url = f"/internal/v1/seller/shops/{tenant}/checkout-adapters"
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_CURRENCY_SCALES", '{"JPY":0,"RUB":2,"EUR":"2","CAD":2}')
    response = client.get(url, headers=buyer)
    assert response.status_code == 200 and response.json()["currency_scales"] == {"JPY": 0, "RUB": 2}
    assert client.get(url, headers=other).status_code in {403, 404}

    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_CURRENCY_SCALES", '{"JPY":false,"RUB":-1,"EUR":3}')
    assert client.get(url, headers=buyer).json()["currency_scales"] == {}
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_SHOPS", "{}")
    assert client.get(url, headers=buyer).json()["currency_scales"] == {}


def test_regular_buyer_history_and_detail_keep_the_previous_shape(merchant):
    client, _, offer, _, _, buyer, _, _, terms = merchant
    ordered = client.post(ORDERS, headers=buyer, json={
        "items": [{"offer_id": offer, "qty": 1}],
        "fulfillment_method": "pickup", "sale_terms_acceptance": {"version": terms},
    })
    assert ordered.status_code == 201, ordered.text
    history = client.get("/api/v1/account/orders", headers=buyer).json()[0]
    detail = client.get(f"/api/v1/orders/{ordered.json()['id']}", headers=buyer).json()
    assert history["currency"] is None and detail["currency"] is None
    assert "money" not in history and "money" not in detail
