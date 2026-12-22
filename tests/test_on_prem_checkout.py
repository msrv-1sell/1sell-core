import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from secrets import token_hex, token_urlsafe
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.app import create_app
from src.core.api.orders_create import ON_PREM_GUEST_RESULT_ENDPOINT
from src.core.api.sale_terms import SaleTermsRepository, ShopSaleSettings
from src.core.db import session_scope
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.repositories.agent_stock import AgentStockRepository
from src.core.services.agent_stock_cleanup import cleanup_agent_stock_once

from test_sale_terms_acceptance import configured_sale


pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="DB tests are optional")
PRIVATE = "/internal/on-prem/checkout"
ORDERS = "/api/v1/orders"
SELLER = "/api/v1/seller/shops/default"


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ON_PREM_CHECKOUT_ENABLED", "1")
    monkeypatch.delenv("API_KEYS", raising=False)
    monkeypatch.delenv("TEST_TENANT_ID", raising=False)
    secret = token_hex(32)
    monkeypatch.setenv("ON_PREM_CHECKOUT_SECRET", secret)
    credentials = {}
    with session_scope(tenant_id="default") as session:
        session.execute(text("INSERT INTO tenants (id,name) VALUES ('default','Synthetic shop') ON CONFLICT DO NOTHING"))
        for role in ("seller", "buyer", "stranger"):
            user = session.scalar(text("INSERT INTO users (email, is_confirmed) VALUES (:email,true) RETURNING id"),
                                  {"email": f"{uuid4().hex}@example.com"})
            token = token_urlsafe(32)
            AccessTokensRepository(session).create(user, token, datetime.now(timezone.utc) + timedelta(minutes=10))
            credentials[role] = bearer(token)
            if role == "seller":
                session.execute(text("INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES ('default',:id,'staff')"),
                                {"id": user})
    client = TestClient(create_app())
    external_id = uuid4().hex
    result = client.put(f"{SELLER}/catalog", headers=credentials["seller"], json={
        "external_id": external_id, "title": "Synthetic item", "offer": {"sku": external_id, "price": "19.99", "stock": 1},
    })
    assert result.status_code == 200
    detail = client.get(f"{SELLER}/catalog/detail", headers=credentials["seller"], params={"external_id": external_id})
    assert detail.status_code == 200
    yield client, secret, credentials, detail.json()["variants"][0]["id"]


def attempt(offer, **fields):
    return {"id": f"web-{uuid4().hex}", "items": [{"offer_id": offer, "qty": 1}], **fields}


def submit(client, secret, body, who):
    return client.post(PRIVATE, json=body, headers={
        "X-1sell-Checkout-Secret": secret, "Idempotency-Key": body["id"], **who,
    })


def state(order_id, offer):
    with session_scope(tenant_id="default") as session:
        status = session.scalar(text("SELECT status FROM orders WHERE id=:id AND tenant_id='default'"), {"id": order_id})
        hold = AgentStockRepository(session, "default").get(order_id)
        qty = session.scalar(text("SELECT qty FROM stocks WHERE offer_id=:offer AND warehouse_id='main'"), {"offer": offer})
        payments = session.scalar(text("SELECT count(*) FROM payments WHERE order_id=:id"), {"id": order_id})
        return status, hold.state if hold else None, qty, payments


def expire(order_id):
    with session_scope(tenant_id="default") as session:
        session.execute(text("""
            UPDATE agent_stock_reservations SET expires_at=clock_timestamp() - interval '1 second' WHERE order_id=:id
        """), {"id": order_id})


def test_internal_path_requires_exact_service_configuration_and_buyer_identity(offline, monkeypatch):
    client, secret, who, offer = offline
    body = attempt(offer)
    guest = {"X-Guest-Order-Session": token_urlsafe(32)}
    assert PRIVATE not in client.get("/openapi.json").json()["paths"]
    for flag in (None, "0", "true"):
        if flag is None:
            monkeypatch.delenv("ON_PREM_CHECKOUT_ENABLED")
        else:
            monkeypatch.setenv("ON_PREM_CHECKOUT_ENABLED", flag)
        assert submit(client, secret, body, guest).status_code == 404
    monkeypatch.setenv("ON_PREM_CHECKOUT_ENABLED", "1")
    monkeypatch.setenv("ON_PREM_CHECKOUT_SECRET", "F" * 64)
    assert submit(client, "F" * 64, body, guest).status_code == 404
    monkeypatch.setenv("ON_PREM_CHECKOUT_SECRET", secret)
    assert submit(client, token_hex(32), body, guest).status_code == 404
    assert submit(client, secret, body, {**guest, **bearer("invalid")}).status_code == 401
    assert submit(client, secret, body, {**guest, **who["buyer"]}).status_code == 422
    assert submit(client, secret, body, {}).status_code == 422
    assert submit(client, secret, body, {**guest, "Idempotency-Key": "wrong"}).status_code == 422
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    assert submit(client, secret, body, guest).status_code == 404
    assert state(body["id"], offer) == (None, None, 1, 0)


