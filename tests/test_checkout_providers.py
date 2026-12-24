import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from secrets import token_urlsafe
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.core import db
from src.core.api.sale_terms import SaleTermsRepository, ShopSaleSettings
from src.core.db import session_scope
from src.core.payments.connectors.yookassa import YooKassaTestConnector
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.services import checkout_shipping
from src.core.services.payment_reconciliation import reconcile_once

from test_agent_checkout import checkout
from test_saas_order_checkout import ORDERS, storefront
from test_sale_terms_acceptance import configured_sale
from test_storefront_order_payment import GUEST_SESSION
from test_yookassa_receipts import CONTACT, FISCAL, configure as configure_payment, profile as payment_profile


PROVIDERS = "/api/v1/checkout/providers"
QUOTE = "/api/v1/checkout/shipping/quote"
REFUNDS = "/api/v1/payments/refunds"
CITY = {"code": 44, "name": "Москва"}
PICKUP = {"code": "MSK1", "address": "Москва, Тестовая улица, 1"}
BOX = {"weight": 500, "length": 20, "width": 15, "height": 10}
CONFIG_KEY = "CDEK_TEST_TENANT_CONFIG"
SIGN_KEY = "CHECKOUT_SHIPPING_QUOTE_SECRET"


def profile(offer):
    return {
        "client_id_ref": "TEST_CDEK_CLIENT_ID", "client_secret_ref": "TEST_CDEK_CLIENT_SECRET",
        "origin_city_code": 270, "tariff_code": 136, "cities": [CITY], "packages": {offer: BOX},
    }


def publish(tenant, settings, expected=None):
    with session_scope(tenant_id=tenant) as session:
        return SaleTermsRepository(session, tenant).publish(ShopSaleSettings.model_validate(settings), expected).version


@pytest.fixture
def carrier(storefront, monkeypatch):
    client, shop, offer, host, foreign, integration, buyer_token = storefront
    for name, value in {
        "CDEK_TEST_ENABLED": "1", SIGN_KEY: "synthetic-signing-key-with-at-least-32-bytes",
        CONFIG_KEY: json.dumps({shop: profile(offer)}), "TEST_CDEK_CLIENT_ID": "test-cdek-client-id",
        "TEST_CDEK_CLIENT_SECRET": "test-cdek-client-secret", "RATE_LIMIT_BURST": "200",
    }.items():
        monkeypatch.setenv(name, value)
    terms = publish(shop, configured_sale())
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE prices SET currency = 'RUB', amount = 1250.50 WHERE offer_id = :offer"),
                        {"offer": offer})
        session.execute(text("UPDATE stocks SET qty = 4 WHERE offer_id = :offer"), {"offer": offer})
    return client, shop, offer, host, foreign, integration, buyer_token, terms


