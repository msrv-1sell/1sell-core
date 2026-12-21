import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from secrets import token_urlsafe
from threading import Barrier

import httpx
import pytest
from sqlalchemy import text

from src.core.db import session_scope
from src.core.payments.connectors.yookassa import YooKassaTestConnector
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.repositories.payments import PaymentsRepository
from src.core.services.agent_stock_cleanup import cleanup_agent_stock_once
from src.core.services.seller_memberships import ROLE_OPERATIONS

from test_agent_checkout import checkout
from test_checkout_stock_reservations import expire, state
from test_saas_order_checkout import ORDERS, order_body, storefront


GUEST_SESSION = "X-Guest-Order-Session"
REDIRECT = "https://yoomoney.ru/checkout/example"


def create_order(client, headers, offer):
    result = client.post(ORDERS, headers=headers, json=order_body(offer))
    assert result.status_code == 201, result.text
    return result, f"{ORDERS}/{result.json()['id']}/checkout/payment"


def test_buyer_cancels_only_own_unpaid_web_order(storefront, monkeypatch):
    client, shop, offer, host, foreign, _, buyer_token = storefront
    buyer = {**host, "Authorization": f"Bearer {buyer_token}"}
    other = {**host, "Authorization": f"Bearer {buyer_token.replace('buyer-123-', 'buyer-456-')}"}
    created, payment_url = create_order(client, buyer, offer)
    order_id = created.json()["id"]
    cancel_url = f"{ORDERS}/{order_id}/cancel"

    assert client.post(cancel_url, headers=host).status_code == 401
    assert client.post(cancel_url, headers=other).status_code == 404
    assert client.post(cancel_url, headers={**buyer, **foreign}).status_code == 404

    for _ in range(2):
        response = client.post(cancel_url, headers=buyer)
        assert response.status_code == 200, response.text
        assert response.json() == {"id": order_id, "status": "cancelled"}
    assert tuple(state(order_id)) == ("released", 1, 1, shop)
    assert client.get(f"{ORDERS}/{order_id}", headers=buyer).json()["status"] == "cancelled"
    assert client.post(payment_url, headers=buyer).json()["payment_status"] == "cancelled"

    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({shop: {"provider": "dev"}}))
    second, payment_url = create_order(client, buyer, offer)
    assert client.post(payment_url, headers=buyer).json()["payment_status"] == "requires_action"
    assert client.post(f"{ORDERS}/{second.json()['id']}/cancel", headers=buyer).status_code == 409


def test_guest_cancel_requires_live_own_session_and_releases_stock_once(storefront):
    client, shop, offer, host, foreign, integration, buyer_token = storefront
    created, payment_url = create_order(client, host, offer)
    order_id = created.json()["id"]
    cancel_url = f"{ORDERS}/{order_id}/cancel"
    guest = {**host, GUEST_SESSION: created.headers[GUEST_SESSION]}
    for rejected, expected in (
        (host, 401), ({**guest, **integration}, 401), ({**guest, **foreign}, 404),
        ({**guest, "Authorization": f"Bearer {buyer_token}"}, 404),
        ({**host, GUEST_SESSION: token_urlsafe(32)}, 404),
    ):
        response = client.post(cancel_url, headers=rejected)
        assert response.status_code == expected and order_id not in response.text
    duplicate = [("Host", host["Host"]), (GUEST_SESSION, guest[GUEST_SESSION]), (GUEST_SESSION, token_urlsafe(32))]
    assert client.post(cancel_url, headers=duplicate).status_code == 401
    assert tuple(state(order_id)) == ("held", 1, 1, shop)

    barrier = Barrier(2)

    def cancel():
        barrier.wait(timeout=10)
        return client.post(cancel_url, headers=guest)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = [pool.submit(cancel) for _ in range(2)]
        for future in responses:
            cancelled = future.result(timeout=15)
            assert cancelled.status_code == 200 and cancelled.headers["Cache-Control"] == "private, no-store"
            assert cancelled.json() == {"id": order_id, "status": "cancelled"}
    assert tuple(state(order_id)) == ("released", 1, 1, shop)
    assert client.get(payment_url, headers=guest).json()["reservation_state"] == "released"

    next_order, _ = create_order(client, host, offer)
    next_id = next_order.json()["id"]
    assert client.post(cancel_url, headers=guest).status_code == 200
    assert tuple(state(next_id)) == ("held", 1, 1, shop)
    no_stock = client.post(ORDERS, headers=host, json=order_body(offer))
    assert no_stock.status_code == 422 and no_stock.json()["error"]["code"] == "insufficient_stock"
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE agent_stock_reservations SET guest_session_expires_at = now() WHERE order_id=:id"),
                        {"id": next_id})
    assert client.post(f"{ORDERS}/{next_id}/cancel", headers={**host, GUEST_SESSION: next_order.headers[GUEST_SESSION]}).status_code == 404
    assert tuple(state(next_id)) == ("held", 1, 1, shop)