def test_empty_api_keys_do_not_allow_ordinary_orders_to_skip_the_reserve(offline):
    client, secret, who, offer = offline
    body = attempt(offer, fulfillment_method="pickup")
    key = {"Idempotency-Key": body["id"]}
    guest = {"X-Guest-Order-Session": token_urlsafe(32)}
    for request in (guest, who["buyer"]):
        response = client.post(ORDERS, headers={**key, **request}, json={**body, "channel": "import-052"})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "on_prem_checkout_required"
        assert state(body["id"], offer) == (None, None, 1, 0)
    checkout = submit(client, secret, body, guest)
    assert checkout.status_code == 201
    assert submit(client, secret, body, guest).json() == checkout.json()
    assert state(body["id"], offer) == ("new", "held", 1, 0)


def test_last_available_unit_is_held_exactly_once_and_cancel_releases_it(offline):
    client, secret, who, offer = offline
    buyer = who["buyer"]
    units = [attempt(offer, status="paid", channel="import", total=0.01, fulfillment_method="pickup") for _ in range(2)]
    for body in units:
        body["items"][0]["price"] = .01
    gate = Barrier(2)

    def buy(body):
        gate.wait(timeout=5)
        return submit(client, secret, body, {**buyer, "X-Tenant-Id": "foreign", "X-User-Id": "456"})

    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = [workers.submit(buy, body) for body in units]
        results = [result.result(timeout=15) for result in pending]
    assert sorted(result.status_code for result in results) == [201, 422]
    winner = results.index(next(result for result in results if result.status_code == 201))
    body, result = units[winner], results[winner]
    assert result.headers["X-Tenant-Id"] == "default"
    assert result.json()["status"] == "new" and result.json()["channel"] == "web"
    assert result.json()["total"] == 19.99 and result.json()["items"][0]["price"] == 19.99
    order_id = body["id"]
    assert submit(client, secret, body, buyer).json() == result.json()
    assert submit(client, secret, body, who["stranger"]).status_code == 409
    assert client.get(f"{ORDERS}/{order_id}", headers=who["stranger"]).status_code == 404
    assert client.get(f"{ORDERS}/{order_id}", headers=buyer).status_code == 200
    assert state(order_id, offer) == ("new", "held", 1, 0)
    assert state(units[1 - winner]["id"], offer) == (None, None, 1, 0)
    for _ in range(2):
        assert client.post(f"{ORDERS}/{order_id}/cancel", headers=buyer).json()["status"] == "cancelled"
    assert state(order_id, offer) == ("cancelled", "released", 1, 0)
    assert submit(client, secret, units[1 - winner], buyer).status_code == 201