@pytest.fixture
def cdek(monkeypatch):
    calls = []
    controls = {"state": "ok", "many": 0}

    def estimate(packages):
        assert 1 <= len(packages) <= 100 and all(package == BOX for package in packages)
        state = controls["state"]
        points = ([{"code": f"MSK-{i:04}", "address": PICKUP["address"]} for i in range(controls["many"])]
                  or [PICKUP])
        return state, points

    if os.getenv("CHECKOUT_TEST_INSTALLED_CONNECTORS") == "1":
        from onesell_connector_cdek import CdekClient, CdekError

        def transport(request):
            assert request.url.host == "api.edu.cdek.ru"
            calls.append((request.method, request.url.path))
            if request.url.path == "/v2/oauth/token":
                assert request.method == "POST"
                assert b"client_id=test-cdek-client-id" in request.content
                return httpx.Response(200, json={"access_token": "synthetic-cdek-bearer"})
            assert request.headers["authorization"] == "Bearer synthetic-cdek-bearer"
            if request.url.path == "/v2/calculator/tariff":
                assert request.method == "POST"
                body = json.loads(request.content)
                assert body == {
                    "type": 1, "tariff_code": 136, "from_location": {"code": 270}, "to_location": {"code": 44},
                    "packages": body["packages"],
                }
                state, _ = estimate(body["packages"])
                if state == "unavailable":
                    return httpx.Response(503)
                if state == "no_tariff":
                    return httpx.Response(422)
                return httpx.Response(200, json={"total_sum": 345.5, "currency": "RUB", "period_min": 1,
                                               "period_max": 2})
            assert (request.method, request.url.path) == ("GET", "/v2/deliverypoints")
            assert request.url.params["city_code"] == "44"
            _, points = estimate([BOX])
            return httpx.Response(200, json=[] if controls["state"] == "no_points" else [
                {"type": "PVZ", "is_handout": True, "code": point["code"], "location": {
                    "city_code": 44, "address": point["address"],
                }} for point in points
            ])

        class TestCdek(CdekClient):
            def __init__(self, client_id, client_secret):
                super().__init__(client_id, client_secret, transport=httpx.MockTransport(transport))
    else:
        class CdekError(ValueError):
            pass

        class TestCdek:
            def __init__(self, client_id, client_secret):
                if not client_id or not client_secret:
                    raise CdekError("cdek_invalid_credentials")

            def quote(self, *, origin_city_code, destination_city_code, tariff_code, packages):
                assert (origin_city_code, destination_city_code, tariff_code) == (270, 44, 136)
                calls.append(("POST", "/v2/calculator/tariff"))
                state, points = estimate(packages)
                if state != "ok":
                    raise CdekError({"no_points": "cdek_no_points", "no_tariff": "cdek_no_tariff",
                                     "unavailable": "cdek_http_error"}[state])
                return {"fee": "345.50", "currency": "RUB", "min_days": 1, "max_days": 2, "points": points}

    monkeypatch.setattr(checkout_shipping, "_cdek_package", lambda: (TestCdek, CdekError))
    return calls, controls


def request_quote(client, host, offer, qty=1, **change):
    return client.post(QUOTE, headers=host, json={
        "provider": "cdek", "city_code": CITY["code"], "items": [{"offer_id": offer, "qty": qty}], **change,
    })


def carrier_order(offer, quote, version, **change):
    return {
        "items": [{"offer_id": offer, "qty": 1, "price": 0.01}], "total": 0.01, "guest_email": CONTACT,
        "fulfillment_method": "carrier", "shipping_quote_id": quote, "pickup_point_code": PICKUP["code"],
        "sale_terms_acceptance": {"version": version}, **change,
    }


@pytest.fixture
def checkout_sellers(carrier):
    _, shop, *_ = carrier
    tokens, ids = {}, []
    with session_scope(tenant_id=shop) as session:
        for role in ("owner", "staff"):
            user_id = session.scalar(text("INSERT INTO users (email, is_confirmed) VALUES (:email, true) RETURNING id"),
                                     {"email": f"{role}-{shop}@example.test"})
            ids.append(user_id)
            token = token_urlsafe(32)
            AccessTokensRepository(session).create(user_id, token, datetime.now(timezone.utc) + timedelta(minutes=10))
            session.execute(text("INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:tenant, :user, :role)"),
                            {"tenant": shop, "user": user_id, "role": role})
            tokens[role] = {"Authorization": f"Bearer {token}"}
    try:
        yield tokens
    finally:
        with session_scope(tenant_id=shop) as session:
            session.execute(text("DELETE FROM users WHERE id = ANY(:ids)"), {"ids": ids})


