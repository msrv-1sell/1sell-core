import base64
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.core import db
from src.core.db import session_scope
from src.core.payments.checkout_config import resolve_checkout_payment
from checkout_legacy_test_support import YooKassaTestConnector, rotate_defaults
from src.core.repositories.tenants import maintenance_tenants
from src.core.services import payment_reconciliation

from test_agent_checkout import checkout
from test_checkout_providers import (
    BOX, CITY, CONFIG_KEY, PICKUP, PROVIDERS, QUOTE, REFUNDS, carrier, carrier_order, cdek, checkout_sellers, profile,
    request_quote,
)
from test_saas_order_checkout import ORDERS, storefront
from test_storefront_order_payment import GUEST_SESSION
from test_yookassa_receipts import CONTACT, FISCAL, configure as configure_payment, profile as payment_profile


PROFILE_KEY = "CHECKOUT_PROVIDER_ENCRYPTION_KEY"
PROFILE_ALLOW = "CHECKOUT_SELLER_PROVIDERS"
POSITIVE_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode()
WRONG_KEY = base64.urlsafe_b64encode(bytes(reversed(range(32)))).decode()
CDEK_CREDS = {"client_id": "test-cdek-client-id", "client_secret": "test-cdek-client-secret"}
ERP_PATH = "/api/v1/integrations/orders"


def endpoint(shop, provider):
    return f"/api/v1/seller/shops/{shop}/checkout-providers/{provider}"


def draft_cdek(offer, version=None, **settings):
    config = profile(offer)
    config.pop("client_id_ref")
    config.pop("client_secret_ref")
    return {"expected_version": version, "settings": {**config, **settings}, "credentials": CDEK_CREDS}


def draft_yk(version=None, *, shop_id="123", key="synthetic-payment-key-a"):
    return {"expected_version": version, "settings": {"shop_id": shop_id, "receipt": {**FISCAL, "delivery_vat_code": 2}},
            "credentials": {"secret_key": key}}


@pytest.fixture
def management(carrier, checkout_sellers, monkeypatch):
    _, shop, *_ = carrier
    monkeypatch.setenv(PROFILE_KEY, POSITIVE_KEY)
    monkeypatch.setenv(PROFILE_ALLOW, json.dumps({shop: ["yookassa", "cdek"]}))
    monkeypatch.setenv("YOOKASSA_TEST_ENABLED", "1")
    return carrier, checkout_sellers


def test_management_permissions_no_store_and_sanitized_validation(management, cdek, monkeypatch, caplog):
    (client, shop, offer, host, foreign, _, _, _), sellers = management
    cdek_calls, _ = cdek
    configure_payment(monkeypatch, {shop: payment_profile("123", FISCAL)})
    url = endpoint(shop, "cdek")
    get = client.get(url, headers=sellers["owner"])
    assert get.status_code == 200 and get.headers["Cache-Control"] == "no-store"
    assert get.json() == {"provider": "cdek", "status": "test", "source": "operator", "version": None,
                          "can_manage": True, "settings": draft_cdek(offer)["settings"]}
    yk = client.get(endpoint(shop, "yookassa"), headers=sellers["owner"]).json()
    assert yk == {"provider": "yookassa", "status": "test", "source": "operator", "version": None,
                  "can_manage": True, "settings": {"shop_id": "123", "receipt": FISCAL}}
    assert client.get(PROVIDERS, headers=host).json()["payment"] == "yookassa-test"
    assert client.get(PROVIDERS, headers={**foreign, "X-Tenant-Id": shop}).json() == {"payment": None, "shipping": []}
    for suffix in ("", "/check", "/disable"):
        method = client.put if not suffix else client.post
        assert method(url + suffix, json=draft_cdek(offer)).status_code == 401
        assert method(url + suffix, headers=sellers["staff"], json=draft_cdek(offer)).status_code == 403
        assert method(url.replace(shop, f"other-{shop}") + suffix, headers=sellers["owner"],
                      json=draft_cdek(offer)).status_code == 403
    secret = "neither-echo-nor-log-this-credential"
    marker = {"client_id": secret, "client_secret": [secret]}
    invalid = [
        client.put(url, headers=sellers["owner"], json={**draft_cdek(offer), "credentials": marker}),
        client.post(url + "/check", headers=sellers["owner"], json={**draft_cdek(offer), "credentials": marker}),
        client.post(url + "/disable", headers=sellers["owner"], json={"expected_version": secret}),
        client.put(url, headers={**sellers["owner"], "Content-Type": "application/json"}, content=f'{{"{secret}":'),
        client.put(url.replace("/cdek", "/unknown"), headers=sellers["owner"], json=draft_cdek(offer)),
        client.put(endpoint(shop, "yookassa"), headers=sellers["owner"], json={**draft_yk(), "settings": {
            "shop_id": "123", "return_url": f"https://{secret}.invalid/", "secret_ref": secret,
        }}),
    ]
    assert all(r.status_code == 422 and r.headers["Cache-Control"] == "no-store" and secret not in r.text for r in invalid)
    assert secret not in caplog.text and not cdek_calls
    monkeypatch.delenv(PROFILE_ALLOW)
    assert client.get(url, headers=sellers["owner"]).json()["can_manage"] is False
    assert client.put(url, headers=sellers["owner"], json=draft_cdek(offer)).status_code == 403