def test_guest_replay_and_cancel_require_same_session_and_hide_contacts(offline):
    client, secret, who, offer = offline
    body = attempt(offer, guest_email="private@example.com", guest_phone="+10000000000",
                   fulfillment_method="delivery", shipping={"address": {"display": "Manual address"}})
    guest = {"X-Guest-Order-Session": token_urlsafe(32)}
    other = {"X-Guest-Order-Session": token_urlsafe(32)}
    first = submit(client, secret, body, guest)
    assert first.status_code == 201
    assert first.headers["Cache-Control"] == "private, no-store"
    assert first.json()["guest_email"] is None and first.json()["guest_phone"] is None
    assert submit(client, secret, body, guest).json() == first.json()
    wrong = submit(client, secret, body, other)
    assert wrong.status_code == 409 and "private@example.com" not in wrong.text and body["id"] not in wrong.text
    assert submit(client, secret, {**body, "guest_email": "other@example.com"}, guest).status_code == 409
    result = f"/internal/on-prem/orders/{body['id']}/checkout-result"
    assert client.get(result, headers=guest).json()["can_cancel"] is True
    assert client.get(result, headers=other).status_code == 404
    with session_scope(tenant_id="default") as session:
        # A 049 reservation predates the manual-payment snapshot.
        data = {"id": body["id"]}
        session.execute(text("DELETE FROM on_prem_manual_payment_snapshots WHERE tenant_id='default' AND order_id=:id"), data)
        session.execute(text("""
            UPDATE agent_stock_reservations SET checkout_key=replace(checkout_key, 'onprem:manual:', 'onprem:')
            WHERE tenant_id='default' AND order_id=:id
        """), data)
    previous = client.get(result, headers=guest)
    assert previous.status_code == 200 and previous.json()["can_cancel"] is True
    cancellation = f"{ORDERS}/{body['id']}/cancel"
    assert client.post(cancellation, headers=other).status_code == 404
    assert client.post(cancellation, headers=who["stranger"]).status_code == 404
    assert client.post(cancellation, headers=guest).status_code == 200
    assert client.post(cancellation, headers=guest).status_code == 200
    assert state(body["id"], offer) == ("cancelled", "released", 1, 0)
    cancelled = client.get(result, headers=guest)
    assert cancelled.status_code == 200 and cancelled.headers["Cache-Control"] == "private, no-store"
    assert cancelled.json()["status"] == "cancelled" and cancelled.json()["can_cancel"] is False
    assert "private@example.com" not in cancelled.text
    detail = client.get(f"{SELLER}/orders/detail", headers=who["seller"], params={"order_id": body["id"]}).json()
    assert detail["shipping"] == {"method": "delivery", "address": "Manual address", "fee": None}


def test_legacy_recovery_has_atomic_guest_binding_and_no_payment_authority(offline, monkeypatch):
    client, _, who, offer = offline
    monkeypatch.delenv("ON_PREM_CHECKOUT_ENABLED")
    monkeypatch.delenv("ON_PREM_CHECKOUT_SECRET")
    guest = {"X-Guest-Order-Session": token_urlsafe(32)}
    purchase = {**guest, "Idempotency-Key": uuid4().hex}
    body = {"items": [{"offer_id": offer, "qty": 1}], "guest_email": "private@example.com"}
    first = client.post(ORDERS, headers=purchase, json=body)
    assert first.status_code == 201 and first.headers["X-Guest-Order-Session"] == guest["X-Guest-Order-Session"]
    repeated = client.post(ORDERS, headers=purchase, json=body)
    assert repeated.status_code == 201 and repeated.json()["id"] == first.json()["id"]
    assert repeated.headers["X-Guest-Order-Session"] == guest["X-Guest-Order-Session"]
    assert client.post(ORDERS, headers=purchase, json={**body, "total": 20}).status_code == 409
    order_id = first.json()["id"]
    path = f"/internal/on-prem/orders/{order_id}/checkout-result"
    response = client.get(path, headers={**guest, "X-Tenant-Id": "ignored.test"})
    assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store"
    assert response.json() == {
        "id": order_id, "status": "new", "channel": "web", "total": 19.99, "currency": None,
        "created_at": response.json()["created_at"], "items": [{"offer_id": offer, "qty": 1, "price": 19.99, "total": 19.99}],
        "sale_terms_version": None, "can_cancel": False,
    }
    for rejected in ({}, {"X-Guest-Order-Session": token_urlsafe(32)}, {**guest, **who["buyer"]}):
        wrong = client.get(path, headers=rejected)
        assert wrong.status_code == 404 and wrong.json()["error"]["code"] == "checkout_result_not_found"
    assert client.post(f"{ORDERS}/{order_id}/cancel", headers=guest).status_code == 404
    assert state(order_id, offer) == ("new", None, 1, 0)
    previous = client.post(ORDERS, json=body)
    assert previous.status_code == 201 and "X-Guest-Order-Session" not in previous.headers
    base = f"/internal/on-prem/orders/{previous.json()['id']}/checkout-result"
    assert client.get(base, headers=guest).status_code == 404

    with session_scope(tenant_id="default") as session:
        session.execute(text("""
            UPDATE idempotency_keys SET expires_at=now() - interval '1 second'
            WHERE key=:key AND endpoint=:endpoint
        """), {"key": order_id, "endpoint": ON_PREM_GUEST_RESULT_ENDPOINT})
    assert client.get(path, headers=guest).status_code == 404