def test_provider_status_is_passive_and_shop_scoped(carrier, cdek, checkout_sellers, monkeypatch):
    client, shop, _, host, foreign, integration, _, _ = carrier
    calls, _ = cdek
    configure_payment(monkeypatch, {shop: payment_profile("123", {**FISCAL, "delivery_vat_code": 2})})
    seller_path = f"/api/v1/seller/shops/{shop}/checkout-providers"
    ready = {"providers": [{"id": "yookassa", "status": "test"}, {"id": "cdek", "status": "test"}]}
    response = client.get(PROVIDERS, headers={**host, "X-Tenant-Id": "foreign"})
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"payment": "yookassa-test", "shipping": [{"id": "cdek", "cities": [CITY]}]}
    assert client.get(PROVIDERS, headers={**foreign, **integration, "X-Tenant-Id": shop}).json() == {
        "payment": None, "shipping": [],
    }
    assert client.get(PROVIDERS, headers={"Host": "unknown.example.test"}).status_code == 404
    assert client.get(seller_path).status_code == 401
    assert client.get(seller_path, headers=checkout_sellers["staff"]).status_code == 403
    assert client.get(seller_path.replace(shop, f"other-{shop}"), headers=checkout_sellers["owner"]).status_code == 403
    result = client.get(seller_path, headers=checkout_sellers["owner"])
    assert result.json() == ready and result.headers["Cache-Control"] == "no-store"
    monkeypatch.setenv(SIGN_KEY, " " * 40)
    monkeypatch.delenv("RECEIPT_TEST_SECRET")
    assert client.get(PROVIDERS, headers=host).json() == {"payment": None, "shipping": []}
    assert client.get(seller_path, headers=checkout_sellers["owner"]).json() == {
        "providers": [{"id": "yookassa", "status": "misconfigured"}, {"id": "cdek", "status": "misconfigured"}],
    }
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
    assert client.get(PROVIDERS, headers={**host, "X-Tenant-Id": shop}).json() == {"payment": None, "shipping": []}
    assert not calls


def test_strict_checkout_discovery_requires_current_policy_and_valid_sale_settings(carrier, cdek, checkout_sellers, monkeypatch):
    client, shop, offer, host, foreign, _, _, version = carrier
    calls, _ = cdek
    configure_payment(monkeypatch, {shop: payment_profile("123", FISCAL)})
    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    monkeypatch.setenv("SAAS_LEGAL_STORES", "{}")
    seller = f"/api/v1/seller/shops/{shop}"
    owner = checkout_sellers["owner"]
    admission = "/internal/v1/storefront/checkout-admission"
    empty = {"payment": None, "shipping": []}
    ready = {"payment": "yookassa-test", "shipping": [{"id": "cdek", "cities": [CITY]}]}

    def assert_closed():
        response = client.get(PROVIDERS, headers=host)
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        assert response.json() == empty
        assert client.get(admission, headers=host).json() == {"allowed": False}

    assert_closed()
    assert client.get(seller + "/checkout-providers", headers=owner).json() == {
        "providers": [{"id": "yookassa", "status": "test"}, {"id": "cdek", "status": "test"}],
    }
    policy = {"approved": True, "version": "TEST-APPROVED", "reference": "TEST-POLICY",
              "document": {"url": "https://example.test/privacy", "sha256": "a" * 64}}
    monkeypatch.setenv("SAAS_LEGAL_STORES", json.dumps({shop: {"policy": policy, "restriction": None}}))
    assert client.get(PROVIDERS, headers=host).json() == ready
    assert client.get(admission, headers=host).json() == {"allowed": True}
    assert client.get(PROVIDERS, headers={**foreign, "X-Tenant-Id": shop}).json() == empty

    for settings in (None, json.dumps({"shipping": {"pickup": "Synthetic"}})):
        with session_scope(tenant_id=shop) as session:
            session.execute(text("UPDATE store_sale_terms SET settings=CAST(:settings AS jsonb) WHERE tenant_id=:shop"),
                            {"settings": settings, "shop": shop})
        assert_closed()
        metadata = client.get("/api/v1/meta/sale-terms", headers=host)
        assert metadata.status_code == 200 and metadata.json()["version"] == version
        assert "sale_settings" not in metadata.json()
        assert client.get(seller + "/sale-terms", headers=owner).json()["settings"] is None
        order = client.post(ORDERS, headers=host, json={
            "items": [{"offer_id": offer, "qty": 1}], "fulfillment_method": "pickup",
            "sale_terms_acceptance": {"version": version},
        })
        assert order.status_code == 403 and order.json()["error"]["code"] == "store_legal_unavailable"
        quote = request_quote(client, host, offer)
        assert quote.status_code == 422 and quote.json()["error"]["code"] == "shipping_sale_terms_unavailable"

    repaired = client.put(seller + "/sale-terms", headers=owner,
                          json={"expected_version": version, "settings": configured_sale()})
    assert repaired.status_code == 200 and repaired.json()["version"] != version
    assert client.get(PROVIDERS, headers=host).json() == ready
    assert client.get(admission, headers=host).json() == {"allowed": True}
    assert not calls


