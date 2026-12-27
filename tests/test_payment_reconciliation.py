from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from threading import Barrier, Event
from time import monotonic
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from src.core import db
from src.core.app import create_app
from src.core.db import session_scope
from checkout_legacy_test_support import YooKassaTestConnector, rotate_defaults
from src.core.repositories import payment_discrepancies
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.repositories.payments import PaymentsRepository
from src.core.services import payment_reconciliation as reconciliation

from test_yookassa_receipts import FISCAL


@pytest.fixture
def runtime_role():
    engines = (db._engine, reconciliation._engine, payment_discrepancies._journal_engine)
    role = f"reconciliation_test_{uuid4().hex}"
    with db._engine.begin() as conn:
        admin = conn.scalar(text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"))
        if admin:
            conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
            conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
            conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
            conn.exec_driver_sql(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}")

    def set_role(connection, *_):
        with connection.cursor() as cursor:
            cursor.execute(f"SET ROLE {role}")
        connection.commit()

    def reset_role(connection, *_):
        if connection is not None:
            with connection.cursor() as cursor:
                cursor.execute("RESET ROLE")
            connection.commit()

    if admin:
        for engine in engines:
            event.listen(engine, "checkout", set_role)
            event.listen(engine, "checkin", reset_role)
    try:
        with session_scope(tenant_id="", bind=reconciliation._engine) as session:
            assert session.execute(text("""
                SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user
            """)).one() == (False, False)
        yield
    finally:
        if admin:
            for engine in engines:
                event.remove(engine, "checkout", set_role)
                event.remove(engine, "checkin", reset_role)
            with db._engine.begin() as conn:
                conn.exec_driver_sql(f"DROP OWNED BY {role}")
                conn.exec_driver_sql(f"DROP ROLE {role}")


class Sandbox:
    def __init__(self):
        self.calls = []
        self.payments = {}
        self.refunds = {}
        self.shops = {}
        self.fail_reads = set()
        self.before_read = None

    def handle(self, request, connector):
        account = connector.shop_id
        path, method = request.url.path, request.method
        self.calls.append((account, method, path))
        expected = b64encode(f"{account}:secret-{account}".encode()).decode()
        assert request.headers["Authorization"] == f"Basic {expected}"
        if self.before_read:
            self.before_read(request)
        if path in self.fail_reads:
            raise httpx.ReadTimeout("fixture unavailable", request=request)
        if path == "/v3/me":
            return httpx.Response(200, json=self.shops.get(account, {"account_id": account, "test": True}))
        if path == "/v3/payments" and method == "POST":
            body = json.loads(request.content)
            ident = f"remote-{len(self.payments)}"
            assert body["amount"]["currency"] == "RUB"
            self.payments[account, ident] = {
                "id": ident, "amount": body["amount"], "metadata": body["metadata"], "test": True,
                "status": "pending", "receipt_registration": "pending" if body.get("receipt") else None,
            }
            return httpx.Response(200, json=self.payments[account, ident])
        if path.startswith("/v3/payments/") and path.endswith("/cancel") and method == "POST":
            ident = path.removeprefix("/v3/payments/").removesuffix("/cancel")
            payment = self.payments[account, ident]
            assert payment["status"] == "waiting_for_capture"
            assert request.headers["Idempotence-Key"] == f"cancel-{payment['metadata']['payment_id']}"
            assert json.loads(request.content) == {}
            payment["status"] = "canceled"
            return httpx.Response(200, json=payment)
        if path == "/v3/refunds" and method == "POST":
            body = json.loads(request.content)
            ident = f"refund-{len(self.refunds)}"
            self.refunds[account, ident] = {**body, "id": ident, "status": "pending"}
            return httpx.Response(200, json=self.refunds[account, ident])
        assert method == "GET"
        ident = path.rsplit("/", 1)[-1]
        objects = self.refunds if path.startswith("/v3/refunds/") else self.payments
        return httpx.Response(200, json=objects[account, ident])

    def payment(self, operation):
        return next(value for value in self.payments.values() if value["metadata"]["payment_id"] == operation["payment"])


@pytest.fixture
def shops(monkeypatch, runtime_role):
    sandbox = Sandbox()
    real_client = YooKassaTestConnector._client

    def local_client(connector):
        connector._transport = httpx.MockTransport(lambda request: sandbox.handle(request, connector))
        return real_client(connector)

    monkeypatch.setattr(YooKassaTestConnector, "_client", local_client)
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    monkeypatch.setenv("YOOKASSA_TEST_ENABLED", "1")
    monkeypatch.setenv("YOOKASSA_TEST_RECONCILIATION_ENABLED", "1")
    monkeypatch.setattr(reconciliation, "_sweeps", {})
    monkeypatch.setattr(reconciliation, "_last_tenant", "")
    marker = uuid4().hex[:12]
    shops, profiles, domains = {}, {}, {}
    for channel, account in (("web", "101"), ("agent", "202")):
        tenant = f"reconcile-{channel}-{marker}"
        host = f"{tenant}.example.test"
        offer = f"{tenant}-offer"
        secret_ref = f"RECONCILE_TEST_{account}"
        monkeypatch.setenv(secret_ref, f"secret-{account}")
        domains[host] = tenant
        profiles[tenant] = {
            "provider": "yookassa-test", "shop_id": account, "secret_ref": secret_ref,
            "return_url": f"https://{host}/return", "receipt": FISCAL,
        }
        token = f"buyer-{tenant}"
        integration = f"integration-{tenant}"
        shops[channel] = {
            "tenant": tenant, "host": host, "offer": offer, "account": account, "token": token,
            "integration": {"Authorization": f"Bearer {integration}"},
        }
        with session_scope(tenant_id=tenant) as session:
            fields = {"tenant": tenant, "email": f"buyer-{tenant}@example.test", "offer": offer, "key": integration}
            session.execute(text("INSERT INTO tenants (id, name) VALUES (:tenant, :tenant)"), fields)
            user = session.scalar(text("INSERT INTO users (email, is_confirmed) VALUES (:email, true) RETURNING id"), fields)
            AccessTokensRepository(session).create(user, token, datetime.now(timezone.utc) + timedelta(minutes=10))
            session.execute(text("INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:tenant, :user, 'owner')"),
                            {**fields, "user": user})
            session.execute(text("INSERT INTO api_keys (tenant_id, key, role) VALUES (:tenant, :key, 'readwrite')"), fields)
            session.execute(text("INSERT INTO products (id, external_id, title, tenant_id) VALUES (:tenant, :tenant, 'Product', :tenant)"), fields)
            session.execute(text("INSERT INTO offers (id, product_id, sku) VALUES (:offer, :tenant, 'sku')"), fields)
            session.execute(text("INSERT INTO stocks (offer_id, warehouse_id, qty) VALUES (:offer, 'main', 20)"), fields)
            session.execute(text("INSERT INTO prices (offer_id, amount, price_type, currency) VALUES (:offer, 20, 'regular', 'RUB')"), fields)
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps(domains))
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps(profiles))
    # No lifespan here. These tests run only the explicitly requested pass.
    with_client = TestClient(create_app())
    try:
        yield with_client, shops, profiles, sandbox
    finally:
        with_client.close()
        for profile in shops.values():
            with session_scope(tenant_id=profile["tenant"]) as session:
                for table in ("agent_checkout_quotes", "order_items", "payments", "orders"):
                    session.execute(text(f"DELETE FROM {table} WHERE tenant_id=:tenant"), profile)
                session.execute(text("DELETE FROM tenants WHERE id=:tenant"), profile)


