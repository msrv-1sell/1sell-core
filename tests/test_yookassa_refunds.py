import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, text

from src.core import db
from src.core.db import session_scope
from src.core.payments.connectors.yookassa import YooKassaTestConnector
from src.core.payments.service import PaymentService
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.repositories.payments import PaymentsRepository

from test_agent_checkout import checkout, headers
from test_agent_yookassa_purchase import buy, sandbox_checkout


PAYMENTS = "/api/v1/payments"


@pytest.fixture
def refund_checkout(sandbox_checkout, monkeypatch):
    client, buyer, agent, url, _, _, controls = sandbox_checkout
    assert client.post(f"{url}/confirm", headers=buyer).status_code == 200
    started = buy(client, url, agent)
    assert started.status_code == 200, started.text
    purchase = started.json()
    shop = buyer["X-Tenant-Id"]
    integration = headers(shop, "integration-key")
    payment_id = purchase["payment_id"]
    provider_payment = {
        "id": "provider-123", "test": True, "status": "succeeded",
        "amount": {"value": "39.98", "currency": "RUB"},
        "metadata": {"order_id": purchase["order_id"], "payment_id": payment_id},
    }
    controls = {
        "shop": {"account_id": "123", "test": True},
        "lose_response": False, "lose_read": False, "lose_payment_read": False,
        "override": {}, "attempts": [], "calls": [],
        "payment": provider_payment, "refund_status": "succeeded",
        "purchase_url": f"{url}/purchase",
    }
    refunds = {}

    def handle(request):
        assert request.headers["Authorization"] == "Basic MTIzOnRlc3Rfa2V5"
        path = request.url.path
        controls["calls"].append((request.method, path))
        if path == "/v3/me":
            return httpx.Response(200, json=controls["shop"])
        if path == "/v3/payments/provider-123":
            if controls["lose_payment_read"]:
                raise httpx.ReadTimeout("response lost", request=request)
            return httpx.Response(200, json=provider_payment)
        if path == "/v3/payments/provider-123/cancel":
            assert request.method == "POST"
            assert provider_payment["status"] == "waiting_for_capture"
            provider_payment["status"] = "canceled"
            return httpx.Response(200, json=provider_payment)
        if path.startswith("/v3/refunds/"):
            assert request.method == "GET"
            if controls["lose_read"]:
                raise httpx.ReadTimeout("response lost", request=request)
            match = next(refund for refund in refunds.values() if refund["id"] == path.split("/")[-1])
            return httpx.Response(200, json={
                **match, "status": controls["refund_status"], **controls["override"],
            })
        assert request.method == "POST" and path == "/v3/refunds"
        key = request.headers["Idempotence-Key"]
        payload = json.loads(request.content)
        assert payload["payment_id"] == "provider-123"
        assert key != payment_id
        controls["attempts"].append((key, payload))
        refund = refunds.setdefault(key, {
            **payload, "id": f"provider-refund-{len(refunds)}", "status": controls["refund_status"],
        })
        if controls["lose_response"]:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, json={**refund, **controls["override"]})

    make_client = YooKassaTestConnector._client

    def mock_client(connector):
        connector._transport = httpx.MockTransport(handle)
        return make_client(connector)

    monkeypatch.setattr(YooKassaTestConnector, "_client", mock_client)
    return client, integration, buyer, agent, payment_id, controls


def cancel(client, integration, payment_id):
    return client.post(f"{PAYMENTS}/intents/{payment_id}", headers=integration)


def refund(client, auth, payment_id, amount, key="refund-1"):
    return client.post(
        f"{PAYMENTS}/refunds", headers={**auth, "Idempotency-Key": key},
        json={"payment_id": payment_id, "amount": amount},
    )