def test_cdek_rotation_disabling_fallback_quote_and_erp_snapshot(management, cdek, monkeypatch):
    (client, shop, offer, host, _, integration, _, terms), sellers = management
    calls, controls = cdek
    headers = sellers["owner"]
    url = endpoint(shop, "cdek")
    monkeypatch.setenv("INTEGRATION_ORDERS_CURSOR_SECRET", "stable-synthetic-erp-key-long-enough")
    old_purchase = client.post(ORDERS, headers=host, json={
        "id": "pickup-before-cdek", "items": [{"offer_id": offer, "qty": 1}], "fulfillment_method": "pickup",
        "sale_terms_acceptance": {"version": terms},
    })
    assert old_purchase.status_code == 201
    quote = request_quote(client, host, offer).json()["quote_id"]
    # The read-only check has no settings side effect.
    checked = client.post(url + "/check", headers=headers, json=draft_cdek(offer))
    assert checked.status_code == 200 and checked.json()["check"] == {"status": "verified"}
    assert checked.json()["version"] is None and checked.json()["source"] == "operator"
    on = client.put(url, headers=headers, json=draft_cdek(offer))
    assert on.status_code == 200, on.text
    first_version = on.json()["version"]
    assert first_version and on.json()["source"] == "seller" and "client_secret" not in on.text
    assert client.post(url + "/check", headers=headers).json()["check"]["status"] == "verified"
    assert client.post(ORDERS, headers=host, json=carrier_order(offer, quote, terms)).status_code == 409
    assert client.put(url, headers=headers, json=draft_cdek(offer)).status_code == 409
    assert client.put(url, headers=headers, json=draft_cdek(offer, first_version, packages={"foreign-offer": BOX})).status_code == 422
    countdown = len(calls)
    monkeypatch.setenv(PROFILE_KEY, WRONG_KEY)
    bad_state = client.get(url, headers=headers).json()
    assert bad_state["status"] == "misconfigured" and bad_state["can_manage"] is False
    assert client.put(url, headers=headers, json=draft_cdek(offer, first_version)).status_code == 503
    assert client.post(url + "/disable", headers=headers, json={"expected_version": first_version}).status_code == 503
    assert len(calls) == countdown
    monkeypatch.setenv(PROFILE_KEY, POSITIVE_KEY)
    controls["state"] = "no_points"
    refused = client.put(url, headers=headers, json=draft_cdek(offer, first_version))
    assert refused.status_code == 422
    assert client.get(url, headers=headers).json()["version"] == first_version
    controls["state"] = "ok"
    stale = request_quote(client, host, offer).json()["quote_id"]
    rotated = client.put(url, headers=headers, json=draft_cdek(offer, first_version))
    assert rotated.status_code == 200 and rotated.json()["version"] != first_version
    assert client.post(ORDERS, headers=host, json=carrier_order(offer, stale, terms)).status_code == 409

    quote = request_quote(client, host, offer).json()["quote_id"]
    body = carrier_order(offer, quote, terms)
    order_headers = {**host, "Idempotency-Key": "profile-carrier-order"}
    created = client.post(ORDERS, headers=order_headers, json=body)
    assert created.status_code == 201, created.text
    with session_scope(tenant_id=shop) as session:
        # Shipping fee comes from the immutable snapshot even if a catalog price changes afterwards.
        session.execute(text("UPDATE prices SET amount = 9999 WHERE offer_id = :offer"), {"offer": offer})
    orders = {row["id"]: row for row in client.get(ERP_PATH, headers=integration).json()["orders"]}
    delivery = orders[created.json()["id"]]
    assert (delivery["total"], delivery["shipping_fee"], delivery["currency"]) == ("1596.00", "345.50", "RUB")
    assert delivery["items"] == [{"offer_id": offer, "qty": "1.000", "price": "1250.50"}]
    assert "shipping_fee" not in orders["pickup-before-cdek"]
    assert not {"guest_email", "shipping", "address", "pickup_point_code"} & delivery.keys()
    off = client.post(url + "/disable", headers=headers, json={"expected_version": rotated.json()["version"]})
    assert off.status_code == 200 and off.json()["source"] == "seller" and off.json()["status"] == "disabled"
    assert off.json()["settings"] is None
    with monkeypatch.context() as wrong:
        wrong.setenv(PROFILE_KEY, WRONG_KEY)
        bad_state = client.get(url, headers=headers).json()
        assert bad_state["status"] == "disabled" and bad_state["can_manage"] is False
        assert client.put(url, headers=headers, json=draft_cdek(offer, off.json()["version"])).status_code == 503
    assert client.post(url + "/disable", headers=headers, json={"expected_version": off.json()["version"]}).json() == off.json()
    assert client.get(PROVIDERS, headers=host).json()["shipping"] == []
    assert client.post(QUOTE, headers=host, json={"provider": "cdek", "city_code": CITY["code"], "items": [{
        "offer_id": offer, "qty": 1,
    }]}).status_code == 422
    assert client.post(ORDERS, headers=host, json=body).status_code == 409
    order_headers[GUEST_SESSION] = created.headers[GUEST_SESSION]
    assert client.post(ORDERS, headers=order_headers, json=body).json() == {**created.json(), "guest_email": None}
    detail = client.get(f"/api/v1/seller/shops/{shop}/orders/detail", headers=headers, params={"order_id": delivery["id"]}).json()
    assert (detail["shipping"]["pickup_point_code"], detail["shipping"]["fee"]) == (PICKUP["code"], "345.50")
    assert CONFIG_KEY in os.environ
    with session_scope(tenant_id=shop) as session:
        rows = session.execute(text("SELECT settings, credentials FROM checkout_provider_profiles WHERE tenant_id=:shop ORDER BY id"),
                               {"shop": shop}).all()
        assert len(rows) == 3 and rows[-1] == (None, None)
        assert all(b"test-cdek-client-secret" not in bytes(row.credentials) and "secret" not in str(row.settings)
                   for row in rows[:2])
        actions = set(session.execute(text("SELECT action, result FROM checkout_provider_audit WHERE tenant_id=:shop"),
                                      {"shop": shop}))
        assert {("put", "saved"), ("put", "conflict"), ("put", "rejected"), ("check", "verified"),
                ("disable", "disabled")} <= actions