def start(client, shop, channel):
    buyer = {"Host": shop["host"], "Authorization": f"Bearer {shop['token']}"}
    body = {"items": [{"offer_id": shop["offer"], "qty": 1}]}
    if channel == "web":
        created = client.post("/api/v1/orders", headers=buyer, json=body)
        assert created.status_code == 201, created.text
        response = client.post(f"/api/v1/orders/{created.json()['id']}/checkout/payment", headers=buyer)
    else:
        prefix = "/api/v1/agent-checkout"
        grant = client.post(f"{prefix}/grants", headers=buyer)
        assert grant.status_code == 201, grant.text
        agent = {**buyer, "Authorization": "Bearer " + grant.json()["agent_token"]}
        quote = client.post(f"{prefix}/quotes", headers=agent, json=body)
        assert quote.status_code == 201, quote.text
        quote_url = f"{prefix}/quotes/{quote.json()['id']}"
        assert client.post(quote_url + "/confirm", headers=buyer).status_code == 200
        response = client.post(quote_url + "/purchase", headers={**agent, "Idempotency-Key": "purchase"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["payment_status"] == "pending"
    return {**shop, "payment": result["payment_id"], "order": result["order_id"], "owner": buyer}


def stored(operation, *, tenant=None):
    with session_scope(tenant_id=tenant if tenant is not None else operation["tenant"]) as session:
        return session.execute(text("""
            SELECT p.status AS payment_status, o.status AS order_status, h.state AS stock_state,
                   to_jsonb(p) AS payment_data, to_jsonb(o) AS order_data, to_jsonb(h) AS stock_data,
                   receipt.registration_status, receipt.receipt
            FROM payments AS p
            JOIN orders AS o ON (o.id, o.tenant_id) = (p.order_id, p.tenant_id)
            JOIN agent_stock_reservations AS h ON (h.order_id, h.tenant_id) = (p.order_id, p.tenant_id)
            LEFT JOIN yookassa_payment_receipts AS receipt
                ON (receipt.payment_id, receipt.order_id, receipt.tenant_id) = (p.id, p.order_id, p.tenant_id)
            WHERE p.id = :payment
        """), operation).mappings().one_or_none()


def journal(client, operation, state="open"):
    result = client.get(
        f"/api/v1/seller/shops/{operation['tenant']}/payment-discrepancies",
        headers=operation["owner"], params={"order_id": operation["order"], "state": state},
    )
    assert result.status_code == 200, result.text
    return result.json()["records"]


def read_only(sandbox):
    assert sandbox.calls and all(method == "GET" for _, method, _ in sandbox.calls)


@pytest.mark.parametrize("rotate", [False, True])
def test_background_recovers_shop_and_agent_checkouts_and_known_refund(shops, monkeypatch, tmp_path, rotate):
    client, profiles, _, sandbox = shops
    web, agent = [start(client, profiles[channel], channel) for channel in ("web", "agent")]
    if rotate:
        rotate_defaults(monkeypatch, tmp_path, "payment")
    for op in web, agent:
        assert stored(op)["stock_state"] == "held"
        sandbox.payment(op)["status"] = "succeeded"
    sandbox.calls.clear()
    assert reconciliation.reconcile_once() == 2
    read_only(sandbox)
    for op in web, agent:
        assert (stored(op)["payment_status"], stored(op)["order_status"], stored(op)["stock_state"]) == (
            "succeeded", "paid", "consumed",
        )
        with session_scope(tenant_id=op["tenant"]) as session:
            assert session.scalar(text("""
                SELECT count(*) FROM payment_events WHERE payment_id=:payment AND event_type='intent.reconciled'
            """), op) == 1

    refunds = {}
    for op, amount in ((agent, "20.00"), (web, "10.00")):
        response = client.post("/api/v1/payments/refunds", headers={
            **op["integration"], "Idempotency-Key": "known-refund",
        }, json={"payment_id": op["payment"], "amount": amount})
        assert response.status_code == 201, response.text
        row = response.json()
        assert row["status"] == "pending"
        refunds[op["tenant"]] = sandbox.refunds[op["account"], row["provider_refund_id"]]

    # A lost POST response has no provider ID and must remain for the existing dispatch path.
    sandbox.fail_reads.add("/v3/refunds")
    lost = client.post("/api/v1/payments/refunds", headers={
        **web["integration"], "Idempotency-Key": "lost-refund",
    }, json={"payment_id": web["payment"], "amount": "5.00"})
    assert lost.status_code == 400
    assert lost.json()["error"]["message"] == "yookassa_transport_error"
    sandbox.fail_reads.clear()
    refunds[agent["tenant"]]["status"] = "succeeded"
    refunds[web["tenant"]]["status"] = "canceled"
    sandbox.calls.clear()
    assert reconciliation.reconcile_once() == 4  # Two pending receipts and two known refunds.
    read_only(sandbox)
    assert stored(agent)["payment_status"] == "refunded"
    assert stored(web)["payment_status"] == "succeeded"
    with session_scope(tenant_id=web["tenant"]) as session:
        refunds = PaymentsRepository(session).list_refunds_for_payment(web["payment"])
        assert {(row["status"], bool(row["provider_refund_id"])) for row in refunds} == {
            ("created", False), ("failed", True),
        }
    with session_scope(tenant_id=agent["tenant"]) as session:
        known, = PaymentsRepository(session).list_refunds_for_payment(agent["payment"])
        assert known["status"] == "succeeded"
    assert stored(web, tenant=agent["tenant"]) is None
    assert stored(agent, tenant="") is None
    assert journal(client, agent) == []



@pytest.mark.parametrize("channel", ["web", "agent"])
def test_checkout_refunds_use_saved_binding_for_api_get_and_background(shops, channel):
    client, stores, _, sandbox = shops
    op = start(client, stores[channel], channel)
    foreign = stores["agent" if channel == "web" else "web"]
    sandbox.payment(op).update(status="succeeded", receipt_registration="succeeded")
    assert reconciliation.reconcile_once() == 1
    assert (stored(op)["order_status"], stored(op)["stock_state"]) == ("paid", "consumed")
    endpoint = "/api/v1/payments/refunds"

    def refund(amount, key, auth=None):
        return client.post(endpoint, headers={**(op["integration"] if auth is None else auth), "Idempotency-Key": key},
                           json={"payment_id": op["payment"], "amount": amount})

    def stock_qty():
        with session_scope(tenant_id=op["tenant"]) as session:
            return session.scalar(text("SELECT qty FROM stocks WHERE offer_id = :offer AND warehouse_id = 'main'"), op)

    after_payment = stock_qty()
    assert after_payment == 19
    sandbox.calls.clear()
    as_foreign = {**foreign["integration"], "X-Tenant-Id": op["tenant"]}
    assert refund("7.25", "foreign", as_foreign).status_code == 404
    assert refund("7.25", "buyer", op["owner"]).status_code == 401
    assert not sandbox.calls

    response = refund("7.25", "partial")
    assert response.status_code == 201, response.text
    first = response.json()
    assert (first["status"], first["payment_id"], first["amount"], first["currency"]) == (
        "pending", op["payment"], 7.25, "RUB",
    )
    assert sandbox.calls == [
        (op["account"], "GET", "/v3/me"),
        (op["account"], "GET", f"/v3/payments/{sandbox.payment(op)['id']}"),
        (op["account"], "POST", "/v3/refunds"),
    ]
    first_url = f"{endpoint}/{first['id']}"
    wrong_amount = "8.00"
    sandbox.calls.clear()
    assert client.get(first_url, headers=as_foreign).status_code == 404
    assert client.get(first_url, headers=op["owner"]).status_code == 401
    assert refund(wrong_amount, "partial").status_code == 400
    assert not sandbox.calls
    repeat = refund("7.25", "partial")
    assert repeat.status_code == 201 and repeat.json()["id"] == first["id"]
    read_only(sandbox)

    remote_first = sandbox.refunds[op["account"], first["provider_refund_id"]]
    remote_first.update(status="succeeded", payment_id="foreign-provider-payment")
    sandbox.calls.clear()
    mismatch = client.get(first_url, headers=op["integration"])
    assert mismatch.status_code == 400 and mismatch.json()["error"]["message"] == "yookassa_invalid_response"
    assert (stored(op)["order_status"], stored(op)["stock_state"]) == ("paid", "consumed")
    case, = journal(client, op)
    assert case["operation"] == "refund" and case["resolved_at"] is None
    remote_first["payment_id"] = sandbox.payment(op)["id"]
    acquired = client.get(first_url, headers=op["integration"])
    assert acquired.status_code == 200 and acquired.json()["status"] == "succeeded"
    assert not journal(client, op) and journal(client, op, "resolved")[0]["first_seen_at"] == case["first_seen_at"]
    read_only(sandbox)
    assert (stored(op)["payment_status"], stored(op)["order_status"]) == ("succeeded", "paid")

    sandbox.calls.clear()
    full = refund("12.75", "remainder")
    assert full.status_code == 201, full.text
    remainder = full.json()
    assert remainder["status"] == "pending" and remainder["id"] != first["id"]
    assert [(method, path) for _, method, path in sandbox.calls if method != "GET"] == [("POST", "/v3/refunds")]
    provider_refund = sandbox.refunds[op["account"], remainder["provider_refund_id"]]
    assert provider_refund["amount"] == {"value": "12.75", "currency": "RUB"}
    assert provider_refund["payment_id"] == sandbox.payment(op)["id"]

    provider_refund["status"] = "succeeded"
    sandbox.calls.clear()
    # Observe the database before issuing an API GET, so only the background pass can settle this refund.
    assert reconciliation.reconcile_once() == 1
    read_only(sandbox)
    state = stored(op)
    assert (state["payment_status"], state["order_status"], state["stock_state"]) == (
        "refunded", "refunded", "consumed",
    )
    with session_scope(tenant_id=op["tenant"]) as session:
        refunds = PaymentsRepository(session).list_refunds_for_payment(op["payment"])
        assert {(row["id"], row["amount"], row["status"]) for row in refunds} == {
            (first["id"], Decimal("7.25"), "succeeded"), (remainder["id"], Decimal("12.75"), "succeeded"),
        }
    assert stock_qty() == after_payment
    assert len(sandbox.payments) == 1 and len(sandbox.refunds) == 2

    sandbox.calls.clear()
    replay = refund("12.75", "remainder")
    assert replay.status_code == 201 and replay.json()["id"] == remainder["id"]
    direct = client.get(f"{endpoint}/{remainder['id']}", headers=op["integration"])
    assert direct.status_code == 200 and direct.json()["status"] == "succeeded"
    assert not sandbox.calls


@pytest.mark.parametrize("channel", ["web", "agent"])
def test_authorized_test_payment_cancel_releases_stock_once(shops, channel):
    client, stores, _, sandbox = shops
    op = start(client, stores[channel], channel)
    foreign = stores["agent" if channel == "web" else "web"]
    endpoint = f"/api/v1/payments/intents/{op['payment']}"
    buyer_cancel = f"/api/v1/orders/{op['order']}/cancel"
    payment = sandbox.payment(op)

    def stock():
        with session_scope(tenant_id=op["tenant"]) as session:
            return session.execute(text("""
                SELECT stocks.qty, COALESCE((
                    SELECT SUM(i.qty)
                    FROM agent_stock_reservation_items i
                    JOIN agent_stock_reservations h USING (order_id)
                    WHERE h.tenant_id = :tenant AND h.state = 'held' AND i.offer_id = :offer
                ), 0) AS held
                FROM stocks WHERE offer_id=:offer AND warehouse_id='main'
            """), op).one()

    assert stock() == (20, 1)
    sandbox.calls.clear()
    as_foreign = {**foreign["integration"], "X-Tenant-Id": op["tenant"]}
    assert client.post(endpoint, headers=as_foreign).status_code == 404
    assert client.post(endpoint, headers=op["owner"]).status_code == 401
    if channel == "web":
        assert client.post(buyer_cancel, headers=op["owner"]).status_code == 409
    assert not sandbox.calls
    assert (stored(op)["payment_status"], stored(op)["stock_state"]) == ("pending", "held")

    pending = client.post(endpoint, headers=op["integration"])
    assert pending.status_code == 200 and pending.json()["status"] == "pending"
    read_only(sandbox)
    assert stock() == (20, 1)
    payment["status"] = "waiting_for_capture"
    sandbox.calls.clear()
    # The scheduler reads a payment waiting for capture without canceling it.
    assert reconciliation.reconcile_once() == 1
    read_only(sandbox)
    assert payment["status"] == "waiting_for_capture" and stock() == (20, 1)
    sandbox.calls.clear()

    start_both = Barrier(2)

    def cancel():
        start_both.wait(timeout=5)
        return client.post(endpoint, headers={**op["integration"], "Idempotency-Key": "cancel"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, replay = [task.result(timeout=10) for task in (pool.submit(cancel), pool.submit(cancel))]
    for response in first, replay:
        assert response.status_code == 200 and response.json()["status"] == "cancelled", response.text
    provider_payment = f"/v3/payments/{payment['id']}"
    assert sandbox.calls == [
        (op["account"], "GET", "/v3/me"),
        (op["account"], "GET", provider_payment),
        (op["account"], "POST", provider_payment + "/cancel"),
    ]
    state = stored(op)
    assert (state["payment_status"], state["order_status"], state["stock_state"]) == (
        "cancelled", "payment_failed", "released",
    )
    assert stock() == (20, 0)
    sandbox.calls.clear()
    assert client.post(endpoint, headers=op["integration"]).json() == first.json()
    assert stored(op) == state and stock() == (20, 0)
    assert reconciliation.reconcile_once() == 0
    assert not sandbox.calls


@pytest.mark.parametrize("channel", ["web", "agent"])
def test_integration_cancel_preserves_payment_already_paid_at_provider(shops, channel):
    client, stores, _, sandbox = shops
    op = start(client, stores[channel], channel)
    endpoint = f"/api/v1/payments/intents/{op['payment']}"
    sandbox.payment(op).update(status="succeeded", receipt_registration="succeeded")
    sandbox.calls.clear()
    result = client.post(endpoint, headers=op["integration"])
    assert result.status_code == 200 and result.json()["status"] == "succeeded", result.text
    assert sandbox.calls == [
        (op["account"], "GET", "/v3/me"),
        (op["account"], "GET", f"/v3/payments/{sandbox.payment(op)['id']}"),
    ]
    state = stored(op)
    assert (state["payment_status"], state["order_status"], state["stock_state"]) == ("succeeded", "paid", "consumed")
    sandbox.calls.clear()
    assert client.post(endpoint, headers=op["integration"]).json() == result.json()
    if channel == "web":
        assert client.post(f"/api/v1/orders/{op['order']}/cancel", headers=op["owner"]).status_code == 409
    assert stored(op) == state and not sandbox.calls


def test_web_refund_rejects_missing_or_inconsistent_saved_reservation(shops, monkeypatch):
    client, stores, profiles, sandbox = shops
    op = start(client, stores["web"], "web")
    sandbox.payment(op).update(status="succeeded", receipt_registration="succeeded")
    assert reconciliation.reconcile_once() == 1
    assert stored(op)["payment_status"] == "succeeded"
    endpoint = "/api/v1/payments/refunds"

    def post(key):
        return client.post(endpoint, headers={**op["integration"], "Idempotency-Key": key},
                           json={"payment_id": op["payment"], "amount": "5.00"})

    # The refund exists through the public creation path, so the GET validates the same binding.
    sandbox.calls.clear()
    with monkeypatch.context() as changed_profile:
        configured = {**profiles, op["tenant"]: profiles[stores["agent"]["tenant"]]}
        changed_profile.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps(configured))
        original = post("pending")
    assert original.status_code == 201, original.text
    assert {account for account, _, _ in sandbox.calls} == {op["account"]}
    refund_url = f"{endpoint}/{original.json()['id']}"
    cancel_url = f"/api/v1/payments/intents/{op['payment']}"
    sandbox.calls.clear()
    for field, altered in (
        ("payment_id", "not-the-source-payment"), ("payment_provider", "dev"), ("payment_amount", Decimal("19.99")),
        ("currency", "USD"), ("payment_secret_ref", None), ("payment_shop_id", "invalid-shop"),
    ):
        with session_scope(tenant_id=op["tenant"]) as session:
            saved = session.scalar(text(f"SELECT {field} FROM agent_stock_reservations WHERE order_id=:order"), op)
            session.execute(text(f"UPDATE agent_stock_reservations SET {field}=:value WHERE order_id=:order"),
                            {**op, "value": altered})
        for result in (
            post(f"wrong-{field}"), client.get(refund_url, headers=op["integration"]),
            client.post(cancel_url, headers=op["integration"]),
        ):
            assert result.status_code == 400 and result.json()["error"]["message"] == "payment_provider_unavailable"
        with session_scope(tenant_id=op["tenant"]) as session:
            session.execute(text(f"UPDATE agent_stock_reservations SET {field}=:value WHERE order_id=:order"),
                            {**op, "value": saved})

    with session_scope(tenant_id=op["tenant"]) as session:
        session.execute(text("DELETE FROM agent_stock_reservations WHERE order_id = :order"), op)
    assert post("no-reservation").status_code == 400
    assert client.get(refund_url, headers=op["integration"]).status_code == 400
    assert client.post(cancel_url, headers=op["integration"]).status_code == 400
    assert reconciliation.reconcile_once() == 1
    with session_scope(tenant_id=op["tenant"]) as session:
        existing, = PaymentsRepository(session).list_refunds_for_payment(op["payment"])
        assert existing["id"] == original.json()["id"] and existing["status"] == "pending"
    assert not sandbox.calls

def test_background_transport_retry_and_discrepancy_keeps_order_and_stock(shops):
    client, profiles, _, sandbox = shops
    web = start(client, profiles["web"], "web")
    before = stored(web)
    payment = sandbox.payment(web)
    ident = payment["id"]
    path = f"/v3/payments/{ident}"
    sandbox.calls.clear()
    sandbox.fail_reads.add(path)
    assert reconciliation.reconcile_once() == 1
    assert stored(web) == before and not journal(client, web)
    sandbox.fail_reads.clear()
    payment.update(status="succeeded", id="wrong-id")
    reconciliation.reconcile_once()
    initial, = journal(client, web)
    assert initial["operation"] == "payment" and initial["resolved_at"] is None
    payment["id"] = ident
    payment["amount"] = {"value": "20.01", "currency": "RUB"}
    reconciliation.reconcile_once()
    repeated, = journal(client, web)
    assert repeated["first_seen_at"] == initial["first_seen_at"]
    assert repeated["last_seen_at"] > initial["last_seen_at"]
    assert stored(web) == before
    sandbox.fail_reads.add(path)
    reconciliation.reconcile_once()
    assert journal(client, web) == [repeated]
    sandbox.fail_reads.clear()
    payment["amount"] = {"value": "20.00", "currency": "RUB"}
    reconciliation.reconcile_once()
    assert stored(web)["payment_status"] == "succeeded"
    assert not journal(client, web)
    closed, = journal(client, web, "resolved")
    assert closed["resolved_at"] is not None and closed["first_seen_at"] == initial["first_seen_at"]
    read_only(sandbox)


def test_background_mismatched_refund_source_and_refund_keep_separate_history(shops):
    client, profiles, _, sandbox = shops
    op = start(client, profiles["agent"], "agent")
    payment = sandbox.payment(op)
    payment.update(status="succeeded", receipt_registration="succeeded")
    reconciliation.reconcile_once()
    response = client.post("/api/v1/payments/refunds", headers={
        **op["integration"], "Idempotency-Key": "refund-scope",
    }, json={"payment_id": op["payment"], "amount": "10.00"})
    assert response.status_code == 201, response.text
    refund = sandbox.refunds[op["account"], response.json()["provider_refund_id"]]
    before = stored(op)
    sandbox.calls.clear()
    payment["test"] = False
    reconciliation.reconcile_once()
    opened, = journal(client, op)
    assert opened["operation"] == "payment"
    payment["test"] = True
    refund.update(status="succeeded", amount={"value": "10.01", "currency": "RUB"})
    reconciliation.reconcile_once()
    refund_case, = journal(client, op)
    prior_case, = journal(client, op, "resolved")
    assert refund_case["operation"] == "refund" and prior_case["operation"] == "payment"
    assert stored(op) == before
    refund["amount"]["value"] = "10.00"
    reconciliation.reconcile_once()
    assert not journal(client, op)
    assert {row["operation"] for row in journal(client, op, "resolved")} == {"payment", "refund"}
    assert stored(op) == before  # A partial refund leaves the already paid order intact.
    read_only(sandbox)


def test_background_needs_active_shop_current_binding_and_verified_test_account(shops, monkeypatch):
    client, stores, profiles, sandbox = shops
    web, agent = [start(client, stores[channel], channel) for channel in ("web", "agent")]
    before = {op["tenant"]: stored(op) for op in (web, agent)}
    sandbox.calls.clear()
    monkeypatch.delenv("YOOKASSA_TEST_RECONCILIATION_ENABLED")
    assert reconciliation.reconcile_once() == 0
    monkeypatch.setenv("YOOKASSA_TEST_RECONCILIATION_ENABLED", "1")
    with monkeypatch.context() as legacy:
        legacy.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
        assert reconciliation.reconcile_once() == 0
    assert not sandbox.calls

    with session_scope(tenant_id=agent["tenant"]) as session:
        session.execute(text("UPDATE tenants SET enabled=false WHERE id=:tenant"), agent)
    for replacement in ({}, {"shop_id": agent["account"]}, {"secret_ref": profiles[agent["tenant"]]["secret_ref"]}):
        profile = {web["tenant"]: {**profiles[web["tenant"]], **replacement}} if replacement else {}
        monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({**profile, agent["tenant"]: profiles[agent["tenant"]]}))
        reconciliation.reconcile_once()
        assert not sandbox.calls

    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps(profiles))
    for answer in ({"account_id": agent["account"], "test": True}, {"account_id": web["account"], "test": False}):
        sandbox.shops[web["account"]] = answer
        reconciliation.reconcile_once()
        assert sandbox.calls == [(web["account"], "GET", "/v3/me")]
        sandbox.calls.clear()
    assert all(stored(op) == before[op["tenant"]] for op in (web, agent))
    assert not journal(client, web)


def test_background_serializes_parallel_pass_and_moves_past_locked_work(shops, monkeypatch):
    client, stores, _, sandbox = shops
    agent, web = [start(client, stores[channel], channel) for channel in ("agent", "web")]
    sandbox.payment(web)["status"] = sandbox.payment(agent)["status"] = "succeeded"
    sandbox.calls.clear()
    with session_scope(tenant_id="", bind=reconciliation._engine) as other_worker:
        other_worker.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('onesell:test-payment-reconciliation', 0))"))
        assert reconciliation.reconcile_once() == 0
        assert not sandbox.calls

    entered, finish = Event(), Event()

    def hold_http(request):
        if not entered.is_set():
            entered.set()
            assert finish.wait(timeout=5)

    sandbox.before_read = hold_http
    with session_scope(tenant_id=agent["tenant"]) as blocker:
        PaymentsRepository(blocker).get_by_id(agent["payment"], lock=True)
        with ThreadPoolExecutor(max_workers=1) as pool:
            in_progress = pool.submit(reconciliation.reconcile_once)
            try:
                assert entered.wait(timeout=4)
                assert reconciliation.reconcile_once() == 0
            finally:
                finish.set()
            assert in_progress.result(timeout=5) == 2
        assert {account for account, _, _ in sandbox.calls} == {web["account"]}
    assert stored(agent)["payment_status"] == "pending"
    assert stored(web)["payment_status"] == "succeeded"
    # Simulate fresh scheduler process state. Discovery depends on persisted checkout rows.
    monkeypatch.setattr(reconciliation, "_sweeps", {})
    monkeypatch.setattr(reconciliation, "_last_tenant", "")
    sandbox.calls.clear()
    assert reconciliation.reconcile_once() == 2
    assert stored(agent)["payment_status"] == "succeeded"
    assert [(a, path) for a, method, path in sandbox.calls if a == agent["account"]] == [
        (agent["account"], "/v3/me"), (agent["account"], f"/v3/payments/{sandbox.payment(agent)['id']}"),
    ]
    read_only(sandbox)