@pytest.mark.parametrize("amounts", [("39.98",), ("10.00", "29.98")])
def test_full_and_partial_test_refunds(refund_checkout, amounts):
    client, auth, _, _, payment_id, controls = refund_checkout
    assert cancel(client, auth, payment_id).json()["status"] == "succeeded"
    assert not any(path.endswith("/cancel") for _, path in controls["calls"])
    for index, amount in enumerate(amounts):
        result = refund(client, auth, payment_id, amount, key=f"part-{index}")
        assert result.status_code == 201, result.text
        assert result.json()["status"] == "succeeded"
        state = client.get(f"{PAYMENTS}/intents/{payment_id}", headers=auth).json()
        assert state["status"] == ("refunded" if index == len(amounts) - 1 else "succeeded")
        assert controls["attempts"][-1][1]["amount"] == {"value": amount, "currency": "RUB"}


def test_lost_refund_response_retains_reservation_and_key(refund_checkout):
    client, auth, _, _, payment_id, controls = refund_checkout
    assert cancel(client, auth, payment_id).json()["status"] == "succeeded"
    controls["lose_response"] = True
    assert refund(client, auth, payment_id, "25.00").status_code == 400
    assert refund(client, auth, payment_id, "25.00", key="another").status_code == 400
    assert refund(client, auth, payment_id, "24.99").status_code == 400
    controls["lose_response"] = False
    result = refund(client, auth, payment_id, "25.00")
    assert result.status_code == 201, result.text
    assert controls["attempts"] == [controls["attempts"][0]] * 2
    assert refund(client, auth, payment_id, "25.00").json() == result.json()
    assert len(controls["attempts"]) == 2


def test_concurrent_refunds_cannot_exceed_confirmed_amount(refund_checkout):
    client, auth, _, _, payment_id, controls = refund_checkout
    assert cancel(client, auth, payment_id).json()["status"] == "succeeded"
    start = Barrier(2)

    def try_refund(key):
        start.wait(timeout=5)
        return refund(client, auth, payment_id, "25.00", key=key).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(try_refund, ("first", "second")))
    assert sorted(statuses) == [201, 400]
    assert len(controls["attempts"]) == 1


def test_expired_unknown_refund_cannot_be_resent(refund_checkout):
    client, auth, _, _, payment_id, controls = refund_checkout
    assert cancel(client, auth, payment_id).json()["status"] == "succeeded"
    controls["lose_response"] = True
    assert refund(client, auth, payment_id, "39.98").status_code == 400
    with session_scope(tenant_id=auth["X-Tenant-Id"]) as session:
        session.execute(text("""
            UPDATE payment_refunds SET retry_deadline = now() - interval '1 minute'
            WHERE payment_id = :payment_id
        """), {"payment_id": payment_id})
    controls["lose_response"] = False
    result = refund(client, auth, payment_id, "39.98")
    assert result.status_code == 400
    assert "yookassa_retry_window_expired" in result.text
    assert len(controls["attempts"]) == 1


@pytest.mark.parametrize("amount", ["40.00", "1.001", "0.01", "39.50", "0"])
def test_invalid_amount_never_reaches_provider(refund_checkout, amount):
    client, auth, _, _, payment_id, controls = refund_checkout
    assert cancel(client, auth, payment_id).json()["status"] == "succeeded"
    assert refund(client, auth, payment_id, amount).status_code in {400, 422}
    assert not controls["attempts"]


def test_only_bound_test_shop_and_integration_token_can_refund(refund_checkout, monkeypatch):
    client, auth, buyer, agent, payment_id, controls = refund_checkout
    assert cancel(client, auth, payment_id).json()["status"] == "succeeded"
    calls = len(controls["calls"])
    for token in (buyer, agent):
        assert refund(client, token, payment_id, "39.98").status_code == 401
    with monkeypatch.context() as config:
        config.delenv("API_KEYS")
        assert refund(client, buyer, payment_id, "39.98").status_code == 401
    foreign = {**auth, "X-Tenant-Id": "foreign-refund-shop"}
    assert refund(client, foreign, payment_id, "39.98").status_code == 404
    assert len(controls["calls"]) == calls

    for shop in ({"account_id": "123", "test": False}, {"account_id": "456", "test": True}):
        controls["shop"] = shop
        assert refund(client, auth, payment_id, "39.98").status_code == 400
        assert not controls["attempts"]
    controls["shop"] = {"account_id": "123", "test": True}
    controls["payment"]["test"] = False
    assert refund(client, auth, payment_id, "39.98").status_code == 400
    assert not controls["attempts"]
    controls["payment"]["test"] = True
    controls["override"] = {"test": False}
    assert refund(client, auth, payment_id, "39.98").status_code == 400
    controls["override"] = {}
    assert refund(client, auth, payment_id, "39.98").status_code == 201
    assert controls["attempts"][0] == controls["attempts"][1]