def test_competing_updates_and_forced_rls(management, cdek, monkeypatch):
    (client, shop, offer, *_), sellers = management
    gate = Barrier(2, timeout=6)
    from src.core.api import seller_checkout_providers as api

    actual_check = api._run_network_check

    def synchronized(checker):
        gate.wait()
        return actual_check(checker)

    monkeypatch.setattr(api, "_run_network_check", synchronized)
    url = endpoint(shop, "cdek")
    with ThreadPoolExecutor(max_workers=2) as threads:
        results = list(threads.map(lambda _: client.put(url, headers=sellers["owner"], json=draft_cdek(offer)), range(2)))
    assert sorted(result.status_code for result in results) == [200, 409]
    recreated = client.get(url, headers=sellers["owner"]).json()
    assert recreated["version"] == next(r.json()["version"] for r in results if r.status_code == 200)
    role = f"checkout_profile_{uuid4().hex}"
    tables = ("checkout_provider_profiles", "checkout_provider_audit")
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        conn.exec_driver_sql(f"GRANT {role} TO CURRENT_USER")
        conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {', '.join(tables)} TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT, USAGE ON ALL SEQUENCES IN SCHEMA public TO {role}")
    try:
        with db._engine.begin() as conn:
            conn.exec_driver_sql(f"SET LOCAL ROLE {role}")
            for table, count in zip(tables, (1, 2)):
                assert conn.scalar(text("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE relname=:table"),
                                   {"table": table}) is True
                for scope, rows in ((shop, count), (f"other-{shop}", 0), ("", 0)):
                    conn.execute(text("SELECT set_config('app.tenant_id', :shop, true)"), {"shop": scope})
                    assert conn.scalar(text(f"SELECT count(*) FROM {table}")) == rows
                    if not rows:
                        assert conn.execute(text(f"DELETE FROM {table}")).rowcount == 0
            with pytest.raises(DBAPIError), conn.begin_nested():
                conn.execute(text("INSERT INTO checkout_provider_profiles (tenant_id, provider, version) "
                                  "VALUES (:tenant, 'cdek', :version)"), {"tenant": shop, "version": uuid4()})
    finally:
        with db._engine.begin() as conn:
            conn.exec_driver_sql(f"DROP OWNED BY {role}")
            conn.exec_driver_sql(f"DROP ROLE {role}")