def test_app_startup_rediscoveries_use_the_database_after_restart(shops, monkeypatch):
    client, stores, _, sandbox = shops
    web = start(client, stores["web"], "web")
    actual_pass = reconciliation.reconcile_once
    sandbox.calls.clear()

    for remote_status in ("pending", "succeeded"):
        sandbox.payment(web)["status"] = remote_status
        monkeypatch.setattr(reconciliation, "_sweeps", {})
        monkeypatch.setattr(reconciliation, "_last_tenant", "")
        completed = Event()
        counts = []

        def observed_pass():
            try:
                counts.append(actual_pass())
            finally:
                completed.set()

        monkeypatch.setattr(reconciliation, "reconcile_once", observed_pass)
        with TestClient(create_app()):
            assert completed.wait(timeout=5) and counts == [1]
            assert stored(web)["payment_status"] == remote_status
    read_only(sandbox)


def test_background_budget_keeps_progress_between_shops_and_operations(shops, monkeypatch):
    client, stores, _, sandbox = shops
    first = start(client, stores["agent"], "agent")
    second = start(client, stores["agent"], "agent")
    web = start(client, stores["web"], "web")
    monkeypatch.setattr(reconciliation, "MAX_OPERATIONS", 1)
    monkeypatch.setattr(reconciliation, "MAX_TENANTS", 1)
    sandbox.fail_reads.add(f"/v3/payments/{sandbox.payment(first)['id']}")
    sandbox.calls.clear()
    passes = [reconciliation.reconcile_once() for _ in range(3)]
    assert passes == [1, 1, 1]
    paths = [path for _, _, path in sandbox.calls if path.startswith("/v3/payments/")]
    assert paths == [f"/v3/payments/{sandbox.payment(op)['id']}" for op in (first, web, second)]
    read_only(sandbox)
    sandbox.calls.clear()
    monkeypatch.setattr(reconciliation, "PASS_SECONDS", 0)
    assert reconciliation.reconcile_once() == 0 and not sandbox.calls