def test_offline_fulfillment_consumes_stock_and_batch_cannot_bypass_it(offline, monkeypatch):
    client, secret, who, offer = offline
    body = attempt(offer)
    assert submit(client, secret, body, who["buyer"]).status_code == 201
    order_id = body["id"]
    batch = client.patch(f"{ORDERS}/statuses:batch", json=[{"id": order_id, "status": "delivered"}])
    assert batch.json()["failed"] == 1
    assert state(order_id, offer) == ("new", "held", 1, 0)
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("ENVIRONMENT", "test")
    payment = client.post("/api/v1/payments/intents", json={"order_id":order_id, "amount":19.99, "currency":"RUB"})
    assert payment.status_code == 400
    assert payment.json()["error"]["message"] == "payment_provider_unavailable"
    fulfillment = f"{SELLER}/orders/{order_id}/fulfillment"
    assert client.patch(fulfillment, headers=who["stranger"], json={"status": "packed"}).status_code == 403
    for status in ("packed", "packed", "shipped", "delivered"):
        assert client.patch(fulfillment, headers=who["seller"], json={"status": status}).status_code == 200
    assert client.post(f"{ORDERS}/{order_id}/cancel", headers=who["buyer"]).status_code == 409
    assert submit(client, secret, attempt(offer), who["buyer"]).status_code == 422
    assert state(order_id, offer) == ("delivered", "consumed", 0, 0)


def test_worker_and_replay_expire_offline_hold_without_payments(offline):
    client, secret, who, offer = offline
    for via_worker in (True, False):
        body = attempt(offer)
        assert submit(client, secret, body, who["buyer"]).status_code == 201
        with session_scope(tenant_id="default") as session:
            valid_window = session.scalar(text("""
                SELECT hold.expires_at - orders.created_at = interval '24 hours'
                FROM agent_stock_reservations hold JOIN orders ON orders.id=hold.order_id
                WHERE hold.order_id=:id
            """), {"id": body["id"]})
        assert valid_window
        expire(body["id"])
        if via_worker:
            cleanup_agent_stock_once()
            assert state(body["id"], offer) == ("cancelled", "expired", 1, 0)
        repeated = submit(client, secret, body, who["buyer"])
        assert repeated.status_code == 201 and repeated.json()["status"] == "cancelled"
        assert repeated.json()["id"] == body["id"]
        cleanup_agent_stock_once()
        assert state(body["id"], offer) == ("cancelled", "expired", 1, 0)


def test_published_shipping_is_enforced_and_broken_settings_refused(offline):
    client, secret, who, offer = offline
    settings = configured_sale()
    settings["shipping"] = {"delivery": {"fee": "17.50"}}
    with session_scope(tenant_id="default") as session:
        terms = SaleTermsRepository(session, "default")
        previous = terms.current(lock=False)
        published = terms.publish(ShopSaleSettings.model_validate(settings), previous.version if previous else None)
        version = published.version
    try:
        accepted = {"version": version}
        manual = attempt(offer, fulfillment_method="delivery", sale_terms_acceptance=accepted,
                         shipping={"address": {"display": "Manual address"}})
        pickup = {**manual, "fulfillment_method": "pickup", "shipping": None}
        assert submit(client, secret, pickup, who["buyer"]).status_code == 409
        assert submit(client, secret, {**manual, "shipping_address_id": 1}, who["buyer"]).status_code == 422
        assert submit(client, secret, {**manual, "shipping": None}, who["buyer"]).status_code == 422
        ready = submit(client, secret, manual, who["buyer"])
        assert ready.status_code == 201 and ready.json()["total"] == 37.49
        assert ready.headers["X-Sale-Terms-Version"] == version
        assert client.post(f"{ORDERS}/{manual['id']}/cancel", headers=who["buyer"]).status_code == 200
        with session_scope(tenant_id="default") as session:
            session.execute(text("UPDATE store_sale_terms SET settings=CAST(:settings AS jsonb) WHERE tenant_id='default'"),
                            {"settings": json.dumps({"shipping": {"delivery": {}}})})
        broken = {**manual, "id": f"web-{uuid4().hex}"}
        denied = submit(client, secret, broken, who["buyer"])
        assert denied.status_code == 409 and denied.json()["error"]["code"] == "sale_terms_configuration_invalid"
        assert state(broken["id"], offer) == (None, None, 1, 0)
    finally:
        with session_scope(tenant_id="default") as session:
            session.execute(text("DELETE FROM store_sale_terms WHERE tenant_id='default'"))
            if previous is not None:
                session.execute(text("""
                    INSERT INTO store_sale_terms (tenant_id, version, document_url, settings)
                    VALUES ('default', :version, :url, CAST(:settings AS jsonb))
                """), {"version": previous.version, "url": previous.document_url,
                       "settings": json.dumps(previous.settings) if previous.settings is not None else None})