@pytest.fixture
def versioned_yookassa(monkeypatch):
    monkeypatch.setenv("YOOKASSA_TEST_RECONCILIATION_ENABLED", "1")
    connector = YooKassaTestConnector
    original_client = connector._client
    calls, payments, refunds = [], {}, {}
    controls = {"test": True, "payment_network_error": False, "refund_network_error": False}

    def handler(request):
        assert request.url.host == "api.yookassa.ru"
        account = base64.b64decode(request.headers["authorization"].removeprefix("Basic ")).decode()
        calls.append((request.method, request.url.path, account))
        method, path = request.method, request.url.path
        if path == "/v3/me":
            assert method == "GET"
            return httpx.Response(200, json={"account_id": account.split(":")[0], "test": controls["test"]})
        if path == "/v3/payments":
            assert method == "POST"
            body = json.loads(request.content)
            payment_id = body["metadata"]["payment_id"]
            assert request.headers["Idempotence-Key"] == payment_id
            rid = f"verified-payment-{len(payments) + 1}"
            payments[rid] = {"account": account, "body": body, "response": {
                "id": rid, "status": "pending", "test": True, "receipt_registration": "pending", "amount": body["amount"],
                "metadata": body["metadata"], "confirmation": {"type": "redirect", "confirmation_url": "https://pay.example.test/"},
            }}
            return httpx.Response(200, json=payments[rid]["response"])
        if path.startswith("/v3/payments/"):
            assert method == "GET"
            if controls["payment_network_error"]:
                raise httpx.ReadTimeout("synthetic read outage", request=request)
            payment = payments[path.rsplit("/", 1)[1]]
            assert payment["account"] == account
            return httpx.Response(200, json=payment["response"])
        if path == "/v3/refunds":
            assert method == "POST"
            body = json.loads(request.content)
            assert "receipt" not in body and set(body) == {"payment_id", "amount"}
            assert payments[body["payment_id"]]["account"] == account
            key = request.headers["Idempotence-Key"]
            rid = f"refund-result-{len(refunds) + 1}"
            old = next((refund for refund in refunds.values() if refund["key"] == key), None)
            if old:
                return httpx.Response(200, json=old["response"])
            refunds[rid] = {"key": key, "account": account, "response": {
                **body, "id": rid, "status": "pending", "receipt_registration": "pending",
            }}
            return httpx.Response(200, json=refunds[rid]["response"])
        assert path.startswith("/v3/refunds/") and method == "GET"
        if controls["refund_network_error"]:
            raise httpx.ReadTimeout("synthetic refund read outage", request=request)
        refund = refunds[path.rsplit("/", 1)[1]]
        assert refund["account"] == account
        return httpx.Response(200, json=refund["response"])

    def local_client(self):
        self._transport = httpx.MockTransport(handler)
        return original_client(self)

    monkeypatch.setattr(connector, "_client", local_client)
    yield calls, payments, refunds, controls
    payment_reconciliation._sweeps.clear()


