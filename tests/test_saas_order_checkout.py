import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest
from sqlalchemy import text

from src.core.api.sale_terms import SaleTermsRepository, ShopSaleSettings
from src.core.db import session_scope
from src.core.payments.receipts import ReceiptConfig, load_receipt, reserve_receipt
from src.core.services.agent_stock_cleanup import cleanup_agent_stock_once

from test_agent_checkout import PREFIX, checkout
from test_checkout_stock_reservations import assert_public_stock, buy, expire, state
from test_sale_terms_acceptance import configured_sale


ORDERS = "/api/v1/orders"
INTENTS = "/api/v1/payments/intents"


@pytest.fixture
def storefront(checkout, monkeypatch):
    client, shop, offer, marker = checkout
    other = f"other-{shop}"
    host, other_host = f"{shop}.example.test", f"{other}.example.test"
    key = f"integration-{marker}"
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({host: shop, other_host: other}))
    monkeypatch.setenv("AGENT_PAYMENT_PROVIDER", "dev")
    monkeypatch.delenv("AGENT_TENANT_PAYMENT_CONFIG", raising=False)
    with session_scope() as session:
        for tenant in (shop, other):
            session.execute(text("INSERT INTO tenants (id, name) VALUES (:id, :id)"), {"id": tenant})
        session.execute(text("""
            INSERT INTO api_keys (key, role, tenant_id) VALUES (:key, 'readwrite', :shop)
        """), {"key": key, "shop": shop})
        session.execute(text("UPDATE stocks SET qty = 1 WHERE offer_id = :offer"), {"offer": offer})

    try:
        yield client, shop, offer, {"Host": host}, {"Host": other_host}, {
            "Authorization": f"Bearer {key}",
        }, f"buyer-123-{marker}"
    finally:
        for tenant in (shop, other):
            with session_scope(tenant_id=tenant) as session:
                for table in ("payments", "order_items", "orders", "store_sale_terms", "api_keys"):
                    session.execute(text(f"DELETE FROM {table} WHERE tenant_id = :tenant"), {"tenant": tenant})
                session.execute(text("DELETE FROM tenants WHERE id = :tenant"), {"tenant": tenant})


def order_body(offer):
    return {"items": [{"offer_id": offer, "qty": 1, "price": 0.01}], "total": 0.01}


def test_configured_delivery_is_priced_and_snapshotted_by_core(storefront):
    client, shop, offer, guest, _, _, _ = storefront
    settings = configured_sale()
    with session_scope(tenant_id=shop) as session:
        terms = SaleTermsRepository(session, shop)
        first = terms.publish(ShopSaleSettings.model_validate(settings), None)
        session.execute(text("UPDATE stocks SET qty = 4 WHERE offer_id = :offer"), {"offer": offer})
        session.execute(text("UPDATE prices SET currency = 'RUB' WHERE offer_id = :offer"), {"offer": offer})
    body = {**order_body(offer), "guest_email": "buyer@example.com", "sale_terms_acceptance": {"version": first.version}}
    assert client.post(ORDERS, headers=guest, json=body).status_code == 409
    assert client.post(ORDERS, headers=guest, json={**body, "fulfillment_method": "delivery"}).status_code == 422
    delivery = {**body, "fulfillment_method": "delivery", "shipping": {
        "address": {"display": "Адрес покупателя"}, "fee": "0.00",
    }}
    headers = {**guest, "Idempotency-Key": "delivery"}
    created = client.post(ORDERS, headers=headers, json=delivery)
    assert created.status_code == 201, created.text
    headers["X-Guest-Order-Session"] = created.headers["X-Guest-Order-Session"]
    order_id = created.json()["id"]
    assert created.json()["total"] == 269.99

    fields = {"tenant": shop, "order": order_id}
    with session_scope(tenant_id=shop) as session:
        terms = SaleTermsRepository(session, shop)
        next_settings = {**settings, "shipping": {"pickup": "Новый пункт выдачи"}}
        current = terms.publish(ShopSaleSettings.model_validate(next_settings), first.version)
        assert terms.find(order_id=order_id).settings == settings
        assert session.scalar(text("SELECT shipping FROM order_deliveries WHERE tenant_id=:tenant AND order_id=:order"), fields) == {
            "method": "delivery", "fee": "250.00", "address": {"display": "Адрес покупателя"}, "meta": {},
        }
        receipt_args = dict(tenant_id=shop, order_id=order_id, payment_id="fee-" + order_id)
        with pytest.raises(ValueError, match="receipt_data_unavailable"):
            reserve_receipt(session, ReceiptConfig(1, "commodity", "full_payment"),
                            total=Decimal("269.99"), currency="RUB", **receipt_args)
        reserve_receipt(session, ReceiptConfig(1, "commodity", "full_payment", delivery_vat_code=2),
                        total=Decimal("269.99"), currency="RUB", **receipt_args)
        item = load_receipt(session, **receipt_args)["items"][1]
        assert (item["payment_subject"], item["vat_code"], item["amount"]["value"]) == ("service", 2, "250.00")
    assert client.post(ORDERS, headers=headers, json=delivery).json() == {**created.json(), "guest_email": None}
    assert client.post(ORDERS, headers=guest, json=delivery).status_code == 409

    pickup = {**body, "fulfillment_method": "pickup", "sale_terms_acceptance": {"version": current.version}}
    taken = client.post(ORDERS, headers=guest, json=pickup)
    assert taken.status_code == 201, taken.text
    assert taken.json()["total"] == 19.99
    with session_scope(tenant_id=shop) as session:
        assert session.scalar(text("SELECT shipping FROM order_deliveries WHERE tenant_id=:tenant AND order_id=:order"), {
            "tenant": shop, "order": taken.json()["id"],
        })["address"]["display"] == "Новый пункт выдачи"


