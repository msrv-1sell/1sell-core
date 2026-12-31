"""Shipment recovery is gated by a durably observed first response."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text

from src.core import db
from src.core.app import create_app
from src.core.services import checkout_adapter_storage as storage
from src.core.services import payment_reconciliation

from test_checkout_adapters_v1 import checkout, isolated, runtime_role, storefront  # noqa: F401
from test_checkout_shipment_actions import TARGET, action_fixture  # noqa: F401

ANCHOR = "fixture-private-first-response"
CONFLICT = "fixture-conflicting-reference"


@pytest.mark.parametrize("first_result", ["anchor", "timeout", "connection", "invalid_result", "lost_database"])
def test_shipment_first_response_controls_all_recovery(action_fixture, runtime_role, monkeypatch, caplog, first_result):
    import fixture_ship

    entered, finish = Event(), Event()
    calls = []
    observed = {"reference": CONFLICT}

    class Shipping(fixture_ship.Shipping):
        def create_shipment(self, _context, request):
            calls.append(("create", request["operation_id"]))
            entered.set()
            assert finish.wait(5)
            if first_result == "timeout":
                raise TimeoutError("Synthetic lost first carrier reply")
            if first_result == "connection":
                raise ConnectionError("Synthetic carrier connection closed")
            if first_result == "invalid_result":
                return {"status": "unknown", "external_id": ANCHOR, "parcel_ids": ["different-parcel"]}
            return {"status": "unknown", "external_id": ANCHOR, "parcel_ids": request["parcel_ids"],
                    "tracking_number": "unconfirmed-tracking"}

        def lookup_shipment(self, _context, request):
            calls.append(("lookup", request["external_id"]))
            return {"status": "pending", "external_id": observed["reference"], "parcel_ids": request["parcel_ids"]}

    monkeypatch.setattr(fixture_ship, "Shipping", Shipping)
    client, route, owners, tenant, identity = action_fixture(
        "fixture-ship", "1.0.0", {"account": "fixture-depot"}, {"credential": "synthetic-only"},
        currency="EUR", country="DE",
    )
    auth = owners[tenant]
    with db.session_scope(tenant_id=tenant) as session:
        operations = storage.table(session, storage.OPERATION)
        session.execute(operations.update().where(operations.c.id == identity).values(result={"dispatch_state": "queued"}))

    terminated = []
    admin = create_engine(db.build_database_url())

    def interrupt_result(connection, _cursor, statement, parameters, *_):
        if statement.startswith("UPDATE checkout_adapter_operations SET result") and ANCHOR in str(parameters.get("result", "")):
            pid = connection.connection.driver_connection.get_backend_pid()
            with admin.begin() as control:
                terminated.append(control.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}))

    if first_result == "lost_database":
        event.listen(db._engine, "before_cursor_execute", interrupt_result)
    try:
        with TestClient(create_app()) as second, ThreadPoolExecutor(max_workers=1) as pool:
            sent = pool.submit(client.post, route, headers=auth)
            try:
                assert entered.wait(4)
                simultaneous = second.post(route, headers=auth)
                assert simultaneous.status_code == 200 and simultaneous.json()["status"] == "unknown"
                assert simultaneous.json()["dispatch_state"] == "reconciliation_required"
                assert calls == [("create", str(identity))]
            finally:
                finish.set()
            response = sent.result(timeout=7)
    finally:
        if first_result == "lost_database":
            event.remove(db._engine, "before_cursor_execute", interrupt_result)
        admin.dispose()

    view = response.json()
    assert response.status_code == 200 and view["operation_id"] == str(identity) and view["status"] == "unknown"
    assert view["parcel_ids"] == [TARGET] and "tracking_number" not in view
    assert ANCHOR not in response.text and CONFLICT not in response.text
    with db.session_scope(tenant_id=tenant) as session:
        saved = session.scalar(text("SELECT result FROM checkout_adapter_operations WHERE id=:id"), {"id": identity})
    expected = {"anchor": {"status": "unknown", "lookup_anchor": ANCHOR},
                "timeout": {"status": "unknown"}, "connection": {"status": "unknown"},
                "invalid_result": {"dispatch_state": "in_flight"}, "lost_database": {"dispatch_state": "in_flight"}}
    assert saved == expected[first_result]
    assert terminated == ([True] if first_result == "lost_database" else [])

    monkeypatch.setattr(payment_reconciliation, "maintenance_tenants", lambda: [tenant])
    monkeypatch.setattr(payment_reconciliation, "_installed_position", ("", {}))
    with TestClient(create_app()) as restarted:
        repeat = restarted.post(route, headers=auth)
        assert repeat.status_code == 200 and repeat.json()["operation_id"] == str(identity)
        assert ANCHOR not in repeat.text and CONFLICT not in repeat.text
        if first_result == "anchor":
            assert repeat.json()["status"] == "unknown"
            assert calls == [("create", str(identity)), ("lookup", ANCHOR)]
            observed["reference"] = ANCHOR
            assert restarted.post(route, headers=auth).json()["status"] == "pending"
            assert calls[-1] == ("lookup", ANCHOR)
        elif first_result in {"timeout", "connection"}:
            assert repeat.json()["status"] == "pending"
            assert calls == [("create", str(identity)), ("lookup", None)]
        else:
            assert repeat.json()["status"] == "unknown"
            assert payment_reconciliation._scan_installed(monotonic() + 8, 4) == 0
            assert calls == [("create", str(identity))]
        order = route.split("/orders/")[1].split("/")[0]
        detail = restarted.get(f"/api/v1/seller/shops/{tenant}/orders/detail", headers=auth, params={"order_id": order})
        assert detail.status_code == 200 and ANCHOR not in detail.text and CONFLICT not in detail.text
    assert ANCHOR not in caplog.text and CONFLICT not in caplog.text


@pytest.mark.parametrize("old_state, next_state", [("pending", "created"), ("created", "in_transit"), ("in_flight", None)])
def test_existing_shipment_recovery_respects_persisted_evidence(action_fixture, runtime_role, monkeypatch, old_state, next_state):
    import fixture_ship

    references = []
    observed = {"reference": CONFLICT}

    class Shipping(fixture_ship.Shipping):
        def create_shipment(self, _context, _request):
            pytest.fail("A previously reserved shipment cannot be created again")

        def lookup_shipment(self, _context, request):
            if next_state is None:
                pytest.fail("An unfinished first response has no safe journal lookup")
            references.append(request["external_id"])
            return {"status": next_state, "external_id": observed["reference"], "parcel_ids": request["parcel_ids"]}

    monkeypatch.setattr(fixture_ship, "Shipping", Shipping)
    client, route, owners, tenant, identity = action_fixture(
        "fixture-ship", "1.0.0", {"account": "fixture-depot"}, {"credential": "synthetic-only"},
        currency="EUR", country="DE",
    )
    auth = owners[tenant]
    saved = {"dispatch_state": old_state} if next_state is None else {
        "status": old_state, "external_id": ANCHOR, "parcel_ids": [TARGET],
    }
    with db.session_scope(tenant_id=tenant) as session:
        operations = storage.table(session, storage.OPERATION)
        session.execute(operations.update().where(operations.c.id == identity).values(result=saved))
    declined = client.post(route, headers=auth)
    assert declined.status_code == 200 and declined.json()["status"] == (old_state if next_state else "unknown")
    assert ANCHOR not in declined.text and CONFLICT not in declined.text
    if next_state is None:
        assert references == []
        monkeypatch.setattr(payment_reconciliation, "maintenance_tenants", lambda: [tenant])
        monkeypatch.setattr(payment_reconciliation, "_installed_position", ("", {}))
        assert payment_reconciliation._scan_installed(monotonic() + 8, 4) == 0
    else:
        observed["reference"] = ANCHOR
        assert client.post(route, headers=auth).json()["status"] == next_state
        assert references == [ANCHOR, ANCHOR]