def test_previous_payment_reconciles_and_refunds_after_rotation_disable_and_outages(
    management, cdek, versioned_yookassa, monkeypatch,
):
    (client, shop, offer, host, foreign, integration, _, terms), sellers = management
    calls, payments, refunds, controls = versioned_yookassa

    def fixture_tenants():
        # Keep the real database discovery check and reserve this pass for the test's shop.
        assert shop in maintenance_tenants()
        return [shop]

    monkeypatch.setattr(payment_reconciliation, "maintenance_tenants", fixture_tenants)
    monkeypatch.setattr(payment_reconciliation, "_sweeps", {})
    monkeypatch.setattr(payment_reconciliation, "_last_tenant", "")
    configure_payment(monkeypatch, {shop: payment_profile("123", {**FISCAL, "delivery_vat_code": 2})})
    ui = endpoint(shop, "yookassa")
    first = client.put(ui, headers=sellers["owner"], json=draft_yk())
    assert first.status_code == 200 and first.json()["source"] == "seller", first.text
    first_version = first.json()["version"]
    assert first.json()["settings"]["shop_id"] == "123"
    legacy_check = client.post(f"/api/v1/seller/shops/{shop}/payment-profile/check", headers=sellers["owner"])
    assert legacy_check.status_code == 200 and legacy_check.json() == {"provider": "yookassa-test"}
    with monkeypatch.context() as hosts:
        known = {host["Host"]: shop, "1sell-pilot.lan": shop, "pilot-core": shop}
        hosts.setenv("SAAS_VERIFIED_DOMAINS", json.dumps(known))
        with session_scope(tenant_id=shop) as session:
            agent_profile = resolve_checkout_payment(shop, currency="RUB", session=session, quote_id="sample-quote")
            assert agent_profile.return_url == f'https://{host["Host"]}/agent-checkout/quotes/sample-quote'
        hosts.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({**known, "second-shop.example.test": shop}))
        with session_scope(tenant_id=shop) as session, pytest.raises(ValueError, match="payment_provider_unavailable"):
            resolve_checkout_payment(shop, currency="RUB", session=session, quote_id="sample-quote")
    assert all(method == "GET" and path == "/v3/me" for method, path, _ in calls)
    assert client.post(ui + "/check", headers=sellers["owner"]).json()["check"]["status"] == "verified"

    quote = request_quote(client, host, offer).json()["quote_id"]
    created = client.post(ORDERS, headers=host, json=carrier_order(offer, quote, terms))
    assert created.status_code == 201
    order_id = created.json()["id"]
    checkout = f"{ORDERS}/{order_id}/checkout/payment"
    guest = {**host, GUEST_SESSION: created.headers[GUEST_SESSION], "X-Forwarded-Host": "not-trusted.invalid"}
    attempt = client.post(checkout, headers=guest)
    assert attempt.status_code == 200 and attempt.json()["payment_status"] == "requires_action", attempt.text
    payment_id = attempt.json()["payment_id"]
    record = payments["verified-payment-1"]
    body = record["body"]
    assert body["amount"] == {"value": "1596.00", "currency": "RUB"}
    assert [line["amount"]["value"] for line in body["receipt"]["items"]] == ["1250.50", "345.50"]
    assert body["receipt"]["customer"]["email"] == CONTACT
    assert body["confirmation"]["return_url"].startswith(f'https://{host["Host"]}/checkout/return?order_id=')
    with session_scope(tenant_id=shop) as session:
        stored = session.scalar(text("SELECT payment_secret_ref FROM agent_stock_reservations WHERE order_id=:order"),
                                {"order": order_id})
        assert stored == f"seller-checkout:{first_version}"

    controls["test"] = False
    declined = client.put(ui, headers=sellers["owner"], json=draft_yk(first_version, shop_id="321"))
    assert declined.status_code == 422 and client.get(ui, headers=sellers["owner"]).json()["version"] == first_version
    controls["test"] = True
    second = client.put(ui, headers=sellers["owner"], json=draft_yk(first_version, shop_id="321", key="synthetic-payment-key-b"))
    assert second.status_code == 200 and second.json()["settings"]["shop_id"] == "321", second.text
    disabled = client.post(ui + "/disable", headers=sellers["owner"], json={"expected_version": second.json()["version"]})
    assert disabled.status_code == 200 and disabled.json()["status"] == "disabled"
    legacy_check = client.post(f"/api/v1/seller/shops/{shop}/payment-profile/check", headers=sellers["owner"])
    assert legacy_check.status_code == 409 and legacy_check.json()["error"]["code"] == "seller_test_payment_profile_unavailable"
    assert client.get(PROVIDERS, headers=host).json()["payment"] is None
    another = client.post(ORDERS, headers=host, json={"items": [{"offer_id": offer, "qty": 1}], "fulfillment_method": "pickup",
                                                   "sale_terms_acceptance": {"version": terms}})
    assert another.status_code == 201
    blocked = client.post(f"{ORDERS}/{another.json()['id']}/checkout/payment",
                          headers={**host, GUEST_SESSION: another.headers[GUEST_SESSION]})
    assert blocked.status_code == 200 and blocked.json()["payment_status"] == "unavailable"
    assert len(payments) == 1
    assert client.get(checkout, headers={**foreign, GUEST_SESSION: created.headers[GUEST_SESSION]}).status_code == 404

    # Provider notifications never finalize a test payment from their bodies.
    forged = client.post("/api/v1/payments/webhook/yookassa-test", headers=integration,
                         json={"event": "payment.succeeded", "object": {"id": "verified-payment-1", "status": "succeeded"}})
    assert forged.status_code == 400
    assert client.get(checkout, headers=guest).json()["payment_status"] == "requires_action"
    payment_read = ("GET", "/v3/payments/verified-payment-1", record["account"])
    controls["payment_network_error"] = True
    before = len(calls)
    assert payment_reconciliation.reconcile_once() == 1
    assert payment_read in calls[before:]
    assert client.get(checkout, headers=guest).json()["payment_status"] == "requires_action"
    controls["payment_network_error"] = False
    record["response"].update(status="succeeded", receipt_registration="succeeded")
    monkeypatch.delenv(PROFILE_ALLOW)
    # Remove the operator profile entirely to prove the background sweep can find its own persisted history.
    monkeypatch.delenv("AGENT_TENANT_PAYMENT_CONFIG")
    before = len(calls)
    assert payment_reconciliation.reconcile_once() == 1
    assert payment_read in calls[before:]
    assert all(method == "GET" and account == record["account"] for method, _, account in calls[before:])
    assert client.get(checkout, headers=guest).json()["payment_status"] == "succeeded"
    with session_scope(tenant_id=shop) as session:
        registration = session.scalar(text("SELECT registration_status FROM yookassa_payment_receipts WHERE payment_id=:payment"),
                                      {"payment": payment_id})
        assert registration == "succeeded"

    args = {"headers": {**integration, "Idempotency-Key": "profile-full-refund"},
            "json": {"payment_id": payment_id, "amount": "1596.00"}}
    posted = client.post(REFUNDS, **args)
    assert posted.status_code == 201 and posted.json()["status"] == "pending", posted.text
    refund_id = posted.json()["id"]
    controls["refund_network_error"] = True
    assert client.post(REFUNDS, **args).status_code == 400
    controls["refund_network_error"] = False
    refunds["refund-result-1"]["response"].update(status="succeeded", receipt_registration="succeeded")
    before = len(calls)
    assert payment_reconciliation.reconcile_once() == 1
    assert ("GET", "/v3/refunds/refund-result-1", record["account"]) in calls[before:]
    confirmed = client.get(f"{REFUNDS}/{refund_id}", headers=integration)
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "succeeded"
    assert "receipt_registration" not in confirmed.json()
    assert client.get(checkout, headers=guest).json()["refund_summary"]["refunded_amount"] == "1596.00"
    assert sum(method == "POST" and path == "/v3/refunds" for method, path, _ in calls) == 1