def test_background_ignores_response_arriving_after_its_deadline(shops, monkeypatch):
    client, stores, _, sandbox = shops
    web = start(client, stores["web"], "web")
    before = stored(web)
    payment = sandbox.payment(web)
    payment["status"] = "succeeded"
    deadline_elapsed = False

    def before_response(request):
        nonlocal deadline_elapsed
        if request.url.path == f"/v3/payments/{payment['id']}":
            deadline_elapsed = True

    sandbox.before_read = before_response
    from importlib import import_module

    package = import_module(YooKassaTestConnector.__module__)
    monkeypatch.setattr(package, "monotonic", lambda: monotonic() + (60 if deadline_elapsed else 0))
    sandbox.calls.clear()
    assert reconciliation.reconcile_once() == 1
    assert deadline_elapsed and stored(web) == before
    assert not journal(client, web)
    read_only(sandbox)
    sandbox.before_read = None
    deadline_elapsed = False
    assert reconciliation.reconcile_once() == 1
    assert stored(web)["payment_status"] == "succeeded"


def test_background_finishes_only_pending_receipt_on_verified_paid_checkout(shops):
    client, stores, _, sandbox = shops
    web, agent = [start(client, stores[channel], channel) for channel in ("web", "agent")]
    for op in web, agent:
        sandbox.payment(op)["status"] = "succeeded"
    reconciliation.reconcile_once()
    before = {op["tenant"]: stored(op) for op in (web, agent)}
    assert all(row["payment_status"] == "succeeded" and row["registration_status"] == "pending" for row in before.values())
    payment_discrepancies.record_invalid_response(agent["tenant"], agent["order"], "payment", agent["payment"])
    initial_journal = journal(client, agent)
    sandbox.calls.clear()

    web_payment, agent_payment = sandbox.payment(web), sandbox.payment(agent)
    web_path = f"/v3/payments/{web_payment['id']}"
    sandbox.fail_reads.add(web_path)
    agent_payment.update(status="waiting_for_capture", receipt_registration="succeeded")
    reconciliation.reconcile_once()
    assert all(stored(op) == before[op["tenant"]] for op in (web, agent))
    assert journal(client, agent) == initial_journal and not journal(client, web)

    sandbox.fail_reads.clear()
    web_payment.pop("receipt_registration")
    remote_id = agent_payment["id"]
    agent_payment.update(status="succeeded", id="irrelevant", receipt_registration="succeeded")
    reconciliation.reconcile_once()
    assert all(stored(op) == before[op["tenant"]] for op in (web, agent))
    assert journal(client, agent) == initial_journal and not journal(client, web)

    web_payment["receipt_registration"] = "succeeded"
    agent_payment.update(id=remote_id, receipt_registration="canceled")
    reconciliation.reconcile_once()
    for op, expected in ((web, "succeeded"), (agent, "canceled")):
        assert dict(stored(op)) == {**before[op["tenant"]], "registration_status": expected}
    assert journal(client, agent) == initial_journal
    assert not journal(client, agent, "resolved")
    read_only(sandbox)

    sandbox.calls.clear()
    web_payment["receipt_registration"] = "canceled"
    agent_payment["receipt_registration"] = "succeeded"
    assert reconciliation.reconcile_once() == 0
    assert not sandbox.calls
    assert stored(web)["registration_status"] == "succeeded"
    assert stored(agent)["registration_status"] == "canceled"