def test_cdek_quote_validation_provider_errors_and_full_pickup_list(carrier, cdek, monkeypatch):
    client, shop, offer, host, foreign, *_ = carrier
    calls, controls = cdek
    attempts = [
        request_quote(client, host, offer, 1.5), request_quote(client, host, offer, "1"),
        request_quote(client, host, offer, 101), request_quote(client, host, offer, 5),
        request_quote(client, host, "unpacked"), request_quote(client, host, offer, city_code=45),
        request_quote(client, foreign, offer),
    ]
    assert all(r.status_code == 422 and r.headers["Cache-Control"] == "no-store" for r in attempts)
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE prices SET currency = 'EUR' WHERE offer_id = :offer"), {"offer": offer})
    assert request_quote(client, host, offer).status_code == 422 and not calls
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE prices SET currency = 'RUB' WHERE offer_id = :offer"), {"offer": offer})
    for state, expected in (("no_points", 422), ("no_tariff", 422), ("unavailable", 503)):
        controls["state"] = state
        response = request_quote(client, host, offer)
        assert response.status_code == expected and response.headers["Cache-Control"] == "no-store"
        assert "synthetic" not in response.text
    controls.update(state="ok", many=1500)
    response = request_quote(client, host, offer, 1.0)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    data = response.json()
    assert len(data["points"]) == 1500 and len(data["quote_id"]) == 97
    assert data["points"][-1]["code"] == "MSK-1499"
    assert data["fee"] == "345.50" and data["currency"] == "RUB"
    assert datetime.now(timezone.utc) < datetime.fromisoformat(data["expires_at"]) <= (
        datetime.now(timezone.utc) + checkout_shipping.QUOTE_TTL
    )
    assert "test-cdek-client-secret" not in response.text
    monkeypatch.setenv("CDEK_TEST_ENABLED", "0")
    assert request_quote(client, host, offer).status_code == 422