def test_pending_refund_requires_matching_provider_read(refund_checkout):
    client, auth, buyer, agent, payment_id, controls = refund_checkout
    assert cancel(client, auth, payment_id).json()["status"] == "succeeded"
    purchase_url = controls["purchase_url"]

    def assert_purchase_summary(status, summary):
        requests_before = list(controls["calls"])
        for result in (
            client.get(purchase_url, headers=buyer),
            client.get(purchase_url, headers=agent),
            client.post(purchase_url, headers={**agent, "Idempotency-Key": "repeat-purchase"}),
        ):
            assert result.status_code == 200, result.text
            data = result.json()
            assert data["payment_id"] == payment_id
            assert data["payment_status"] == status
            assert data["refund_summary"] == summary
        assert controls["calls"] == requests_before

    assert_purchase_summary("succeeded", None)
    controls["refund_status"] = "pending"
    result = refund(client, auth, payment_id, "39.98")
    assert result.status_code == 201, result.text
    assert result.json()["status"] == "pending"
    assert_purchase_summary("succeeded", {"currency": "RUB", "refunded_amount": "0.00", "pending_amount": "39.98"})
    other_buyer = {**buyer, "Authorization": buyer["Authorization"].replace("buyer-123-", "buyer-456-")}
    wrong_shop = {**buyer, "X-Tenant-Id": "default"}
    for denied in (client.get(purchase_url, headers=other_buyer), client.get(purchase_url, headers=wrong_shop)):
        assert denied.status_code == 404 and "refund_summary" not in denied.json()
    url = f"{PAYMENTS}/refunds/{result.json()['id']}"
    controls["refund_status"] = "succeeded"
    for mismatch in (
        {"test": False}, {"id": "foreign-refund"}, {"payment_id": "foreign-payment"},
        {"amount": {"value": "39.97", "currency": "RUB"}},
        {"amount": {"value": "39.98", "currency": "USD"}},
    ):
        controls["override"] = mismatch
        assert client.get(url, headers=auth).status_code == 400
    controls["override"] = {}
    assert client.get(url, headers=auth).json()["status"] == "succeeded"
    assert len(controls["attempts"]) == 1
    full = {"currency": "RUB", "refunded_amount": "39.98", "pending_amount": "0.00"}
    assert_purchase_summary("refunded", full)

    with session_scope(tenant_id=buyer["X-Tenant-Id"]) as session:
        repo = PaymentsRepository(session)
        order_id = controls["payment"]["metadata"]["order_id"]
        newer_id = f"{payment_id}-newer"
        repo.create_intent(newer_id, order_id, Decimal("39.98"), "RUB", "dev", "succeeded", {}, {})
        repo.create_refund(f"{newer_id}-partial", newer_id, Decimal("20.00"), "RUB", "pending", {})
    assert_purchase_summary("refunded", full)


def test_cancel_waiting_for_capture_only(refund_checkout):
    client, auth, _, _, payment_id, controls = refund_checkout
    controls["payment"].update(status="pending")
    assert cancel(client, auth, payment_id).json()["status"] == "pending"
    assert not any(path.endswith("/cancel") for _, path in controls["calls"])
    controls["payment"].update(status="waiting_for_capture")
    result = cancel(client, auth, payment_id)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "cancelled"
    assert ("POST", "/v3/payments/provider-123/cancel") in controls["calls"]
    assert refund(client, auth, payment_id, "39.98").status_code == 400