def test_refund_result_registration_is_optional_and_independent_of_payment_receipt(versioned_yookassa):
    _, payments, refunds, _ = versioned_yookassa
    payments["known-refund-source"] = {"account": "123:synthetic-payment-key-a", "response": {
        "id": "known-refund-source", "status": "succeeded", "test": True, "receipt_registration": "canceled",
        "amount": {"value": "1596.00", "currency": "RUB"}, "metadata": {"payment_id": "pi-known", "order_id": "ord-known"},
    }}
    connector = YooKassaTestConnector("123", "synthetic-payment-key-a", "https://checkout.example.test/return")
    data = {"provider_intent_id": "known-refund-source", "payment_id": "pi-known", "order_id": "ord-known",
            "payment_amount": 1596, "currency": "RUB", "amount": 1596, "refund_id": "pr-known",
            "retry_deadline": datetime.now(timezone.utc) + timedelta(hours=1)}
    created = connector.dispatch_test_refund(**data, provider_refund_id=None)
    assert created.receipt_registration == "pending"
    refunds[created.provider_refund_id]["response"].update(status="succeeded", receipt_registration="succeeded")
    fetched = connector.dispatch_test_refund(**data, provider_refund_id=created.provider_refund_id)
    assert fetched.status == "succeeded"
    assert fetched.receipt_registration == "succeeded"