def test_carrier_quote_binds_cart_terms_profile_and_tenant_and_survives_cleanup(
    carrier, cdek, checkout_sellers, monkeypatch,
):
    client, shop, offer, host, foreign, integration, _, version = carrier
    calls, _ = cdek
    quote_response = request_quote(client, host, offer)
    assert quote_response.status_code == 200, quote_response.text
    quote = quote_response.json()["quote_id"]
    body = carrier_order(offer, quote, version)
    cdek_requests = len(calls)
    for different in (
        {"shipping_quote_id": quote[:-1] + ("1" if quote[-1] != "1" else "0")},
        {"pickup_point_code": "MSK-OTHER"}, {"shipping_quote_id": None},
        {"items": [{"offer_id": offer, "qty": 2}]},
    ):
        assert client.post(ORDERS, headers=host, json={**body, **different}).status_code == 409
    for different in ({"shipping": {"address": {"display": "forged"}}}, {"shipping_address_id": 1}):
        assert client.post(ORDERS, headers=host, json={**body, **different}).status_code == 422
    assert client.post(ORDERS, headers=integration, json=body).status_code == 422
    with monkeypatch.context() as override:
        override.setenv(CONFIG_KEY, json.dumps({shop: {**profile(offer), "origin_city_code": 999}}))
        assert client.post(ORDERS, headers=host, json=body).status_code == 409
    foreign_shop = f"other-{shop}"
    foreign_version = publish(foreign_shop, configured_sale())
    with monkeypatch.context() as override:
        override.setenv(CONFIG_KEY, json.dumps({shop: profile(offer), foreign_shop: profile(offer)}))
        assert client.post(ORDERS, headers={**foreign, "X-Tenant-Id": shop}, json={
            **body, "sale_terms_acceptance": {"version": foreign_version},
        }).status_code == 409
        assert request_quote(client, foreign, offer).status_code == 422
    updated_version = publish(shop, {**configured_sale(), "shipping": {"pickup": "Тестовый самовывоз"}}, version)
    assert client.post(ORDERS, headers=host, json={**body, "sale_terms_acceptance": {"version": updated_version}}).status_code == 409
    assert len(calls) == cdek_requests

    quote = request_quote(client, host, offer).json()["quote_id"]
    headers = {**host, "Idempotency-Key": "carrier-order"}
    body = carrier_order(offer, quote, updated_version)
    created = client.post(ORDERS, headers=headers, json=body)
    assert created.status_code == 201, created.text
    assert Decimal(str(created.json()["total"])) == Decimal("1596.00")
    order_id = created.json()["id"]
    headers[GUEST_SESSION] = created.headers[GUEST_SESSION]
    with session_scope(tenant_id=shop) as session:
        fields = {"quote": quote.split(".")[0], "order": order_id}
        session.execute(text("UPDATE checkout_shipping_quotes SET expires_at = now() WHERE id = :quote"), fields)
        expected = {"method": "carrier", "provider": "cdek", "pickup_point_code": "MSK1",
                    "address": {"display": PICKUP["address"]}, "fee": "345.50"}
        assert session.scalar(text("SELECT count(*) FROM checkout_shipping_quotes WHERE id = :quote"), fields) == 1
    assert client.post(ORDERS, headers=host, json=body).status_code == 409
    with session_scope(tenant_id=shop) as session:
        checkout_shipping.cleanup_shipping_quotes(session, shop)
        assert session.scalar(text("SELECT count(*) FROM checkout_shipping_quotes WHERE id = :quote"), fields) == 0
        assert session.scalar(text("SELECT shipping FROM order_deliveries WHERE order_id = :order"), fields) == {
            **expected, "city_code": 44, "tariff_code": 136, "min_days": 1, "max_days": 2, "currency": "RUB",
        }
        assert session.scalar(text("SELECT total FROM orders WHERE id = :order"), fields) == Decimal("1596.00")
    assert client.post(ORDERS, headers=headers, json=body).json() == {**created.json(), "guest_email": None}
    assert client.post(ORDERS, headers=host, json=body).status_code == 409
    seller = f"/api/v1/seller/shops/{shop}/orders"
    details = client.get(f"{seller}/detail", params={"order_id": order_id}, headers=checkout_sellers["staff"])
    assert details.status_code == 200 and details.json()["shipping"] == expected
    assert client.get(seller, headers=checkout_sellers["owner"]).json()[0]["shipping"] == expected


def test_failed_quotes_consume_shared_shop_budget_without_storing_snapshots(carrier, cdek, monkeypatch):
    client, shop, offer, host, *_ = carrier
    calls, controls = cdek
    controls["state"] = "no_points"
    monkeypatch.setattr(checkout_shipping, "QUOTES_PER_MINUTE", 2)
    with ThreadPoolExecutor(max_workers=4) as threads:
        responses = list(threads.map(lambda _: request_quote(client, host, offer), range(4)))
    assert sorted(response.status_code for response in responses) == [422, 422, 429, 429]
    assert all(response.headers["Cache-Control"] == "no-store" for response in responses)
    assert sum(path == "/v2/calculator/tariff" for _, path in calls) == 2
    with session_scope(tenant_id=shop) as session:
        assert session.scalar(text("SELECT count(*) FROM checkout_shipping_quotes WHERE tenant_id=:shop"),
                              {"shop": shop}) == 0
        session.execute(text("UPDATE checkout_shipping_rate SET minute = minute - INTERVAL '1 minute' WHERE tenant_id=:shop"),
                        {"shop": shop})
    controls["state"] = "ok"
    assert request_quote(client, host, offer).status_code == 200