def test_packing_read_is_scoped_read_only_and_respects_revocation_and_expiry(offline, monkeypatch):
    client, secret, who, offer = offline
    body = attempt(offer)
    order_id = body["id"]
    url = f"{SELLER}/orders/packing-eligibility"
    params = {"order_id": order_id}
    assert submit(client, secret, body, who["buyer"]).status_code == 201
    with session_scope(tenant_id="default") as session:
        expected_expiry = AgentStockRepository(session, "default").get(order_id).expires_at
    assert client.get(url, params=params).status_code == 401
    assert client.get(url, params=params, headers=who["stranger"]).status_code == 403
    response = client.get(url, params=params, headers=who["seller"])
    assert response.status_code == 200
    result = response.json()
    assert result["can_pack"] is True and result["expires_at"].endswith("+00:00")
    assert datetime.fromisoformat(result["expires_at"]) == expected_expiry
    assert response.headers["Cache-Control"] == "no-store"
    assert not any(path.endswith("/orders/packing-eligibility") for path in client.get("/openapi.json").json()["paths"])
    assert client.get(url.replace("/default/", "/elsewhere/"), params=params, headers=who["seller"]).status_code == 404
    assert state(order_id, offer) == ("new", "held", 1, 0)
    monkeypatch.setenv("ON_PREM_CHECKOUT_ENABLED", "0")
    assert client.get(url, params=params, headers=who["seller"]).status_code == 404
    monkeypatch.setenv("ON_PREM_CHECKOUT_ENABLED", "1")
    with session_scope(tenant_id="default") as session:
        user = AccessTokensRepository(session).get_valid(who["seller"]["Authorization"].split()[1])["user_id"]
        session.execute(text("""
            UPDATE seller_memberships SET revoked_at=clock_timestamp() WHERE tenant_id='default' AND user_id=:user
        """), {"user": user})
    assert client.get(url, params=params, headers=who["seller"]).status_code == 403
    fulfillment = f"{SELLER}/orders/{order_id}/fulfillment"
    assert client.patch(fulfillment, headers=who["seller"], json={"status": "packed"}).status_code == 403
    with session_scope(tenant_id="default") as session:
        session.execute(text("""
            UPDATE seller_memberships SET revoked_at=NULL WHERE tenant_id='default' AND user_id=:user
        """), {"user": user})
    expire(order_id)
    assert client.get(url, params=params, headers=who["seller"]).status_code == 404
    assert client.patch(fulfillment, headers=who["seller"], json={"status": "packed"}).status_code == 409
    assert state(order_id, offer) == ("new", "held", 1, 0)


def test_cancel_and_pack_race_settles_only_once(offline):
    client, secret, who, offer = offline
    body = attempt(offer)
    order_id = body["id"]
    assert submit(client, secret, body, who["buyer"]).status_code == 201
    gate = Barrier(2)

    def cancel():
        gate.wait(timeout=5)
        return client.post(f"{ORDERS}/{order_id}/cancel", headers=who["buyer"])

    def pack():
        gate.wait(timeout=5)
        return client.patch(f"{SELLER}/orders/{order_id}/fulfillment", headers=who["seller"], json={"status": "packed"})

    with ThreadPoolExecutor(max_workers=2) as workers:
        cancel_future, pack_future = workers.submit(cancel), workers.submit(pack)
        cancelled, packed = cancel_future.result(timeout=15), pack_future.result(timeout=15)
    assert sorted((cancelled.status_code, packed.status_code)) == [200, 409]
    outcome = ("cancelled", "released", 1, 0) if cancelled.status_code == 200 else ("packed", "consumed", 0, 0)
    assert state(order_id, offer) == outcome