def test_agent_respects_pickup_settings_and_published_version(storefront):
    client, shop, offer, guest, _, _, buyer_token = storefront
    buyer = {**guest, "Authorization": f"Bearer {buyer_token}"}
    issued = client.post(f"{PREFIX}/grants", headers=buyer)
    agent = {**guest, "Authorization": f"Bearer {issued.json()['agent_token']}"}
    settings = configured_sale()
    with session_scope(tenant_id=shop) as session:
        terms = SaleTermsRepository(session, shop)
        first = terms.publish(ShopSaleSettings.model_validate(settings), None)
    body = {"items": [{"offer_id": offer, "qty": 1}]}
    quote = client.post(f"{PREFIX}/quotes", headers=agent, json=body)
    assert quote.status_code == 201, quote.text
    url = f"{PREFIX}/quotes/{quote.json()['id']}"
    confirmed = client.post(url + "/confirm", headers=buyer, json={"sale_terms_acceptance": {"version": first.version}})
    assert confirmed.status_code == 200, confirmed.text
    with session_scope(tenant_id=shop) as session:
        terms = SaleTermsRepository(session, shop)
        settings["shipping"]["pickup"] = None
        terms.publish(ShopSaleSettings.model_validate(settings), first.version)
    stale = buy(client, (url, agent))
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "sale_terms_acceptance_required"
    disabled = client.post(f"{PREFIX}/quotes", headers=agent, json=body)
    assert disabled.status_code == 409, disabled.text


def test_guest_checkout_records_server_terms_and_replays_original_order(storefront):
    client, shop, offer, guest, other_shop, _, _ = storefront
    with session_scope(tenant_id=shop) as session:
        session.execute(text("""
            INSERT INTO store_sale_terms (tenant_id, version, document_url)
            VALUES (:shop, 'v1', 'https://example.test/terms')
        """), {"shop": shop})

    body = {
        **order_body(offer),
        "status": "paid",
        "channel": "import",
        "guest_email": "guest@example.test",
        "shipping": {"address": {"display": "Synthetic address"}},
    }
    headers = {**guest, "Idempotency-Key": "guest-checkout", "X-User-Id": "123"}
    assert client.post(ORDERS, headers=headers, json=body).status_code == 409
    body["sale_terms_acceptance"] = {"tenantId": shop, "version": "v1"}
    first = client.post(ORDERS, headers=headers, json=body)
    assert first.status_code == 201, first.text
    headers["X-Guest-Order-Session"] = first.headers["X-Guest-Order-Session"]
    result = first.json()
    order_id = result["id"]
    assert first.headers["X-Sale-Terms-Version"] == "v1"
    assert (result["status"], result["channel"], result["user_id"]) == ("new", "web", None)
    assert (result["total"], result["currency"]) == (19.99, "EUR")
    assert result["items"] == [{"offer_id": offer, "qty": 1, "price": 19.99, "total": 19.99}]
    assert tuple(state(order_id)) == ("held", 1, 1, shop)

    with session_scope(tenant_id=shop) as session:
        assert session.scalar(text("""
            SELECT shipping->'address'->>'display' FROM order_deliveries
            WHERE tenant_id = :shop AND order_id = :id
        """), {"shop": shop, "id": order_id}) == "Synthetic address"
        assert session.scalar(text("""
            SELECT version FROM sale_terms_acceptances WHERE tenant_id = :shop AND order_id = :id
        """), {"shop": shop, "id": order_id}) == "v1"
        session.execute(text("UPDATE prices SET amount = 40, currency = 'RUB' WHERE offer_id = :offer"), {
            "offer": offer,
        })
        session.execute(text("UPDATE store_sale_terms SET version = 'v2' WHERE tenant_id = :shop"), {
            "shop": shop,
        })

    body["total"] = body["items"][0]["price"] = 2
    repeated = client.post(ORDERS, headers=headers, json=body)
    assert repeated.status_code == 201, repeated.text
    assert repeated.json() == {**result, "guest_email": None}
    assert repeated.headers["X-Sale-Terms-Version"] == "v1"
    assert tuple(state(order_id)) == ("held", 1, 1, shop)
    assert client.post(ORDERS, headers=headers, json={**body, "guest_email": "other@example.test"}).status_code == 409
    foreign = client.post(ORDERS, headers={**other_shop, "X-Tenant-Id": shop}, json=order_body(offer))
    assert foreign.status_code == 422, foreign.text