def test_carrier_quote_snapshot_and_budget_use_forced_rls(carrier, cdek):
    client, shop, offer, host, *_ = carrier
    quote_response = request_quote(client, host, offer)
    assert quote_response.status_code == 200, quote_response.text
    role = f"shipping_test_{uuid4().hex}"
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        conn.exec_driver_sql(f"GRANT {role} TO CURRENT_USER")
        conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON checkout_shipping_quotes, checkout_shipping_rate TO {role}")
    try:
        with db._engine.begin() as conn:
            conn.exec_driver_sql(f"SET LOCAL ROLE {role}")
            for table in ("checkout_shipping_quotes", "checkout_shipping_rate"):
                assert conn.scalar(text("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE relname=:table"),
                                   {"table": table}) is True
                for scope, rows in ((shop, 1), (f"other-{shop}", 0), ("", 0)):
                    conn.execute(text("SELECT set_config('app.tenant_id', :shop, true)"), {"shop": scope})
                    assert conn.scalar(text(f"SELECT count(*) FROM {table}")) == rows
                    if not rows:
                        assert conn.execute(text(f"DELETE FROM {table}")).rowcount == 0
            with pytest.raises(DBAPIError), conn.begin_nested():
                conn.execute(text("INSERT INTO checkout_shipping_rate VALUES (:shop, now(), 1)"), {"shop": shop})
    finally:
        with db._engine.begin() as conn:
            conn.exec_driver_sql(f"DROP OWNED BY {role}")
            conn.exec_driver_sql(f"DROP ROLE {role}")


@pytest.fixture
def sandbox_payment(monkeypatch):
    controls = {"payment_read_override": {}, "refund_read_override": {}, "refund_status": "pending"}
    calls, published_receipts, payments, refunds = [], [], {}, {}
    connector = YooKassaTestConnector
    if os.getenv("CHECKOUT_TEST_INSTALLED_CONNECTORS") == "1":
        from onesell_connector_yookassa.yookassa import YooKassaTestConnector as PackagedYooKassa

        monkeypatch.setenv("YOOKASSA_TEST_CONNECTOR", "external")
        connector = PackagedYooKassa
    else:
        monkeypatch.delenv("YOOKASSA_TEST_CONNECTOR", raising=False)
    original_client = connector._client

    def handle(request):
        assert request.url.host == "api.yookassa.ru"
        method, path = request.method, request.url.path
        calls.append((method, path))
        if (method, path) == ("GET", "/v3/me"):
            return httpx.Response(200, json={"account_id": "123", "test": True})
        if (method, path) == ("POST", "/v3/payments"):
            body = json.loads(request.content, parse_float=Decimal)
            payment_id = body["metadata"]["payment_id"]
            assert request.headers["Idempotence-Key"] == payment_id
            published_receipts.append((payment_id, body))
            remote_id = f"sandbox-{len(payments) + 1}"
            payments[remote_id] = {
                "id": remote_id, "test": True, "status": "pending", "amount": body["amount"],
                "metadata": body["metadata"], "receipt_registration": "pending" if body.get("receipt") else None,
                "confirmation": {"type": "redirect", "confirmation_url": "https://example.test/checkout"},
            }
            return httpx.Response(200, json=payments[remote_id])
        if path.startswith("/v3/payments/"):
            remote_id = path.split("/")[3]
            if path.endswith("/cancel"):
                assert method == "POST" and payments[remote_id]["status"] == "waiting_for_capture"
                assert request.headers["Idempotence-Key"].startswith("cancel-")
                payments[remote_id]["status"] = "canceled"
                return httpx.Response(200, json=payments[remote_id])
            assert method == "GET"
            return httpx.Response(200, json={**payments[remote_id], **controls["payment_read_override"]})
        if (method, path) == ("POST", "/v3/refunds"):
            body = json.loads(request.content)
            receipt = body.pop("receipt", None)
            assert receipt is None or controls.get("itemized")
            assert set(body) == {"payment_id", "amount"}
            assert payments[body["payment_id"]]["status"] == "succeeded"
            if controls.get("itemized"):
                transfers = controls.setdefault("refund_transfers", {})
                key = request.headers["Idempotence-Key"]
                submitted = {**body, "receipt": receipt}
                if key in transfers:
                    prior, refund_id = transfers[key]
                    assert prior == submitted
                    return httpx.Response(200, json=refunds[refund_id])
            refund_id = f"sandbox-refund-{len(refunds) + 1}"
            refunds[refund_id] = {"id": refund_id, **body, "status": "pending",
                                  **controls.get("refund_create_override", {})}
            if controls.get("itemized"):
                transfers[key] = (submitted, refund_id)
                if controls.pop("lose_refund_response", False):
                    raise httpx.ReadTimeout("test", request=request)
            return httpx.Response(200, json=refunds[refund_id])
        assert path.startswith("/v3/refunds/") and method == "GET"
        refund_id = path.split("/")[-1]
        if controls.get("refund_timeout"):
            raise httpx.ReadTimeout("test", request=request)
        return httpx.Response(200, json={**refunds[refund_id], "status": controls["refund_status"],
                                         **controls["refund_read_override"],
                                         **controls.get("per_refund_read", {}).get(refund_id, {})})

    def local_client(self):
        self._transport = httpx.MockTransport(handle)
        return original_client(self)

    monkeypatch.setattr(connector, "_client", local_client)
    monkeypatch.setenv("YOOKASSA_TEST_ENABLED", "1")
    monkeypatch.setenv("YOOKASSA_TEST_RECONCILIATION_ENABLED", "1")
    return calls, published_receipts, payments, controls