@pytest.fixture
def refund_journal(refund_checkout):
    client, auth, _, _, _, _ = refund_checkout
    shop = auth["X-Tenant-Id"]
    token = uuid4().hex
    role = f"discrepancy_test_{uuid4().hex}"
    with session_scope(tenant_id=shop) as session:
        created_shop = session.scalar(text("""
            INSERT INTO tenants (id, name) VALUES (:shop, 'Test seller')
            ON CONFLICT DO NOTHING RETURNING id
        """), {"shop": shop})
        user = session.scalar(text("""
            INSERT INTO users (email, is_confirmed) VALUES (:email, true) RETURNING id
        """), {"email": f"discrepancies-{token}@example.com"})
        AccessTokensRepository(session).create(user, token, datetime.now(timezone.utc) + timedelta(minutes=10))
        session.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:shop, :user, 'owner')
        """), {"shop": shop, "user": user})
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        conn.exec_driver_sql(f"GRANT {role} TO CURRENT_USER")
        conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
        conn.exec_driver_sql(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {role}")

    def apply_runtime_role(session, transaction, connection):
        connection.exec_driver_sql(f"SET LOCAL ROLE {role}")

    event.listen(db._SessionLocal, "after_begin", apply_runtime_role)
    try:
        yield client, f"/api/v1/seller/shops/{shop}/payment-discrepancies", {"Authorization": f"Bearer {token}"}
    finally:
        event.remove(db._SessionLocal, "after_begin", apply_runtime_role)
        with session_scope(tenant_id=shop) as session:
            session.execute(text("DELETE FROM users WHERE id = :user"), {"user": user})
            if created_shop:
                session.execute(text("DELETE FROM tenants WHERE id = :shop"), {"shop": shop})
        with db._engine.begin() as conn:
            conn.exec_driver_sql(f"DROP OWNED BY {role}")
            conn.exec_driver_sql(f"DROP ROLE {role}")


def test_known_refund_discrepancies_keep_history_and_resolve_only_the_verified_refund(
    refund_checkout, refund_journal, monkeypatch,
):
    _, auth, buyer, agent, payment_id, controls = refund_checkout
    client, endpoint, owner = refund_journal
    order_id = controls["payment"]["metadata"]["order_id"]

    def journal(**params):
        response = client.get(endpoint, headers=owner, params=params)
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store", response.text
        return response.json()

    def check_refund(url, status, code=None):
        response = client.get(url, headers=auth)
        assert response.status_code == status, response.text
        if code:
            assert response.json()["error"]["code"] == "payment_error"
            assert response.json()["error"]["message"] == code
        return response.json()

    assert cancel(client, auth, payment_id).json()["status"] == "succeeded"
    controls["refund_status"] = "pending"
    controls["override"] = {"test": False}
    initial = refund(client, auth, payment_id, "10.00")
    assert initial.status_code == 400 and initial.json()["error"]["message"] == "yookassa_invalid_response"
    assert journal() == {"records": [], "has_more": False}
    controls["override"] = {}
    first = refund(client, auth, payment_id, "10.00").json()
    second = refund(client, auth, payment_id, "12.00", key="refund-2").json()
    assert first["status"] == second["status"] == "pending"
    first_url = f"{PAYMENTS}/refunds/{first['id']}"
    second_url = f"{PAYMENTS}/refunds/{second['id']}"

    controls["lose_read"] = True
    check_refund(first_url, 400, "yookassa_transport_error")
    assert journal()["records"] == []
    controls["lose_read"] = False

    controls["override"] = {"id": second["provider_refund_id"], "private": "do-not-export-provider-payload"}
    check_refund(first_url, 400, "yookassa_invalid_response")
    initial_record, = journal()["records"]
    assert initial_record == {
        "order_id": order_id, "operation": "refund", "reason": "invalid_response",
        "first_seen_at": initial_record["first_seen_at"], "last_seen_at": initial_record["first_seen_at"],
        "resolved_at": None,
    }

    start = Barrier(4)

    def repeat_invalid(_):
        start.wait(timeout=5)
        check_refund(first_url, 400, "yookassa_invalid_response")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(repeat_invalid, range(4)))
    first_record, = journal()["records"]
    assert first_record["first_seen_at"] == initial_record["first_seen_at"]
    assert datetime.fromisoformat(first_record["last_seen_at"]) > datetime.fromisoformat(first_record["first_seen_at"])
    assert datetime.fromisoformat(first_record["last_seen_at"]).utcoffset() == timedelta(0)

    controls["override"] = {"amount": {"value": "12.00", "currency": "USD"}}
    check_refund(second_url, 400, "yookassa_invalid_response")
    second_record, repeated_first = journal()["records"]
    assert repeated_first == first_record
    assert journal(limit=1) == {"records": [second_record], "has_more": True}
    assert journal(order_id=order_id)["records"] == [second_record, first_record]
    assert journal(order_id=order_id[:-1])["records"] == []
    for query in ({"state": "unknown"}, {"limit": 0}, {"limit": 51}, {"order_id": "x" * 65}):
        assert client.get(endpoint, headers=owner, params=query).status_code == 422
    assert client.get(endpoint, headers=buyer).status_code == 403
    assert client.get(endpoint, headers=agent).status_code == 401

    controls["lose_read"] = True
    check_refund(second_url, 400, "yookassa_transport_error")
    controls["lose_read"] = False
    controls["payment"]["test"] = False
    check_refund(second_url, 400, "yookassa_invalid_response")
    payment_record, *refund_records = journal()["records"]
    assert payment_record["operation"] == "payment" and payment_record["resolved_at"] is None
    assert refund_records == [second_record, first_record]
    controls["lose_payment_read"] = True
    check_refund(second_url, 400, "yookassa_transport_error")
    assert journal()["records"] == [payment_record, second_record, first_record]
    controls["lose_payment_read"] = False
    controls["payment"]["test"] = True
    controls["lose_read"] = True
    check_refund(second_url, 400, "yookassa_transport_error")
    controls["lose_read"] = False
    assert journal()["records"] == [second_record, first_record]
    closed_payment, = journal(state="resolved")["records"]
    assert {**closed_payment, "resolved_at": None} == payment_record
    assert closed_payment["resolved_at"] >= payment_record["last_seen_at"]
    with session_scope(tenant_id=auth["X-Tenant-Id"]) as session:
        repo = PaymentsRepository(session)
        assert repo.get_by_id(payment_id)["status"] == "succeeded"
        assert {row["status"] for row in repo.list_refunds_for_payment(payment_id)} == {"pending"}
        order_status = session.scalar(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id})
        assert order_status == "paid"

    controls["override"] = {}
    controls["refund_status"] = "succeeded"

    def reject_after_update(*_args):
        raise ValueError("fixture_rollback")

    with monkeypatch.context() as failing:
        failing.setattr(PaymentService, "_build_refund_model", reject_after_update)
        check_refund(second_url, 400, "fixture_rollback")
    assert journal()["records"] == [second_record, first_record]
    assert journal(state="resolved")["records"] == [closed_payment]

    controls["refund_status"] = "pending"
    assert check_refund(second_url, 200)["status"] == "pending"
    assert journal()["records"] == [first_record]
    recorded_payment, closed_second = journal(state="resolved")["records"]
    assert recorded_payment == closed_payment
    assert closed_second["resolved_at"] >= second_record["last_seen_at"]
    assert {**closed_second, "resolved_at": None} == second_record

    controls["override"] = {"test": False}
    check_refund(second_url, 400, "yookassa_invalid_response")
    reopened, _ = journal()["records"]
    assert reopened["first_seen_at"] > closed_second["resolved_at"]
    assert journal(state="resolved")["records"] == [closed_payment, closed_second]

    controls["override"] = {}
    controls["refund_status"] = "succeeded"
    assert check_refund(first_url, 200)["status"] == "succeeded"
    assert journal()["records"] == [reopened]
    assert check_refund(second_url, 200)["status"] == "succeeded"
    assert journal() == {"records": [], "has_more": False}
    history = journal(state="resolved")["records"]
    assert len(history) == 4 and history[-2] == closed_second
    assert [row for row in history if row["operation"] == "payment"] == [closed_payment]
    assert all(record["resolved_at"] for record in history)