def test_guest_and_agent_compete_for_the_last_unit(storefront):
    client, shop, offer, guest, _, _, buyer_token = storefront
    buyer = {**guest, "Authorization": f"Bearer {buyer_token}"}
    granted = client.post(f"{PREFIX}/grants", headers=buyer)
    assert granted.status_code == 201, granted.text
    agent = {**guest, "Authorization": f"Bearer {granted.json()['agent_token']}"}
    quoted = client.post(f"{PREFIX}/quotes", headers=agent, json={"items": [{"offer_id": offer, "qty": 1}]})
    assert quoted.status_code == 201, quoted.text
    quote_url = f"{PREFIX}/quotes/{quoted.json()['id']}"
    confirmed = client.post(f"{quote_url}/confirm", headers=buyer)
    assert confirmed.status_code == 200, confirmed.text

    barrier = Barrier(2)

    def checkout_guest():
        barrier.wait(timeout=10)
        return client.post(ORDERS, headers=guest, json=order_body(offer))

    def checkout_agent():
        barrier.wait(timeout=10)
        return buy(client, (quote_url, agent))

    with ThreadPoolExecutor(max_workers=2) as pool:
        guest_future = pool.submit(checkout_guest)
        agent_future = pool.submit(checkout_agent)
        ordinary, delegated = guest_future.result(), agent_future.result()

    assert (ordinary.status_code, delegated.status_code) in {(201, 409), (422, 200)}, (
        ordinary.text, delegated.text,
    )
    order_id = ordinary.json()["id"] if ordinary.status_code == 201 else delegated.json()["order_id"]
    assert tuple(state(order_id)) == ("held", 1, 1, shop)
    product = offer.removeprefix("offer-")
    assert_public_stock(client, guest, product, offer, 0)
    expire(order_id)
    cleanup_agent_stock_once()
    assert tuple(state(order_id)) == ("expired", 1, 1, shop)
    assert_public_stock(client, guest, product, offer, 1)
    next_order = client.post(ORDERS, headers=guest, json=order_body(offer))
    assert next_order.status_code == 201, next_order.text


def test_explicit_order_id_cannot_be_replayed_with_an_unbound_key(storefront):
    client, shop, offer, guest, _, _, _ = storefront
    body = {**order_body(offer), "id": f"order-{shop}"}
    original = client.post(ORDERS, headers={**guest, "Idempotency-Key": "original"}, json=body)
    assert original.status_code == 201, original.text
    session = {"X-Guest-Order-Session": original.headers["X-Guest-Order-Session"]}
    repeated = client.post(ORDERS, headers={**guest, **session, "Idempotency-Key": "original"}, json=body)
    assert repeated.status_code == 201, repeated.text
    assert repeated.json() == original.json()
    unbound = client.post(ORDERS, headers={**guest, "Idempotency-Key": "unbound"}, json=body)
    assert unbound.status_code == 409, unbound.text


@pytest.mark.parametrize(("payment_status", "reservation_state", "physical"), [
    ("succeeded", "consumed", 0), ("cancelled", "released", 1),
])
def test_payment_settles_guest_stock_once(storefront, payment_status, reservation_state, physical):
    client, shop, offer, guest, _, integration, _ = storefront
    order = client.post(ORDERS, headers=guest, json=order_body(offer))
    assert order.status_code == 201, order.text
    order_id = order.json()["id"]
    payment = client.post(INTENTS, headers=integration, json={
        "order_id": order_id, "amount": 1, "currency": "USD",
    })
    assert payment.status_code == 201, payment.text
    assert (payment.json()["amount"], payment.json()["currency"]) == (19.99, "EUR")
    for _ in range(2):
        notification = client.post("/api/v1/payments/webhook/dev", headers=integration, json={
            "payment_id": payment.json()["id"], "status": payment_status,
        })
        assert notification.status_code == 200, notification.text
        assert tuple(state(order_id)) == (reservation_state, 1, physical, shop)


def test_integration_order_keeps_imported_amount(storefront):
    client, shop, offer, _, _, integration, _ = storefront
    order = client.post(ORDERS, headers=integration, json=order_body(offer))
    assert order.status_code == 201, order.text
    assert order.json()["total"] == 0.01
    with session_scope(tenant_id=shop) as session:
        assert session.scalar(text("""
            SELECT state FROM agent_stock_reservations WHERE order_id = :id
        """), {"id": order.json()["id"]}) is None