@pytest.mark.parametrize("guest_checkout", [True, False], ids=["guest", "buyer"])
def test_adapter_summary_routes_bound_historical_payment_before_currency_scale(shops, monkeypatch, guest_checkout):
    from base64 import urlsafe_b64encode

    from test_checkout_adapters_v1 import FRONT, profile, put

    client, stores, _, sandbox = shops
    shop, foreign = stores["web"], stores["agent"]
    tenant = shop["tenant"]
    discover_tenants = reconciliation.maintenance_tenants

    def simulator_tenants():
        found = discover_tenants()
        scope = {shop["tenant"], foreign["tenant"]}
        assert scope <= set(found)
        # This simulator owns only these shops. The sweep limit and fairness
        # across other enrolled shops are checked by the worker budget tests.
        return [tenant_id for tenant_id in found if tenant_id in scope]

    monkeypatch.setattr(reconciliation, "maintenance_tenants", simulator_tenants)
    host = {"Host": shop["host"]}
    buyer = {**host, "Authorization": f"Bearer {shop['token']}"}
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1", "1")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_CURRENCY_SCALES", '{"EUR":2,"JPY":0}')
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_INSTALLED", "payment:fixture-pay@1.0.0")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_SHOPS", json.dumps({tenant: ["payment:fixture-pay"]}))
    monkeypatch.setenv("CHECKOUT_PROVIDER_ENCRYPTION_KEY", urlsafe_b64encode(bytes(range(32))).decode())

    actor = host if guest_checkout else buyer
    body = {"items": [{"offer_id": shop["offer"], "qty": 1}]}
    if guest_checkout:
        body["guest_email"] = "checkout-fixture@example.test"

    created = client.post("/api/v1/orders", headers=actor, json=body)
    assert created.status_code == 201, created.text
    order_id = created.json()["id"]
    owner = {**actor, "X-Guest-Order-Session": created.headers["X-Guest-Order-Session"]} if guest_checkout else buyer
    legacy_url = f"/api/v1/orders/{order_id}/checkout/payment"
    url = f"{FRONT}/orders/{order_id}/summary"

    # Before a payment is pinned these records do not establish which path owns payment.
    unbound = client.get(url, headers=owner)
    assert unbound.status_code == 503 and unbound.json()["error"]["code"] == "checkout_adapter_currency_scale_unavailable"
    started = client.post(legacy_url, headers=owner)
    assert started.status_code == 200 and started.json()["payment_status"] == "pending", started.text
    payment_id = started.json()["payment_id"]
    pending = client.get(url, headers=owner)
    assert pending.status_code == 404 and pending.json()["error"]["code"] == "checkout_adapter_historical_payment"
    sandbox.payment({"payment": payment_id}).update(status="succeeded", receipt_registration="succeeded")
    assert reconciliation.reconcile_once() == 1
    refund = client.post("/api/v1/payments/refunds", headers={**shop["integration"], "Idempotency-Key": "legacy-summary"},
                         json={"payment_id": payment_id, "amount": "7.25"})
    assert refund.status_code == 201, refund.text
    sandbox.refunds[shop["account"], refund.json()["provider_refund_id"]]["status"] = "succeeded"
    assert reconciliation.reconcile_once() == 1

    sandbox.calls.clear()
    denied = client.get(url, headers={**owner, "Host": foreign["host"]})
    assert denied.status_code == 404 and denied.json()["error"]["code"] == "order_not_found", denied.text
    wrong_owner = {**host, "X-Guest-Order-Session": "x" * 43}
    denied = client.get(url, headers=wrong_owner)
    assert denied.status_code == 404 and denied.json()["error"]["code"] == "order_not_found", denied.text
    assert "X-Sale-Terms-Version" not in denied.headers
    legacy = client.get(url, headers=owner)
    assert legacy.status_code == 404, legacy.text
    assert legacy.json()["error"]["code"] == "checkout_adapter_historical_payment"
    assert legacy.headers["Cache-Control"] == "no-store"
    assert not sandbox.calls

    historical = client.get(legacy_url, headers=owner)
    assert historical.status_code == 200, historical.text
    assert historical.json()["payment_status"] == "succeeded"
    assert historical.json()["currency"] == "RUB"
    assert historical.json()["refund_summary"] == {"currency": "RUB", "refunded_amount": "7.25",
                                                   "pending_amount": "0.00"}
    assert all(method == "GET" for _, method, _ in sandbox.calls)

    # The same tenant still uses the normal neutral summary for a new checkout.
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("UPDATE prices SET currency='EUR' WHERE offer_id=:offer"), shop)
    neutral = client.post("/api/v1/orders", headers=actor, json=body)
    assert neutral.status_code == 201, neutral.text
    neutral_owner = {**actor, "X-Guest-Order-Session": neutral.headers["X-Guest-Order-Session"]} if guest_checkout else buyer
    neutral_base = f"{FRONT}/orders/{neutral.json()['id']}"
    available = client.get(neutral_base + "/summary", headers=neutral_owner)
    assert available.status_code == 200 and available.json()["can_start_payment"], available.text
    assert available.json()["money"] == {"currency": "EUR", "minor_units": 2000, "scale": 2}

    profile_id = str(uuid4())
    try:
        version = put(client, tenant, buyer, profile_id, profile("payment", "main"))
        payment = client.post(neutral_base + "/payment", headers=neutral_owner,
                              json={"profile_id": profile_id, "profile_version": version, "method_id": "card"})
        assert payment.status_code == 200 and payment.json()["status"] == "unknown", payment.text
        sandbox.calls.clear()
        old_entry = client.post(f"/api/v1/orders/{neutral.json()['id']}/checkout/payment", headers=neutral_owner)
        assert old_entry.status_code == 200 and old_entry.json()["payment_status"] == "pending", old_entry.text
        assert old_entry.json()["payment_id"] == payment.json()["operation_id"]
        assert not sandbox.calls

        # A neutral v1.0.0 attempt has no frozen scale. Missing policy still fails closed.
        monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_CURRENCY_SCALES", '{"JPY":0}')
        unavailable = client.get(neutral_base + "/summary", headers=neutral_owner)
        assert unavailable.status_code == 503, unavailable.text
        assert unavailable.json()["error"]["code"] == "checkout_adapter_currency_scale_unavailable"
    finally:
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("DELETE FROM checkout_adapter_operations WHERE tenant_id=:tenant"), {"tenant": tenant})
            session.execute(text("DELETE FROM checkout_adapter_profiles WHERE tenant_id=:tenant"), {"tenant": tenant})
