"""Contract coverage for privately stored asynchronous carrier actions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from time import monotonic
from uuid import UUID, uuid4
import json

import pytest
from sqlalchemy import exc, text

from src.core.db import session_scope
from src.core.services import checkout_adapter_flow as flow, checkout_adapter_storage as storage
from src.core.services import payment_reconciliation
from test_agent_checkout import checkout  # noqa: F401
from test_checkout_adapters_v1 import isolated, put, seller  # noqa: F401
from test_payment_reconciliation import runtime_role  # noqa: F401
from test_saas_order_checkout import storefront  # noqa: F401

SHIPMENT = "50000000-0000-4000-8000-000000000001"
TARGET = "parcel-1"


@pytest.fixture
def action_fixture(isolated, monkeypatch):
    (client, tenant, _offer, *_), _terms, owners = isolated
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_SHIPMENT_ACTIONS", "1")

    def prepare(adapter, adapter_version, settings, secrets, *, currency="RUB", country="RU"):
        monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_INSTALLED", f"shipping:{adapter}@{adapter_version}")
        monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_SHOPS", json.dumps({tenant: [f"shipping:{adapter}"]}))
        monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_CURRENCY_SCALES", '{"RUB":2,"EUR":2}')
        profile = uuid4()
        profile_version = put(client, tenant, owners[tenant], str(profile), {
            "expected_version": None, "kind": "shipping", "adapter_id": adapter, "adapter_version": adapter_version,
            "country": country, "currency": currency, "settings": settings, "secrets": secrets,
        })
        order = f"order-{uuid4().hex}"
        operation = uuid4()
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("INSERT INTO orders (id, tenant_id, status, channel, total) VALUES (:id,:tenant,'paid','web',1)"),
                            {"id":order,"tenant":tenant})
            stored = storage.profiles(session, tenant, profile, UUID(profile_version))
            row = flow._insert(session, tenant, stored, operation, {
                "order_id": order, "operation_id": str(operation), "method_id": "door", "sender_ref": str(operation),
                "parcel_ids": [TARGET],
            }, "shipping", TARGET)
            session.execute(storage.table(session, storage.OPERATION).update().where(
                storage.table(session, storage.OPERATION).c.id == row["id"],
            ).values(result={"status": "created", "external_id": SHIPMENT, "parcel_ids": [TARGET]}))
            session.execute(storage.table(session, "order_deliveries").insert().values(
                tenant_id=tenant, order_id=order,
                shipping={"method": "carrier", "address": {"display": "Synthetic address"}, "fee": "1.00",
                          "provider": adapter, "managed_checkout": True, "currency": currency},
            ))
            session.execute(storage.table(session, storage.QUOTE).insert().values(
                id=uuid4(), tenant_id=tenant, order_id=order, profile_id=profile,
                profile_version=UUID(profile_version), method_id="door", terms_version=_terms,
                cart={_offer: 1}, expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                snapshot={"delivery_mode": "door", "amount": "1.00", "currency": currency, "currency_scale": 2,
                          "points": [], "destination": "Synthetic address", "min_days": 1, "max_days": 2,
                          "volumetric_g": {TARGET: 500}, "dispatch": {"parcels": [TARGET]},
                          "logistics": {"parcels": [{"id": TARGET, "contents": {_offer: 1},
                                                     "dimensions_mm": {"length_mm": 80, "width_mm": 50, "height_mm": 30},
                                                     "gross_weight_g": 500}]}},
            ))
        return client, f"{seller(tenant)}/orders/{order}/shipments/{TARGET}", owners, tenant, operation

    yield prepare
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("DELETE FROM checkout_shipment_actions WHERE tenant_id=:tenant"), {"tenant": tenant})


def test_one_cancel_claim_and_scoped_reader(action_fixture, runtime_role, monkeypatch):
    import fixture_ship

    entered, finish = Event(), Event()
    calls = []
    observed = {"status": "unknown"}

    class AsyncFixture(fixture_ship.Shipping):
        def manifest(self):
            value = super().manifest()
            value["capabilities"].append("shipping.cancel-async")
            return value

        def start_shipment_action(self, context, request):
            calls.append(("start", request["operation_id"], context["profile_version"]))
            entered.set()
            assert finish.wait(6)
            raise TimeoutError("synthetic response lost after provider commit")

        def lookup_shipment_action(self, context, request):
            calls.append(("lookup", request["operation_id"], context["profile_version"]))
            return {"operation_id": request["operation_id"], **observed}

    monkeypatch.setattr(fixture_ship, "Shipping", AsyncFixture)
    client, route, owners, tenant, shipment = action_fixture(
        "fixture-ship", "1.0.0", {"account": "fixture-depot"}, {"credential": "synthetic-only"},
        currency="EUR", country="DE",
    )
    auth = owners[tenant]
    action_route = route + "/actions/cancel"
    assert client.get(action_route, headers=auth).status_code == 404
    assert client.get(action_route, headers=owners[f"other-{tenant}"]).status_code == 403
    assert client.post(action_route, headers=owners[f"other-{tenant}"]).status_code == 403
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, action_route, headers=auth)
        assert entered.wait(4)
        repeat = pool.submit(client.post, route + "/cancel", headers=auth)
        try:
            assert repeat.result(timeout=4).json()["status"] == "created"
        finally:
            finish.set()
        result = first.result(timeout=4)
    assert result.status_code == 200 and result.json()["dispatch_state"] == "reconciliation_required"
    action_id = result.json()["operation_id"]
    assert client.get(action_route, headers=auth).json() == result.json()
    order_id = route.split("/orders/")[1].split("/")[0]
    detail = client.get(f"/api/v1/seller/shops/{tenant}/orders/detail", headers=auth, params={"order_id": order_id})
    assert detail.status_code == 200
    view = detail.json()["shipping"]["shipments"][0]
    assert view["action_statuses"] == {"cancel": "unknown"}
    assert "cancel" not in view["actions"]
    assert [kind for kind, *_ in calls] == ["start", "lookup"]
    observed["status"] = "succeeded"
    monkeypatch.setattr(payment_reconciliation, "maintenance_tenants", lambda: [tenant])
    monkeypatch.setattr(payment_reconciliation, "_installed_position", ("", {}))
    assert payment_reconciliation._scan_installed(monotonic() + 8, 4) == 2  # shipment and action
    assert client.get(action_route, headers=auth).json() == {
        "operation_id": action_id, "action": "cancel", "status": "succeeded", "dispatch_state": "recorded",
    }
    assert client.get(route, headers=auth).json()["status"] == "cancelled"
    assert client.post(action_route, headers=auth).json()["operation_id"] == action_id
    assert [kind for kind, *_ in calls] == ["start", "lookup", "lookup"]
    assert {identity for _, identity, _ in calls} == {action_id}
    assert len({version for _, _, version in calls}) == 1
    with session_scope(tenant_id=f"other-{tenant}") as session:
        assert session.scalar(text("SELECT count(*) FROM checkout_shipment_actions")) == 0
        with pytest.raises(exc.IntegrityError):
            session.execute(text("""INSERT INTO checkout_shipment_actions
                (id,tenant_id,shipment_operation_id,action,shipment_ref)
                VALUES (:id,:tenant,:shipment,'label','synthetic')"""),
                {"id": uuid4(), "tenant": f"other-{tenant}", "shipment": shipment},
            )
        session.rollback()


def test_async_label_requires_post_and_rejects_mismatched_observations(action_fixture, monkeypatch):
    import fixture_ship

    calls = []
    reply = {"status": "pending", "action_ref": "provider-private-ref"}

    class AsyncFixture(fixture_ship.Shipping):
        def manifest(self):
            value = super().manifest()
            value["capabilities"].append("shipping.label-async")
            return value

        def start_shipment_action(self, context, request):
            calls.append(("start", context["profile_version"]))
            return {"operation_id": request["operation_id"], **reply}

        def lookup_shipment_action(self, context, request):
            assert request["action_ref"] == "provider-private-ref"
            calls.append(("lookup", context["profile_version"]))
            return {"operation_id": request["operation_id"], **reply}

        def label(self, _context, request):
            assert request["action_ref"] == "provider-private-ref"
            return {"status": "ready", "content_type": "application/pdf", "content": b"%PDF-1.4\n%%EOF"}

    monkeypatch.setattr(fixture_ship, "Shipping", AsyncFixture)
    client, route, owners, tenant, _ = action_fixture(
        "fixture-ship", "1.0.0", {"account": "fixture-depot"}, {"credential": "synthetic-only"},
        currency="EUR", country="DE",
    )
    auth = owners[tenant]
    assert client.get(route + "/label", headers=auth).status_code == 409
    assert client.post(route + "/label", headers=auth).status_code == 405
    action_route = route + "/actions/label"
    result = client.post(action_route, headers=auth)
    assert result.status_code == 200 and result.json()["status"] == "pending"
    assert result.headers["cache-control"] == "private, no-store"
    assert "provider-private-ref" not in result.text
    pending = result.json()
    assert client.get(action_route, headers=auth).json() == pending
    assert client.get(route + "/label", headers=auth).status_code == 409
    assert len(calls) == 1
    recorded = client.get(route, headers=auth).json()
    disabled = client.post(f"{seller(tenant)}/{recorded['profile_id']}/disable", headers=auth,
                           json={"expected_version": recorded["profile_version"]})
    assert disabled.status_code == 200 and disabled.json()["version"] != recorded["profile_version"]
    reply.update(status="succeeded", action_ref="foreign-ref")
    assert client.post(action_route, headers=auth).json() == pending
    reply.update(action_ref="provider-private-ref", operation_id=str(uuid4()))
    assert client.post(action_route, headers=auth).json() == pending
    del reply["operation_id"]
    ready = client.post(action_route, headers=auth).json()
    assert ready == {**pending, "status": "succeeded"}
    assert client.get(route + "/label", headers=auth).content.startswith(b"%PDF-")
    assert [kind for kind, _ in calls] == ["start", "lookup", "lookup", "lookup"]
    assert len({version for _, version in calls}) == 1


def test_synchronous_label_keeps_existing_unavailable_response_before_carrier_id(action_fixture, monkeypatch):
    import fixture_ship

    class LabelFixture(fixture_ship.Shipping):
        def manifest(self):
            manifest = super().manifest()
            manifest["capabilities"].append("shipping.label")
            return manifest

        def label(self, _context, _request):
            pytest.fail("A shipment with no provider ID cannot fetch a label")

    monkeypatch.setattr(fixture_ship, "Shipping", LabelFixture)
    client, route, owners, tenant, shipment = action_fixture(
        "fixture-ship", "1.0.0", {"account": "fixture-depot"}, {"credential": "synthetic-only"},
        currency="EUR", country="DE",
    )
    with session_scope(tenant_id=tenant) as session:
        operations = storage.table(session, storage.OPERATION)
        session.execute(operations.update().where(operations.c.id == shipment).values(result={"status": "pending"}))
    result = client.get(route + "/label", headers=owners[tenant])
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "checkout_adapter_label_unavailable"
    order_id = route.split("/orders/")[1].split("/")[0]
    legacy = client.get(f"/api/v1/seller/shops/{tenant}/orders/detail", headers=owners[tenant], params={"order_id": order_id})
    row = legacy.json()["shipping"]["shipments"][0]
    assert "prepare_label" not in row["actions"] and "action_statuses" not in row