def test_carrier_total_receipt_cancellation_refund_and_discrepancies(
    carrier, cdek, checkout_sellers, sandbox_payment, monkeypatch,
):
    client, shop, offer, host, foreign, integration, buyer_token, version = carrier
    calls, receipts, payments, controls = sandbox_payment
    configure_payment(monkeypatch, {shop: payment_profile("123", {**FISCAL, "delivery_vat_code": 2})})
    quote = request_quote(client, host, offer).json()["quote_id"]
    paid = client.post(ORDERS, headers=host, json=carrier_order(offer, quote, version))
    assert paid.status_code == 201, paid.text
    guest = {**host, GUEST_SESSION: paid.headers[GUEST_SESSION]}
    order_id = paid.json()["id"]
    checkout_paid = f"{ORDERS}/{order_id}/checkout/payment"
    started = client.post(checkout_paid, headers=guest)
    assert started.status_code == 200 and started.json()["payment_status"] == "requires_action", started.text
    payment_id = started.json()["payment_id"]
    assert started.json()["amount"] == "1596.00"
    assert client.post(checkout_paid, headers=guest).json() == started.json()
    assert len(receipts) == 1 and receipts[0][0] == payment_id
    receipt_payload = receipts[0][1]
    assert receipt_payload["amount"] == {"value": "1596.00", "currency": "RUB"}
    assert [(item["amount"]["value"], item["payment_subject"], item["vat_code"])
            for item in receipt_payload["receipt"]["items"]] == [("1250.50", "commodity", 1), ("345.50", "service", 2)]
    assert receipt_payload["receipt"]["customer"]["email"] == CONTACT
    assert CONTACT not in started.text

    discrepancies = f"/api/v1/seller/shops/{shop}/payment-discrepancies"

    def journal(state):
        response = client.get(discrepancies, headers=checkout_sellers["owner"], params={"order_id": order_id, "state": state})
        assert response.status_code == 200, response.text
        return [row["operation"] for row in response.json()["records"]]

    payments["sandbox-1"].update(status="succeeded", receipt_registration="succeeded")
    controls["payment_read_override"] = {"amount": {"value": "1250.50", "currency": "RUB"}}
    assert client.get(checkout_paid, headers=guest).json()["payment_status"] == "requires_action"
    assert journal("open") == ["payment"]
    controls["payment_read_override"] = {}
    calls_before = len(calls)
    assert reconcile_once() >= 1
    assert calls[calls_before:] and all(method == "GET" for method, _ in calls[calls_before:])
    current = client.get(checkout_paid, headers=guest).json()
    assert (current["payment_status"], current["reservation_state"]) == ("succeeded", "consumed")
    assert journal("open") == [] and journal("resolved") == ["payment"]

    refund_headers = {**integration, "Idempotency-Key": "carrier-full-refund"}
    refund_payload = {"payment_id": payment_id, "amount": "1596.00"}
    created = client.post(REFUNDS, headers=refund_headers, json=refund_payload)
    assert created.status_code == 201 and created.json()["status"] == "pending", created.text
    refund_id = created.json()["id"]
    repeated = client.post(REFUNDS, headers=refund_headers, json=refund_payload)
    assert repeated.status_code == 201 and repeated.json()["id"] == refund_id
    assert repeated.json()["status"] == "pending"
    controls["refund_read_override"] = {"id": "different-refund"}
    assert client.get(f"{REFUNDS}/{refund_id}", headers=integration).status_code == 400
    assert journal("open") == ["refund"]
    controls.update(refund_read_override={}, refund_status="succeeded")
    calls_before = len(calls)
    assert reconcile_once() >= 1
    assert calls[calls_before:] and all(method == "GET" for method, _ in calls[calls_before:])
    finished = client.get(checkout_paid, headers=guest).json()
    assert finished["payment_status"] == "refunded"
    assert finished["refund_summary"] == {"currency": "RUB", "pending_amount": "0.00", "refunded_amount": "1596.00"}
    assert journal("open") == [] and set(journal("resolved")) == {"payment", "refund"}

    buyer = {**host, "Authorization": f"Bearer {buyer_token}"}
    unpaid = client.post(ORDERS, headers=buyer, json=carrier_order(offer, quote, version))
    assert unpaid.status_code == 201, unpaid.text
    # A confirmed buyer email is needed for receipts. Use a second guest to exercise the provider cancellation.
    cancel_order = client.post(ORDERS, headers=host, json=carrier_order(offer, quote, version))
    assert cancel_order.status_code == 201, cancel_order.text
    cancel_guest = {**host, GUEST_SESSION: cancel_order.headers[GUEST_SESSION]}
    cancel_checkout = f"{ORDERS}/{cancel_order.json()['id']}/checkout/payment"
    second = client.post(cancel_checkout, headers=cancel_guest)
    assert second.json()["payment_status"] == "requires_action", second.text
    payments["sandbox-2"]["status"] = "waiting_for_capture"
    cancel_url = f"/api/v1/payments/intents/{second.json()['payment_id']}"
    assert client.post(cancel_url, headers=buyer).status_code in (401, 403)
    assert client.post(cancel_url, headers={**foreign, GUEST_SESSION: cancel_guest[GUEST_SESSION]}).status_code == 401
    for _ in range(2):
        cancelled = client.post(cancel_url, headers=integration)
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled", cancelled.text
    assert client.get(cancel_checkout, headers=cancel_guest).json()["reservation_state"] == "released"
    assert calls.count(("POST", "/v3/payments/sandbox-2/cancel")) == 1
    assert calls.count(("POST", "/v3/refunds")) == 1


def test_optional_yookassa_backend_requires_explicit_selection_and_import(monkeypatch):
    from src.core.payments.connectors import yookassa_backend

    def no_package():
        raise ImportError("optional package absent")

    monkeypatch.setattr(yookassa_backend, "_external_connector", no_package)
    monkeypatch.delenv("YOOKASSA_TEST_CONNECTOR", raising=False)
    assert yookassa_backend.yookassa_connector_type() is YooKassaTestConnector
    for unsupported in ("external", "typo"):
        monkeypatch.setenv("YOOKASSA_TEST_CONNECTOR", unsupported)
        with pytest.raises(ValueError, match="^payment_provider_unavailable$"):
            yookassa_backend.yookassa_connector_type()