def test_legacy_discovery_and_first_payment_keep_the_same_route(
    management, cdek, versioned_yookassa, monkeypatch, tmp_path,
):
    (client, shop, offer, host, _, _, _, terms), sellers = management
    calls, payments, _, _ = versioned_yookassa
    monkeypatch.delenv("AGENT_TENANT_PAYMENT_CONFIG", raising=False)
    assert client.put(endpoint(shop, "yookassa"), headers=sellers["owner"], json=draft_yk()).status_code == 200

    def begin():
        quote = request_quote(client, host, offer)
        assert quote.status_code == 200, quote.text
        created = client.post(ORDERS, headers=host, json=carrier_order(offer, quote.json()["quote_id"], terms))
        assert created.status_code == 201, created.text
        return f"{ORDERS}/{created.json()['id']}/checkout/payment", {**host, GUEST_SESSION: created.headers[GUEST_SESSION]}

    old_url, old_guest = begin()
    assert client.post(old_url, headers=old_guest).json()["payment_status"] == "requires_action"
    rotate_defaults(monkeypatch, tmp_path, "payment")
    discovery = client.get(PROVIDERS, headers=host)
    assert discovery.status_code == 200 and discovery.json()["payment"] == "yookassa-test", discovery.text
    new_url, new_guest = begin()
    started = client.post(new_url, headers=new_guest)
    assert started.status_code == 200 and started.json()["payment_status"] == "requires_action", started.text
    assert client.get(old_url, headers=old_guest).json()["payment_status"] == "requires_action"
    assert len(payments) == 2
    assert len([path for method, path, _ in calls if method == "POST" and path == "/v3/payments"]) == 2
