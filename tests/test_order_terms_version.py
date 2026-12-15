import json
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from src.core.api.sale_terms import SaleTermsRepository, ShopSaleSettings
from src.core.db import session_scope

from test_agent_checkout import PREFIX, checkout
from test_checkout_stock_reservations import buy
from test_payment_reconciliation import runtime_role
from test_saas_order_checkout import ORDERS, order_body, storefront
from test_sale_terms_acceptance import configured_sale
from test_storefront_order_payment import GUEST_SESSION


VERSION_HEADER = "X-Sale-Terms-Version"


def publish_terms(shop, previous=None):
    settings = configured_sale()
    if previous is not None:
        settings["documents"]["offer"] = "https://example.test/offer-v2"
    with session_scope(tenant_id=shop) as session:
        terms = SaleTermsRepository(session, shop)
        return terms.publish(ShopSaleSettings.model_validate(settings), previous).version


def assert_private_version(response, version):
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers.get(VERSION_HEADER) == version


def assert_no_version(response, status):
    assert response.status_code == status, response.text
    assert VERSION_HEADER not in response.headers


def fail_acceptance_read(*args, **kwargs):
    raise HTTPException(503, detail="synthetic acceptance read failure")


@pytest.mark.parametrize("channel", ["web", "agent"])
def test_buyer_order_returns_recorded_terms_version(storefront, runtime_role, monkeypatch, channel):
    client, shop, offer, host, foreign, integration, buyer_token = storefront
    buyer = {**host, "Authorization": f"Bearer {buyer_token}"}
    legacy_id = uuid4().hex
    with session_scope(tenant_id=shop) as session:
        session.execute(text("""
            INSERT INTO orders (tenant_id, id, status, channel, user_id)
            VALUES (:shop, :id, 'new', 'web', '123')
        """), {"shop": shop, "id": legacy_id})
    first = publish_terms(shop)
    accepted = {"sale_terms_acceptance": {"version": first}}

    if channel == "web":
        order = client.post(ORDERS, headers=buyer, json={**order_body(offer), **accepted, "fulfillment_method": "pickup"})
        assert order.status_code == 201 and order.headers[VERSION_HEADER] == first
        order_id = order.json()["id"]
    else:
        grant = client.post(f"{PREFIX}/grants", headers=buyer)
        assert grant.status_code == 201, grant.text
        agent = {**host, "Authorization": f"Bearer {grant.json()['agent_token']}"}
        quoted = client.post(f"{PREFIX}/quotes", headers=agent, json={"items": [{"offer_id": offer, "qty": 1}]})
        assert quoted.status_code == 201, quoted.text
        quote_url = f"{PREFIX}/quotes/{quoted.json()['id']}"
        confirmed = client.post(quote_url + "/confirm", headers=buyer, json=accepted)
        assert confirmed.status_code == 200 and confirmed.headers[VERSION_HEADER] == first
        assert confirmed.headers["Cache-Control"] == "no-store"
        order = buy(client, (quote_url, agent))
        assert_no_version(order, 200)
        order_id = order.json()["order_id"]
        assert_no_version(client.get(f"{ORDERS}/{order_id}", headers=agent), 401)

    path = f"{ORDERS}/{order_id}"
    initial = client.get(path, headers=buyer)
    assert_private_version(initial, first)
    current = publish_terms(shop, first)
    assert current != first
    assert client.get("/api/v1/meta/sale-terms", headers=host).json()["version"] == current

    reread = client.get(path, headers=buyer)
    assert_private_version(reread, first)
    assert reread.json() == initial.json()
    if channel == "agent":
        assert client.get(quote_url, headers=buyer).headers[VERSION_HEADER] == first
    assert_private_version(client.get(f"{ORDERS}/{legacy_id}", headers=buyer), None)
    assert_no_version(client.get("/api/v1/account/orders", headers=buyer), 200)

    for rejected, expected in (
        (host, 401), ({**host, **integration}, 401),
        ({**buyer, "Authorization": f"Bearer {buyer_token.replace('buyer-123-', 'expired-', 1)}"}, 401),
        ({**buyer, "Authorization": f"Bearer {buyer_token.replace('buyer-123-', 'buyer-456-', 1)}"}, 404),
        ({**buyer, **foreign}, 404),
    ):
        assert_no_version(client.get(path, headers=rejected), expected)

    monkeypatch.setattr(SaleTermsRepository, "find", fail_acceptance_read)
    assert_no_version(client.get(path, headers=buyer), 503)