def test_guest_cannot_cancel_expired_packed_or_payment_started_order(storefront, monkeypatch):
    client, shop, offer, host, _, integration, _ = storefront
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({shop: {"provider": "dev"}}))
    expired, expired_url = create_order(client, host, offer)
    expired_id = expired.json()["id"]
    guest = {**host, GUEST_SESSION: expired.headers[GUEST_SESSION]}
    expire(expired_id)
    assert client.post(f"{ORDERS}/{expired_id}/cancel", headers=guest).status_code == 409
    assert client.get(expired_url, headers=guest).json()["reservation_state"] == "expired"

    created, payment_url = create_order(client, host, offer)
    order_id = created.json()["id"]
    guest = {**host, GUEST_SESSION: created.headers[GUEST_SESSION]}
    cancel_url = f"{ORDERS}/{order_id}/cancel"
    barrier = Barrier(2)

    def post(url):
        barrier.wait(timeout=10)
        return client.post(url, headers=guest)

    with ThreadPoolExecutor(max_workers=2) as pool:
        payment, cancel = (pool.submit(post, url) for url in (payment_url, cancel_url))
        payment_result, cancel_result = payment.result(timeout=15), cancel.result(timeout=15)
    assert payment_result.status_code == 200
    if cancel_result.status_code == 200:
        assert payment_result.json()["payment_status"] == "cancelled"
        assert tuple(state(order_id)) == ("released", 1, 1, shop)
        with session_scope(tenant_id=shop) as session:
            assert PaymentsRepository(session).latest_id_for_order(order_id) is None
        created, payment_url = create_order(client, host, offer)
        order_id = created.json()["id"]
        guest = {**host, GUEST_SESSION: created.headers[GUEST_SESSION]}
        cancel_url = f"{ORDERS}/{order_id}/cancel"
        payment_result = client.post(payment_url, headers=guest)
    else:
        assert cancel_result.status_code == 409
    payment = payment_result.json()
    assert payment["payment_status"] == "requires_action"
    assert client.post(cancel_url, headers=guest).status_code == 409
    assert tuple(state(order_id)) == ("held", 1, 1, shop)
    assert client.post("/api/v1/payments/webhook/dev", headers=integration, json={
        "payment_id": payment["payment_id"], "status": "succeeded",
    }).status_code == 200
    assert client.post(cancel_url, headers=guest).status_code == 409
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE orders SET status='packed' WHERE id=:id AND tenant_id=:shop"),
                        {"id": order_id, "shop": shop})
    assert client.post(cancel_url, headers=guest).status_code == 409
    assert tuple(state(order_id)) == ("consumed", 1, 0, shop)


