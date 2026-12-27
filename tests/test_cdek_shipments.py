"""Integration tests with real PostgreSQL and a synthetic CDEK HTTP transport.

Run only on the migrated disposable cluster described in the handoff.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.core import db
from checkout_legacy_test_support import rotate_defaults

from src.core.db import session_scope
from src.core.services.cdek_dispatch import seal
from src.core.services.cdek_shipments import Profile, ShipmentError, ShipmentService

CdekClient = pytest.importorskip("onesell_connector_cdek").CdekClient
pytestmark = pytest.mark.skipif(
    not hasattr(CdekClient, "create_shipment"), reason="CDEK 0.2.0 required"
)
FINGERPRINT = "a" * 64
PRIVATE = "SYNTHETICCONTACT"
PHONE = "+70000000000"
PDF = b"%PDF-1.4\nSYNTHETICCONTACT\n%%EOF"


class Simulator:
    def __init__(self):
        self.lock = Lock()
        self.calls = []
        self.version = uuid4()
        self.remote = uuid4()
        self.label = uuid4()
        self.label_state = "READY"
        self.number = None
        self.status = "CREATED"
        self.lost = False
        self.invisible = False
        self.lost_cancel = False
        self.lost_label = False
        self.last_body = None

    def __call__(self, r):
        with self.lock:
            assert r.url.host == "api.edu.cdek.ru"
            path = r.url.path
            if path == "/v2/oauth/token":
                return httpx.Response(200, json={"access_token": "synthetic"})
            self.calls.append((r.method, path))
            if r.method == "POST" and path == "/v2/orders":
                self.last_body = json.loads(r.content)
                self.number = self.last_body["number"]
                if self.lost:
                    raise httpx.ReadTimeout(PRIVATE)
                return httpx.Response(202, json={"entity": {"uuid": str(self.remote)}})
            if r.method == "GET" and path.startswith("/v2/orders"):
                if self.invisible:
                    return httpx.Response(404)
                if path == "/v2/orders":
                    assert r.url.params["im_number"] == self.number
                else:
                    assert path == "/v2/orders/" + str(self.remote)
                return httpx.Response(
                    200,
                    json={
                        "entity": {
                            "uuid": str(self.remote),
                            "number": self.number,
                            "cdek_number": "123456789",
                            "statuses": [{"code": self.status}],
                            "recipient": {"name": PRIVATE},
                        }
                    },
                )
            if r.method == "DELETE":
                assert path == "/v2/orders/" + str(self.remote)
                if self.lost_cancel:
                    self.status = "REMOVED"
                    raise httpx.ReadTimeout(PRIVATE)
                return httpx.Response(202, json={"entity": {"uuid": str(self.remote)}})
            if path == "/v2/print/barcodes":
                assert r.method == "POST"
                if self.lost_label:
                    raise httpx.ReadTimeout(PRIVATE)
                return httpx.Response(202, json={"entity": {"uuid": str(self.label)}})
            if path == "/v2/print/barcodes/" + str(self.label):
                return httpx.Response(
                    200,
                    json={
                        "entity": {
                            "uuid": str(self.label),
                            "orders": [{"order_uuid": str(self.remote)}],
                            "statuses": [{"code": self.label_state}],
                        }
                    },
                )
            assert path == "/v2/print/barcodes/" + str(self.label) + ".pdf"
            return httpx.Response(200, headers={"content-type": "application/pdf"}, content=PDF)

    def client(self):
        return CdekClient("synthetic", "sample", transport=httpx.MockTransport(self))

    def service(self):
        return ShipmentService(
            lambda s, t, provider: Profile(t, FINGERPRINT, self.client(), self.version),
            lambda s, t, provider, v, f: Profile(t, FINGERPRINT, self.client(), self.version),
        )


@pytest.fixture
def admin():
    return db._engine


@pytest.fixture
def case(admin, monkeypatch):
    key = b"synthetic-checkout-key-for-local-test-only"
    monkeypatch.setenv("CHECKOUT_SHIPPING_QUOTE_SECRET", key.decode())
    created = []

    def make(tariff=136, authenticated=False):
        suffix = uuid4().hex[:12]
        tenant = "s" + suffix
        order = "o" + suffix
        product = "p" + suffix
        dispatch = {
            "profile_hash": FINGERPRINT,
            "origin_city_code": 10,
            "recipient_name": PRIVATE,
            "packages": [
                {
                    "offer_id": product,
                    "name": "Example",
                    "weight": 500,
                    "item_weight": 200,
                    "length": 10,
                    "width": 8,
                    "height": 3,
                }
            ],
        }
        if tariff in {136, 137}:
            dispatch["shipment_point"] = "TEST1"
        else:
            dispatch["origin_address"] = "ORIGIN1"
        dispatch["recipient_phone"] = PHONE
        dispatch["destination_address"] = "DESTINATION1"
        delivery = {
            "fee": "345.50",
            "provider": "cdek",
            "method": "carrier",
            "currency": "RUB",
            "tariff_code": tariff,
            "city_code": 20,
            "address": {"display": "DESTINATION1"},
        }
        if tariff in {136, 138}:
            delivery["pickup_point_code"] = "TEST2"
        delivery["dispatch"] = seal(key, tenant, order, delivery, dispatch)
        args = {
            "t": tenant,
            "o": order,
            "p": product,
            "email": suffix + "@example.invalid",
            "phone": None if authenticated else PHONE,
            "data": json.dumps(delivery),
        }
        with admin.begin() as conn:
            uid = conn.scalar(
                text("INSERT INTO users(email,is_confirmed) VALUES (:email,true) RETURNING id"),
                args,
            )
            args.update(uid=uid, buyer=str(uid) if authenticated else None)
            for sql in [
                "INSERT INTO tenants(id,name) VALUES (:t,:t)",
                "INSERT INTO seller_memberships(tenant_id,user_id,role) VALUES (:t,:uid,'staff')",
                "INSERT INTO products(id,tenant_id,external_id,title) VALUES (:p,:t,:p,:p)",
                "INSERT INTO offers(id,product_id,sku) VALUES (:p,:p,:p)",
                """INSERT INTO orders(id,tenant_id,status,channel,total,guest_phone,user_id)
                    VALUES (:o,:t,'paid','web',1545.50,:phone,:buyer)""",
                """INSERT INTO order_items(tenant_id,order_id,offer_id,qty,price)
                    VALUES (:t,:o,:p,1,1200.00)""",
                """INSERT INTO payments(tenant_id,id,order_id,amount,currency,status,provider,provider_intent_id)
                    VALUES (:t,:p,:o,1545.50,'RUB','succeeded','yookassa-test',:p)""",
                """INSERT INTO agent_stock_reservations(tenant_id,order_id,expires_at,state,currency,
                    payment_id,payment_provider,payment_amount) VALUES
                    (:t,:o,now(),'consumed','RUB',:p,'yookassa-test',1545.50)""",
                "INSERT INTO order_deliveries(tenant_id,order_id,shipping) VALUES (:t,:o,CAST(:data AS jsonb))",
            ]:
                conn.execute(text(sql), args)
        created.append(args)
        return {"tenant_id": tenant, "order_id": order, "user_id": uid}, Simulator()

    yield make
    with admin.begin() as conn:
        for args in created:
            for sql in [
                "DELETE FROM cdek_shipments WHERE tenant_id=:t",
                "DELETE FROM payments WHERE tenant_id=:t",
                "DELETE FROM order_items WHERE tenant_id=:t",
                "DELETE FROM orders WHERE tenant_id=:t",
                "DELETE FROM offers WHERE id=:p",
                "DELETE FROM products WHERE id=:p",
                "DELETE FROM tenants WHERE id=:t",
                "DELETE FROM users WHERE id=:uid",
            ]:
                conn.execute(text(sql), args)


def change(admin, key, sql):
    with admin.begin() as conn:
        conn.execute(text(sql), key)


@pytest.mark.parametrize(
    "rate,authenticated", [(136, False), (137, True), (138, True), (139, False)]
)
def test_end_to_end_and_private_snapshot(case, rate, authenticated, caplog):
    key, remote = case(rate, authenticated)
    service = remote.service()
    assert service.create(**key).status == "PENDING"
    assert remote.last_body["recipient"]["phones"] == [{"number": PHONE}]
    assert ("delivery_point" in remote.last_body) == (rate in {136, 138})
    assert ("from_location" in remote.last_body) == (rate in {138, 139})
    assert remote.last_body["packages"][0]["items"][0]["payment"] == {"value": 0}
    assert service.reconcile(**key).status == "CREATED"
    state = service.status(**key)
    assert state.cdek_number == "123456789"
    sink = []
    assert not service.label(**key, consume=sink.append)
    assert service.label(**key, consume=sink.append)
    assert sink == [PDF]
    with session_scope(tenant_id=key["tenant_id"]) as s:
        row = s.execute(text("SELECT * FROM cdek_shipments")).mappings().one()
        assert row["expense"]["total"] == "1545.50"
        assert row["expense"]["fee"] == "345.50"
        assert row["expense"]["packages"][0]["cost"] == "1200.00"
        for private in [PRIVATE, PHONE, "ORIGIN1", "DESTINATION1"]:
            assert private not in repr(row) + repr(state) + caplog.text
    assert service.cancel(**key).status == "CANCEL_PENDING"
    assert service.cancel(**key).cancel_requested
    remote.status = "REMOVED"
    assert service.reconcile(**key).status == "REMOVED"
    assert sum(m == "DELETE" for m, _ in remote.calls) == 1
    with pytest.raises(ShipmentError):
        service.label(**key, consume=sink.append)


def test_parallel_reservations_durable_across_clients(case):
    key, remote = case()
    with ThreadPoolExecutor(5) as pool:
        results = list(pool.map(lambda _: remote.service().create(**key), range(12)))
    assert all(r.status in {"PENDING", "UNKNOWN"} for r in results)
    assert remote.calls.count(("POST", "/v2/orders")) == 1
    assert remote.service().reconcile(**key).status == "CREATED"


def test_lost_response_restart_and_rotation(case, monkeypatch, tmp_path):
    key, remote = case()
    remote.lost = remote.invisible = True
    assert remote.service().create(**key).status == "UNKNOWN"
    rotate_defaults(monkeypatch, tmp_path, "payment", "shipping")
    other = Simulator()
    seen = []

    def archived(session, tenant, provider, version, fingerprint):
        assert provider == "cdek"
        assert version == remote.version
        seen.append((tenant, fingerprint))
        return Profile(tenant, FINGERPRINT, remote.client(), version)

    replacement = ShipmentService(lambda s, t, provider: Profile(t, "b" * 64, other.client()), archived)
    assert replacement.create(**key).status == "UNKNOWN"
    remote.invisible = False
    assert replacement.reconcile(**key).status == "CREATED"
    remote.lost_cancel = True
    assert replacement.cancel(**key).status == "REMOVED"
    assert all(t == key["tenant_id"] and f == FINGERPRINT for t, f in seen)
    assert not other.calls
    assert remote.calls.count(("POST", "/v2/orders")) == 1


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE orders SET status='new' WHERE id=:order_id",
        "UPDATE payments SET status='pending' WHERE order_id=:order_id",
        "UPDATE payments SET amount=100 WHERE order_id=:order_id",
        "UPDATE payments SET provider='dev' WHERE order_id=:order_id",
        "UPDATE payments SET provider_intent_id=NULL WHERE order_id=:order_id",
        "UPDATE agent_stock_reservations SET state='released' WHERE order_id=:order_id",
        "UPDATE order_items SET qty=2 WHERE order_id=:order_id",
        "UPDATE order_deliveries SET shipping=shipping-'dispatch' WHERE order_id=:order_id",
        """INSERT INTO payment_refunds(id,payment_id,amount,currency,status)
       SELECT :order_id,id,100,'RUB','pending' FROM payments WHERE order_id=:order_id""",
        """INSERT INTO payment_discrepancies(tenant_id,order_id,operation,operation_id,reason,first_seen_at,last_seen_at)
       VALUES (:tenant_id,:order_id,'payment','sample','invalid_response',now(),now())""",
    ],
)
def test_server_side_checks(admin, case, sql):
    key, remote = case()
    change(admin, key, sql)
    with pytest.raises(ShipmentError):
        remote.service().create(**key)
    assert not remote.calls


def test_foreign_membership_and_force_rls(case):
    key, remote = case()
    other, _ = case()
    service = remote.service()
    service.create(**key)
    for method in (service.create, service.status, service.reconcile, service.cancel):
        with pytest.raises(HTTPException) as refused:
            method(**{**key, "user_id": other["user_id"]})
        assert refused.value.status_code == 403
    with pytest.raises(HTTPException):
        service.label(**{**key, "user_id": other["user_id"]}, consume=lambda _: pytest.fail())
    with pytest.raises(ShipmentError):
        service.status(**{**other, "order_id": key["order_id"]})
    with session_scope(tenant_id=other["tenant_id"]) as s:
        assert s.scalar(text("SELECT count(*) FROM cdek_shipments")) == 0
        assert s.execute(text("UPDATE cdek_shipments SET status='REMOVED'")).rowcount == 0
        assert s.scalar(
            text(
                "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE relname='cdek_shipments'"
            )
        )
    with pytest.raises(DBAPIError) as err, session_scope(tenant_id=key["tenant_id"]) as s:
        s.execute(text("UPDATE cdek_shipments SET tenant_id=:tenant_id,order_id=:order_id"), other)
    assert err.value.orig.pgcode == "42501"
    assert len(remote.calls) == 1


def test_mismatched_history_never_contacts_carrier(case):
    key, remote = case()
    service = ShipmentService(
        lambda s, t, provider: Profile(t, FINGERPRINT, remote.client()),
        lambda s, t, provider, v, h: Profile("other", h, remote.client(), v),
    )
    service.create(**key)
    with pytest.raises(ShipmentError, match="shipment_profile_unavailable"):
        service.reconcile(**key)
    assert len(remote.calls) == 1


def test_lost_label_claim_never_reposted(case):
    key, remote = case()
    service = remote.service()
    service.create(**key)
    service.reconcile(**key)
    remote.lost_label = True
    with pytest.raises(ShipmentError, match="shipment_provider_unavailable") as exc:
        service.label(**key, consume=lambda _: pytest.fail())
    assert exc.value.__context__ is None
    with pytest.raises(ShipmentError, match="shipment_label_unconfirmed"):
        remote.service().label(**key, consume=lambda _: pytest.fail())
    assert remote.calls.count(("POST", "/v2/print/barcodes")) == 1


def test_mismatched_version_never_contacts_another_profile(case):
    key, remote = case()
    remote.service().create(**key)
    other = Simulator()
    service = ShipmentService(
        lambda s, t, provider: None, lambda s, t, provider, v, h: Profile(t, h, other.client(), other.version)
    )
    with pytest.raises(ShipmentError, match="shipment_profile_unavailable"):
        service.reconcile(**key)
    assert not other.calls


def test_revoke_before_pdf_delivery(case, admin):
    key, remote = case()
    service = remote.service()
    service.create(**key)
    service.reconcile(**key)
    assert not service.label(**key, consume=lambda _: pytest.fail())
    change(admin, key, "UPDATE seller_memberships SET revoked_at=now() WHERE tenant_id=:tenant_id")
    with pytest.raises(HTTPException):
        service.label(**key, consume=lambda _: pytest.fail())
    assert all(not path.endswith(".pdf") for _, path in remote.calls)


def test_wrong_profile_prevents_initial_claim(case):
    key, remote = case()
    service = ShipmentService(
        lambda s, t, provider: Profile(t, "0" * 64, remote.client()), lambda *args: None
    )
    with pytest.raises(ShipmentError, match="shipment_profile_unavailable"):
        service.create(**key)
    assert not remote.calls
    with pytest.raises(ShipmentError, match="shipment_not_found"):
        service.status(**key)


def test_terminal_state_cannot_regress(case):
    key, remote = case()
    service = remote.service()
    service.create(**key)
    remote.status = "DELIVERED"
    assert service.reconcile(**key).status == "DELIVERED"
    remote.status = "CREATED"
    assert service.reconcile(**key).status == "DELIVERED"
    with pytest.raises(ShipmentError, match="shipment_not_cancellable"):
        service.cancel(**key)


def test_crash_after_post_only_get_on_another_worker(case):
    key, remote = case()

    class WorkerStopped(BaseException):
        pass

    class Worker:
        def create_shipment(self, **params):
            remote.client().create_shipment(**params)
            raise WorkerStopped()

    service = ShipmentService(
        lambda s, t, provider: Profile(t, FINGERPRINT, Worker(), remote.version), lambda *args: None
    )
    with pytest.raises(WorkerStopped):
        service.create(**key)
    assert remote.service().create(**key).status == "UNKNOWN"
    assert remote.service().reconcile(**key).status == "CREATED"
    assert remote.calls.count(("POST", "/v2/orders")) == 1


def test_private_pdf_sink_failure_is_sanitized(case, caplog):
    key, remote = case()
    service = remote.service()
    service.create(**key)
    service.reconcile(**key)
    assert not service.label(**key, consume=lambda _: pytest.fail())

    def fail(data):
        raise RuntimeError(data.decode())

    with pytest.raises(ShipmentError, match="^shipment_label_delivery_failed$") as exc:
        service.label(**key, consume=fail)
    assert exc.value.__context__ is None and PRIVATE not in caplog.text


def test_corrupt_provider_state_is_not_published(case):
    key, remote = case()
    service = remote.service()
    service.create(**key)
    remote.status = PRIVATE
    with pytest.raises(ShipmentError, match="shipment_status_invalid"):
        service.reconcile(**key)
    assert service.status(**key).status == "PENDING"


def _http(key, remote):
    from datetime import UTC, datetime, timedelta

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.core.api.seller_shipments import shipment_router
    from src.core.repositories.access_tokens import AccessTokensRepository

    token = uuid4().hex
    with session_scope(tenant_id="") as s:
        AccessTokensRepository(s).create(
            key["user_id"], token, datetime.now(UTC) + timedelta(minutes=1)
        )
    app = FastAPI()
    app.include_router(shipment_router(remote.service()))
    path = f"/api/v1/seller/shops/{key['tenant_id']}/orders/shipment"
    return (
        TestClient(app, headers={"Authorization": "Bearer " + token}),
        path,
        {"order_id": key["order_id"]},
    )


@pytest.mark.parametrize("order_status", ["paid", "packed"])
def test_seller_http_paid_order_label_and_cancel(case, admin, caplog, order_status):
    key, remote = case(137, True)
    change(
        admin,
        {**key, "status": order_status},
        "UPDATE orders SET status=:status WHERE id=:order_id",
    )
    client, path, params = _http(key, remote)
    with client:
        assert client.get(path, params=params).status_code == 404
        assert not remote.calls
        response = client.post(path, params=params)
        assert response.status_code == 200
        assert response.json() == {
            "status": "PENDING",
            "cdek_number": None,
            "cancel_requested": False,
            "label_requested": False,
            "refund_review_required": False,
        }
        assert client.post(path, params=params).json() == response.json()
        assert client.get(path, params=params).json() == response.json()
        assert len(remote.calls) == 1
        synced = client.post(path + "/sync", params=params)
        assert synced.status_code == 200 and synced.json()["cdek_number"] == "123456789"
        label = path + "/label"
        assert client.get(label, params=params).status_code == 409
        assert len(remote.calls) == 2
        for _ in range(2):
            requested = client.post(label, params=params)
            assert requested.status_code == 202 and requested.content == b""
        assert remote.calls.count(("POST", "/v2/print/barcodes")) == 1
        assert all(not url.endswith(".pdf") for _, url in remote.calls)
        pdf = client.get(label, params=params)
        assert pdf.status_code == 200 and pdf.content == PDF
        assert pdf.headers["content-type"] == "application/pdf"
        assert "no-store" in pdf.headers["cache-control"]
        assert pdf.headers["content-disposition"] == 'attachment; filename="shipment-label.pdf"'
        assert pdf.headers["x-content-type-options"] == "nosniff"
        assert client.post(path + "/cancel", params=params).json()["status"] == "CANCEL_PENDING"
        assert client.get(label, params=params).status_code == 409
        assert PRIVATE not in caplog.text + synced.text and PHONE not in caplog.text + synced.text


@pytest.mark.parametrize("state", ["shipped", "delivered", "refunded", "new", "processing"])
def test_http_rejects_non_dispatchable_state(case, admin, state):
    key, remote = case()
    change(admin, {**key, "state": state}, "UPDATE orders SET status=:state WHERE id=:order_id")
    client, path, params = _http(key, remote)
    with client:
        resp = client.post(path, params=params)
        assert (
            resp.status_code == 409
            and resp.json()["detail"]["code"] == "shipment_paid_order_required"
        )
        assert not remote.calls


def test_http_authentication_other_store_and_query(case):
    key, remote = case()
    other, _ = case()
    client, path, params = _http(key, remote)
    with client:
        assert client.get(path, headers={"Authorization": ""}, params=params).status_code == 401
        assert client.get(path).status_code == 422
        assert client.post(path, params={"order_id": "a" * 65}).status_code == 422
        foreign = path.replace(key["tenant_id"], other["tenant_id"])
        for method, suffix in [
            ("GET", ""),
            ("POST", ""),
            ("POST", "/sync"),
            ("POST", "/cancel"),
            ("POST", "/label"),
            ("GET", "/label"),
        ]:
            assert (
                client.request(
                    method, foreign + suffix, params={"order_id": other["order_id"]}
                ).status_code
                == 403
            )
        assert not remote.calls


def test_fragment_matches_router(case):
    from pathlib import Path

    import yaml
    from scripts.validate_openapi import CONTRACT_VERSION

    key, remote = case()
    client, _, _ = _http(key, remote)
    spec = yaml.safe_load(
        (Path(__file__).parents[1] / "contracts/http/core.openapi.yaml").read_text()
    )
    actual = client.app.openapi()
    assert spec["info"]["version"] == CONTRACT_VERSION
    spec["paths"] = {p: v for p, v in spec["paths"].items() if "/orders/shipment" in p}
    assert set(actual["paths"]) == {"/api/v1" + p for p in spec["paths"]}
    for path, actions in spec["paths"].items():
        handlers = actual["paths"]["/api/v1" + path]
        assert set(handlers) == set(actions) - {"parameters"}
        for method, handler in handlers.items():
            assert handler["operationId"] == actions[method]["operationId"]
            assert {(p["name"], p["in"]) for p in handler["parameters"]} == {
                ("order_id", "query"),
                ("tenant_id", "path"),
            }
            assert "requestBody" not in handler
    assert set(spec["components"]["schemas"]["SellerShipment"]["required"]) == set(
        actual["components"]["schemas"]["SellerShipment"]["required"]
    )


def test_http_read_only_pending_label(case):
    key, remote = case()
    client, path, params = _http(key, remote)
    with client:
        client.post(path, params=params).raise_for_status()
        client.post(path + "/sync", params=params).raise_for_status()
        path += "/label"
        assert client.post(path, params=params).status_code == 202
        remote.label_state = "PROCESSING"
        for _ in range(2):
            pending = client.get(path, params=params)
            assert pending.status_code == 202 and pending.content == b""
            assert pending.headers["retry-after"] == "3"
            assert "no-store" in pending.headers["cache-control"]
        assert all(not url.endswith(".pdf") for _, url in remote.calls)
        remote.label_state = "READY"
        assert client.get(path, params=params).content == PDF
        assert remote.calls.count(("POST", "/v2/print/barcodes")) == 1


def test_refund_reservation_racing_dispatch(admin, case):
    """The second statement must observe a refund committed while waiting on payment."""
    from time import monotonic, sleep

    key, remote = case()
    with ThreadPoolExecutor(1) as pool:
        with admin.begin() as conn:
            conn.execute(text("SELECT id FROM payments WHERE order_id=:order_id FOR UPDATE"), key)
            pending = pool.submit(remote.service().create, **key)
            deadline = monotonic() + 5
            blocked = text("""SELECT EXISTS (SELECT FROM pg_locks
                     WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))""")
            while not conn.scalar(blocked):
                assert not pending.done() and monotonic() < deadline
                sleep(0.01)
            conn.execute(
                text("""INSERT INTO payment_refunds(id,payment_id,amount,currency,status)
                 SELECT :order_id,id,100,'RUB','pending' FROM payments WHERE order_id=:order_id"""),
                key,
            )
        with pytest.raises(ShipmentError, match="shipment_payment_conflict"):
            pending.result(timeout=5)
    assert not remote.calls


def test_required_allows_existing_dispatch_but_checks_new_ones(case, monkeypatch):
    key, remote = case(137, True)
    other_key, other_remote = case(137, True)
    service = remote.service()
    service.create(**key)
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    monkeypatch.delenv("SAAS_LEGAL_STORES", raising=False)
    with pytest.raises(HTTPException) as blocked:
        other_remote.service().create(**other_key)
    assert blocked.value.status_code == 403
    assert other_remote.calls == []
    service.create(**key)
    service.reconcile(**key)
    assert remote.calls.count(("POST", "/v2/orders")) == 1
    assert [method for method, _ in remote.calls] == ["POST", "GET"]