def test_guest_order_returns_recorded_terms_version(storefront, runtime_role, monkeypatch):
    client, shop, offer, host, foreign_host, integration, _ = storefront
    foreign_shop = f"other-{shop}"
    foreign_key = uuid4().hex
    legacy_id = uuid4().hex
    email = "guest@example.com"
    with session_scope(tenant_id=foreign_shop) as session:
        session.execute(text("INSERT INTO api_keys (key, role, tenant_id) VALUES (:key, 'readwrite', :shop)"),
                        {"key": foreign_key, "shop": foreign_shop})
    with session_scope(tenant_id=shop) as session:
        session.execute(text("""
            INSERT INTO orders (tenant_id, id, status, channel, guest_email)
            VALUES (:shop, :id, 'new', 'web', :email)
        """), {"shop": shop, "id": legacy_id, "email": email})

    first = publish_terms(shop)
    order = client.post(ORDERS, headers=host, json={
        **order_body(offer), "guest_email": email, "fulfillment_method": "pickup",
        "sale_terms_acceptance": {"version": first},
    })
    assert order.status_code == 201, order.text
    assert order.headers[VERSION_HEADER] == first and order.json()["user_id"] is None
    order_id = order.json()["id"]

    def guest_link(subject):
        reply = client.post(f"/api/v1/guest-orders/{subject}/access-link", headers={**host, **integration},
                            json={"order_id": subject, "email": email})
        assert_no_version(reply, 200)
        return {"token": reply.json()["access_token"]}

    auth = {**host, **integration}
    path = f"/api/v1/guest-orders/{order_id}"
    guest_token, legacy_token = guest_link(order_id), guest_link(legacy_id)
    initial = client.get(path, params=guest_token, headers=auth)
    assert_private_version(initial, first)
    current = publish_terms(shop, first)
    assert current != first
    assert client.get("/api/v1/meta/sale-terms", headers=host).json()["version"] == current
    reread = client.get(path, params=guest_token, headers=auth)
    assert_private_version(reread, first)
    assert reread.json() == initial.json()
    assert_private_version(client.get(f"/api/v1/guest-orders/{legacy_id}", params=legacy_token, headers=auth), None)

    assert_no_version(client.get(path, params=guest_token, headers=host), 401)
    assert_no_version(client.get(path, headers=auth), 422)
    assert_no_version(client.get(path, params={"token": "invalid"}, headers=auth), 401)
    assert_no_version(client.get(path, params=legacy_token, headers=auth), 401)
    foreign = {**foreign_host, "Authorization": f"Bearer {foreign_key}", "X-Tenant-Id": shop}
    assert_no_version(client.get(path, params=guest_token, headers=foreign), 404)

    with monkeypatch.context() as patch:
        patch.setattr(SaleTermsRepository, "find", fail_acceptance_read)
        assert_no_version(client.get(path, params=guest_token, headers=auth), 503)
    with session_scope(tenant_id=shop) as session:
        session.execute(text("""
            UPDATE guest_order_access SET expires_at = now() - interval '1 minute' WHERE order_id=:order
        """), {"order": order_id})
    assert_no_version(client.get(path, params=guest_token, headers=auth), 401)
    with session_scope(tenant_id=shop) as session:
        session.execute(text("DELETE FROM guest_order_access WHERE order_id IN (:order, :legacy)"),
                        {"order": order_id, "legacy": legacy_id})


@pytest.mark.parametrize("access", ["buyer", "guest_session"])
def test_payment_return_reads_recorded_terms_without_changing_checkout(storefront, runtime_role, monkeypatch, access):
    client, shop, offer, host, foreign, integration, buyer_token = storefront
    buyer = {**host, "Authorization": f"Bearer {buyer_token}"}
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({shop: {"provider": "dev"}}))
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE stocks SET qty = 2 WHERE offer_id=:offer"), {"offer": offer})

    def create_for_return(terms):
        # The storefront recovers this per-order session from its cookie and forwards it to Core.
        actor = buyer if access == "buyer" else {**host, GUEST_SESSION: token_urlsafe(32)}
        created = client.post(ORDERS, headers=actor, json={**order_body(offer), **terms})
        assert created.status_code == 201, created.text
        if access == "guest_session":
            assert created.headers[GUEST_SESSION] == actor[GUEST_SESSION]
        return created.json()["id"], actor

    legacy_id, legacy_actor = create_for_return({})
    first = publish_terms(shop)
    order_id, actor = create_for_return({
        "fulfillment_method": "pickup", "sale_terms_acceptance": {"version": first},
    })
    path = f"{ORDERS}/{order_id}/checkout/payment"
    current = publish_terms(shop, first)
    assert current != first
    assert_private_version(client.get(f"{ORDERS}/{legacy_id}/checkout/payment", headers=legacy_actor), None)

    for rejected, expected in (
        (host, 401), ({**host, **integration}, 401), ({**actor, **foreign, "X-Tenant-Id": shop}, 404),
        ({**host, GUEST_SESSION: token_urlsafe(32)}, 404),
        ({**host, "Authorization": f"Bearer {buyer_token.replace('buyer-123-', 'buyer-456-', 1)}"}, 404),
        ({**host, "Authorization": f"Bearer {buyer_token.replace('buyer-123-', 'expired-', 1)}"}, 401),
    ):
        assert_no_version(client.get(path, headers=rejected), expected)
    if access == "guest_session":
        assert_no_version(client.get(path, headers=legacy_actor), 404)
        assert_no_version(client.get(path, headers=buyer), 404)

    # A new return request only supplies the shop and the already established credentials.
    before = client.get(path, headers=actor)
    assert_private_version(before, first)
    assert before.json()["payment_status"] == "not_started" and before.json()["payment_id"] is None
    with monkeypatch.context() as patch:
        patch.setattr(SaleTermsRepository, "find", fail_acceptance_read)
        assert_no_version(client.get(path, headers=actor), 503)
        started = client.post(path, headers=actor)
        assert_no_version(started, 200)
    paid = started.json()
    assert paid["payment_status"] == "requires_action" and paid["payment_id"]
    after = client.get(path, headers=actor)
    assert_private_version(after, first)
    assert after.json() == paid

    if access == "guest_session":
        with session_scope(tenant_id=shop) as session:
            session.execute(text("""
                UPDATE agent_stock_reservations SET guest_session_expires_at = now() - interval '1 minute'
                WHERE tenant_id=:shop AND order_id=:order
            """), {"shop": shop, "order": order_id})
        assert_no_version(client.get(path, headers=actor), 404)