def test_only_order_owner_can_start_and_read(storefront, monkeypatch):
    client, shop, offer, host, foreign, integration, buyer_token = storefront
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({shop: {"provider": "dev"}}))
    buyer = {**host, "Authorization": f"Bearer {buyer_token}"}
    checkout_response, url = create_order(client, buyer, offer)
    assert GUEST_SESSION not in checkout_response.headers

    other_token = buyer_token.replace("buyer-123-", "buyer-456-")
    for verb in (client.get, client.post):
        assert verb(url, headers=host).status_code == 401
        assert verb(url, headers={**host, **integration}).status_code == 401
        assert verb(url, headers={**buyer, "Authorization": f"Bearer {other_token}", "X-User-Id": "123"}).status_code == 404
        assert verb(url, headers={**buyer, **foreign, "X-Tenant-Id": shop}).status_code == 404
        assert verb(url, headers={**buyer, "Host": "unknown.example.test"}).status_code == 404
        expired = buyer_token.replace("buyer-123-", "expired-")
        assert verb(url, headers={**host, "Authorization": f"Bearer {expired}"}).status_code == 401

    assert client.get(url, headers=buyer).json()["payment_status"] == "not_started"
    started = client.post(url, headers=buyer, json={"amount": "0.01", "currency": "USD", "provider": "other"})
    assert started.status_code == 200, started.text
    payment = started.json()
    assert payment["amount"] == "19.99"
    assert payment["currency"] == "EUR"
    assert payment["payment_status"] == "requires_action"
    assert set(payment["next_action"]) == {"type", "redirect_url"}
    assert "no-store" in started.headers["Cache-Control"]
    assert client.post(url, headers=buyer).json() == payment
    assert client.get(url, headers=buyer).json() == payment

    for _ in range(2):
        notification = client.post("/api/v1/payments/webhook/dev", headers=integration, json={
            "payment_id": payment["payment_id"], "status": "succeeded",
        })
        assert notification.status_code == 200, notification.text
    assert client.get(url, headers=buyer).json() == {
        **payment, "next_action": None, "reservation_state": "consumed", "payment_status": "succeeded",
    }
    assert tuple(state(payment["order_id"])) == ("consumed", 1, 0, shop)


@pytest.fixture
def refund_summary_seller(storefront):
    _, shop, *_ = storefront
    seller_token = token_urlsafe(32)
    with session_scope(tenant_id=shop) as session:
        seller_id = session.scalar(text("""
            INSERT INTO users (email, is_confirmed) VALUES (:email, true) RETURNING id
        """), {"email": f"refund-{shop}@example.test"})
        AccessTokensRepository(session).create(
            seller_id, seller_token, datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        session.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role)
            VALUES (:shop, :user, 'staff'), (:other, :user, 'staff')
        """), {"shop": shop, "other": f"other-{shop}", "user": seller_id})
    try:
        yield {"Authorization": f"Bearer {seller_token}"}
    finally:
        with session_scope(tenant_id=shop) as session:
            session.execute(text("DELETE FROM users WHERE id = :id"), {"id": seller_id})


def test_refund_summary_matches_buyer_and_seller_for_selected_payment(storefront, refund_summary_seller, monkeypatch):
    client, shop, offer, host, foreign, integration, buyer_token = storefront
    buyer = {**host, "Authorization": f"Bearer {buyer_token}"}
    seller = refund_summary_seller
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({shop: {"provider": "dev"}}))
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE prices SET amount = 1000.00, currency = 'RUB' WHERE offer_id = :offer"),
                        {"offer": offer})
    created, payment_url = create_order(client, buyer, offer)
    order_id = created.json()["id"]
    order_url = f"{ORDERS}/{order_id}"
    seller_url = f"/api/v1/seller/shops/{shop}/orders/detail"
    params = {"order_id": order_id}

    def assert_summary(payment_status, summary, *, expected_payment_id):
        for result in (
            client.get(payment_url, headers=buyer),
            client.post(payment_url, headers=buyer),
            client.get(order_url, headers=buyer),
            client.get(seller_url, headers=seller, params=params),
        ):
            assert result.status_code == 200, result.text
            data = result.json()
            assert data["payment_status"] == payment_status
            assert data["refund_summary"] == summary
            assert Decimal(str(data.get("amount", data.get("total")))) == Decimal("1000.00")
            if "payment_id" in data:
                assert data["payment_id"] == expected_payment_id
            assert "provider-refund-private" not in result.text
            assert "refund-payload-private" not in result.text

    assert client.get(payment_url, headers=buyer).json()["refund_summary"] is None
    started = client.post(payment_url, headers=buyer)
    assert started.status_code == 200, started.text
    payment_id = started.json()["payment_id"]
    assert client.post("/api/v1/payments/webhook/dev", headers=integration, json={
        "payment_id": payment_id, "status": "succeeded",
    }).status_code == 200
    assert_summary("succeeded", None, expected_payment_id=payment_id)

    pending_id = f"{payment_id}-pending"
    with session_scope(tenant_id=shop) as session:
        repo = PaymentsRepository(session)
        repo.create_refund(f"{payment_id}-failed", payment_id, Decimal("21.01"), "RUB", "failed", {})
    assert_summary("succeeded", None, expected_payment_id=payment_id)

    with session_scope(tenant_id=shop) as session:
        repo = PaymentsRepository(session)
        repo.create_refund(
            f"{payment_id}-partial", payment_id, Decimal("250.25"), "RUB", "succeeded",
            {"private": "refund-payload-private"}, "provider-refund-private",
        )
        repo.create_refund(pending_id, payment_id, Decimal("100.10"), "RUB", "pending", {})
        repo.create_refund(f"{payment_id}-foreign", payment_id, Decimal("125.00"), "USD", "succeeded", {})
    partial = {"currency": "RUB", "refunded_amount": "250.25", "pending_amount": "100.10"}
    for _ in range(2):
        assert_summary("succeeded", partial, expected_payment_id=payment_id)

    other_buyer = {**buyer, "Authorization": f"Bearer {buyer_token.replace('buyer-123-', 'buyer-456-')}"}
    for headers in (other_buyer, {**buyer, **foreign}):
        for result in (client.get(payment_url, headers=headers), client.post(payment_url, headers=headers),
                       client.get(order_url, headers=headers)):
            assert result.status_code == 404 and "refund_summary" not in result.json()
    other_seller_url = f"/api/v1/seller/shops/other-{shop}/orders/detail"
    result = client.get(other_seller_url, headers=seller, params=params)
    assert result.status_code == 404 and "refund_summary" not in result.json()
    with monkeypatch.context() as limited_seller:
        limited_seller.setitem(ROLE_OPERATIONS, "staff", ("catalog.read",))
        denied = client.get(seller_url, headers=seller, params=params)
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "seller_operation_forbidden"
        assert "refund_summary" not in denied.json()

    with session_scope(tenant_id=shop) as session:
        PaymentsRepository(session).update_refund(pending_id, status="succeeded")
    assert_summary("succeeded", {"currency": "RUB", "refunded_amount": "350.35", "pending_amount": "0.00"},
                   expected_payment_id=payment_id)

    with session_scope(tenant_id=shop) as session:
        repo = PaymentsRepository(session)
        repo.create_refund(f"{payment_id}-final", payment_id, Decimal("649.65"), "RUB", "succeeded", {})
        repo.update_intent(payment_id, status="refunded")
    assert_summary("refunded", {"currency": "RUB", "refunded_amount": "1000.00", "pending_amount": "0.00"},
                   expected_payment_id=payment_id)

    newer_id = f"{payment_id}-newer"
    with session_scope(tenant_id=shop) as session:
        repo = PaymentsRepository(session)
        repo.create_intent(newer_id, order_id, Decimal("1000.00"), "RUB", "dev", "succeeded", {}, {})
    assert_summary("succeeded", None, expected_payment_id=newer_id)
    with session_scope(tenant_id=shop) as session:
        PaymentsRepository(session).create_refund(
            f"{newer_id}-partial", newer_id, Decimal("10.11"), "RUB", "succeeded", {},
        )
    assert_summary("succeeded", {"currency": "RUB", "refunded_amount": "10.11", "pending_amount": "0.00"},
                   expected_payment_id=newer_id)


def test_guest_refund_summary_requires_the_original_order_session(storefront, monkeypatch):
    client, shop, offer, host, foreign, integration, buyer_token = storefront
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({shop: {"provider": "dev"}}))
    created, url = create_order(client, host, offer)
    guest = {**host, GUEST_SESSION: created.headers[GUEST_SESSION]}
    started = client.post(url, headers=guest)
    assert started.status_code == 200, started.text
    payment_id = started.json()["payment_id"]
    assert started.json()["refund_summary"] is None
    assert client.post("/api/v1/payments/webhook/dev", headers=integration, json={
        "payment_id": payment_id, "status": "succeeded",
    }).status_code == 200
    with session_scope(tenant_id=shop) as session:
        repo = PaymentsRepository(session)
        repo.create_refund(f"{payment_id}-created", payment_id, Decimal("1.45"), "EUR", "created", {})
        repo.create_refund(f"{payment_id}-pending", payment_id, Decimal("2.30"), "EUR", "pending", {})

    for request in (client.get, client.post):
        result = request(url, headers=guest)
        assert result.status_code == 200, result.text
        assert result.json()["refund_summary"] == {
            "currency": "EUR", "refunded_amount": "0.00", "pending_amount": "3.75",
        }
        for headers in ({**host, GUEST_SESSION: token_urlsafe(32)}, {**guest, **foreign},
                        {**guest, "Authorization": f"Bearer {buyer_token}"}):
            denied = request(url, headers=headers)
            assert denied.status_code == 404 and "refund_summary" not in denied.json()


def test_guest_scope_and_reversible_unavailability(storefront, monkeypatch):
    client, shop, offer, host, foreign, integration, buyer_token = storefront
    checkout_headers = {**host, "Idempotency-Key": "guest-checkout-for-payment"}
    response, url = create_order(client, checkout_headers, offer)
    order_id = response.json()["id"]
    guest = {**host, GUEST_SESSION: response.headers[GUEST_SESSION]}
    replay = client.post(ORDERS, headers=checkout_headers, json=order_body(offer))
    assert replay.status_code == 409 and order_id not in replay.text
    assert GUEST_SESSION not in replay.headers

    assert client.post(url, headers=host).status_code == 401
    assert client.post(url, headers={**host, GUEST_SESSION: "different"}).status_code == 404
    assert client.get(url, headers={**guest, **foreign}).status_code == 404
    assert client.get(url, headers={**guest, "Authorization": f"Bearer {buyer_token}"}).status_code == 404

    unavailable = client.get(url, headers=guest).json()
    assert unavailable["payment_status"] == "unavailable"
    assert unavailable["next_action"] is unavailable["payment_id"] is None
    assert client.post(url, headers=guest).json() == unavailable
    assert tuple(state(order_id)) == ("held", 1, 1, shop)

    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({shop: {"provider": "dev"}}))
    assert client.get(url, headers=guest).json() == {**unavailable, "payment_status": "not_started"}
    started = client.post(url, headers=guest).json()
    assert started["payment_status"] == "requires_action"
    refused = client.post("/api/v1/payments/webhook/dev", headers=integration, json={
        "payment_id": started["payment_id"], "status": "failed",
    })
    assert refused.status_code == 200, refused.text
    assert client.post(url, headers=guest).json() == {
        **started, "payment_status": "failed", "next_action": None, "reservation_state": "released",
    }
    assert tuple(state(order_id)) == ("released", 1, 1, shop)
    second, second_url = create_order(client, host, offer)
    assert second.json()["id"] != order_id
    assert client.post(second_url, headers=guest).status_code == 404
    expire(second.json()["id"])
    expired = client.post(second_url, headers={**host, GUEST_SESSION: second.headers[GUEST_SESSION]}).json()
    assert expired["payment_status"] == "cancelled"
    assert expired["reservation_state"] == "expired"
    assert expired["payment_id"] is None


def test_guest_checkout_can_recover_after_losing_initial_order_response(storefront):
    client, _, offer, host, _, _, _ = storefront
    session = token_urlsafe(32)
    headers = {**host, "Idempotency-Key": token_urlsafe(16), GUEST_SESSION: session}
    initial, url = create_order(client, headers, offer)
    assert initial.status_code == 201
    assert initial.headers["Cache-Control"] == "private, no-store"

    replay, _ = create_order(client, headers, offer)
    assert replay.status_code == 201
    assert replay.json() == initial.json()
    assert replay.headers[GUEST_SESSION] == session

    rejected = client.post(ORDERS, headers={**headers, GUEST_SESSION: token_urlsafe(32)}, json=order_body(offer))
    assert rejected.status_code == 409
    status = client.get(url, headers={**host, GUEST_SESSION: session})
    assert status.status_code == 200 and status.json()["payment_status"] == "unavailable"
    assert status.headers["Cache-Control"] == "private, no-store"


@pytest.mark.parametrize("final_status", ["succeeded", "canceled"])
@pytest.mark.parametrize("guest_checkout", [False, True])
def test_sandbox_recovers_lost_response_with_frozen_profile(storefront, monkeypatch, final_status, guest_checkout):
    client, shop, offer, host, _, _, buyer_token = storefront
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE prices SET currency = 'RUB' WHERE offer_id = :offer"), {"offer": offer})
    buyer = host if guest_checkout else {**host, "Authorization": f"Bearer {buyer_token}"}
    response, url = create_order(client, buyer, offer)
    order_id = response.json()["id"]
    if guest_checkout:
        buyer = {**host, GUEST_SESSION: response.headers[GUEST_SESSION]}
    monkeypatch.setenv("STOREFRONT_TEST_SECRET", "synthetic")
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({shop: {
        "provider": "yookassa-test", "shop_id": "123", "secret_ref": "STOREFRONT_TEST_SECRET",
        "return_url": f"https://{host['Host']}/checkout/return?src=checkout",
    }}))

    attempts = []
    provider_calls = []
    payment = {}
    controls = {"test_shop": False, "lost_response": True}

    def handle(request):
        provider_calls.append(request.url.path)
        with session_scope(tenant_id=shop) as session:
            reserved = session.execute(text("""
                SELECT payment_id, payment_shop_id, dispatch_started FROM agent_stock_reservations
                WHERE tenant_id = :shop AND order_id = :id
            """), {"shop": shop, "id": order_id}).one()
        assert reserved.payment_id and reserved.payment_shop_id == "123"
        if request.url.path == "/v3/me":
            return httpx.Response(200, json={"account_id": "123", "test": controls["test_shop"]})
        if request.method == "POST":
            key = request.headers["Idempotence-Key"]
            assert reserved.dispatch_started and key == reserved.payment_id
            body = json.loads(request.content)
            assert body["amount"] == {"value": "19.99", "currency": "RUB"}
            assert body["confirmation"]["return_url"] == (
                f"https://{host['Host']}/checkout/return?src=checkout&order_id={order_id}"
            )
            attempts.append((key, body))
            payment.update(
                id="provider-123", test=True, status="pending", amount=body["amount"],
                metadata=body["metadata"], confirmation={"type": "redirect", "confirmation_url": REDIRECT},
            )
            if controls["lost_response"]:
                raise httpx.ReadTimeout("response lost", request=request)
        else:
            assert request.url.path == "/v3/payments/provider-123"
        return httpx.Response(200, json=payment)

    def mock_client(self):
        return httpx.Client(base_url="https://sandbox.invalid/v3/", transport=httpx.MockTransport(handle))

    monkeypatch.setattr(YooKassaTestConnector, "_client", mock_client)
    before = client.get(url, headers=buyer).json()
    assert before["payment_status"] == "not_started" and before["payment_id"] is None
    assert provider_calls == []
    refused = client.post(url, headers=buyer).json()
    assert refused["payment_status"] == "unavailable"
    assert not attempts

    controls["test_shop"] = True
    pending = client.post(url, headers=buyer).json()
    assert pending["payment_status"] == "pending"
    assert pending["payment_id"] == attempts[0][0]
    assert client.get(url, headers=buyer).json() == pending
    assert client.post(f"{ORDERS}/{order_id}/cancel", headers=buyer).status_code == 409

    expire(order_id)
    cleanup_agent_stock_once()
    assert tuple(state(order_id)) == ("held", 1, 1, shop)
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({shop: {"provider": "dev"}}))
    controls["lost_response"] = False
    recovered = client.post(url, headers=buyer).json()
    assert len(attempts) >= 2 and all(attempt == attempts[0] for attempt in attempts)
    assert recovered["payment_id"] == pending["payment_id"]

    def journal():
        with session_scope(tenant_id=shop) as session:
            return session.execute(text("""
                SELECT operation, operation_id, last_seen_at, resolved_at
                FROM payment_discrepancies WHERE order_id = :order
            """), {"order": order_id}).all()

    assert journal() == []
    payment.update(test=False, status=final_status)
    assert client.get(url, headers=buyer).json() == recovered
    assert tuple(state(order_id)) == ("held", 1, 1, shop)
    opened, = journal()
    assert (opened.operation, opened.operation_id, opened.resolved_at) == ("payment", recovered["payment_id"], None)

    payment["test"] = True
    payment["status"] = final_status
    reconciled = client.get(url, headers=buyer).json()
    succeeded = final_status == "succeeded"
    assert reconciled["payment_status"] == ("succeeded" if succeeded else "cancelled")
    assert reconciled["next_action"] is None
    assert tuple(state(order_id)) == (
        "consumed" if succeeded else "released", 1, 0 if succeeded else 1, shop,
    )
    closed, = journal()
    assert closed[:3] == opened[:3] and closed.resolved_at >= opened.last_seen_at
