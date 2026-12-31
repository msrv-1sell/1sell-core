"""The notification endpoint can only wake a pinned, read-only payment lookup."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from hmac import compare_digest, digest
import json
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import text

from src.core.db import session_scope
from src.core.services import checkout_adapters as wire, payment_reconciliation as worker

from test_checkout_adapters_v1 import FRONT, ORDERS, checkout, isolated, profile, put, runtime_role, storefront  # noqa: F401

PATH = "/internal/v1/checkout-adapters/payment-notifications"
_PRIVATE = "synthetic-notice-untrusted-contact"
_SIGNED_FIELDS = ("binding", "event", "status")


def signed_notice(payload):
    signed = {key: payload[key] for key in _SIGNED_FIELDS}
    return digest(b"synthetic-private-key-27", json.dumps(signed, sort_keys=True).encode(), "sha256").hex()


@pytest.mark.parametrize("adapter_version", ["1.0.0", "1.0.1"])
def test_notification_scope_admission_dedup_and_periodic_retry(isolated, runtime_role, monkeypatch, caplog, adapter_version):
    import fixture_pay
    import fixture_pay_v2

    (client, tenant, offer, host, *_), terms, owners = isolated
    other = f"other-{tenant}"
    cls = fixture_pay.Payment if adapter_version == "1.0.0" else fixture_pay_v2.Payment
    settings = {"status": "pending", "lookup_unavailable": False}
    writes = []
    reads = []
    manifest = cls.manifest
    monkeypatch.setattr(cls, "manifest", lambda self: {
        **manifest(self), "capabilities": [*manifest(self)["capabilities"], wire.PAYMENT_NOTIFICATION],
    })

    def binding(_self, _context, request):
        assert set(request) == {"operation_id", "order_id"}
        return request["operation_id"]

    def verify(_self, context, request):
        payload = json.loads(request["body"])
        assert set(request["headers"]) == {"x-fixture-signature"}
        if not compare_digest(signed_notice(payload), request["headers"]["x-fixture-signature"]):
            return None
        return {"binding": payload["binding"], "event_key": payload["event"]}

    def start(_self, context, request):
        writes.append((context["tenant_id"], request["operation_id"]))
        return {"status": "pending", "external_id": "notice-external-fixture",
                "amount": request["amount"], "currency": request["currency"]}

    def lookup(_self, context, request):
        reads.append((context["tenant_id"], context["profile_version"], request["operation_id"]))
        if settings["lookup_unavailable"]:
            raise TimeoutError("synthetic transport unavailable")
        result = {"status": settings["status"], "external_id": "notice-external-fixture",
                  "amount": request["amount"], "currency": request["currency"]}
        if settings["status"] == "succeeded":
            result["receipt_status"] = "succeeded"
        return result

    monkeypatch.setattr(cls, "payment_notification_binding", binding, raising=False)
    monkeypatch.setattr(cls, "verify_payment_notification", verify, raising=False)
    monkeypatch.setattr(cls, "start_payment", start)
    monkeypatch.setattr(cls, "lookup_payment", lookup)
    monkeypatch.setenv("CHECKOUT_ADAPTER_PAYMENT_NOTIFICATIONS_V1", "1")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_RECONCILIATION", "1")
    identity, foreign_identity = str(uuid4()), str(uuid4())
    version = put(client, tenant, owners[tenant], identity, profile("payment", "active", adapter_version=adapter_version))
    other_version = put(client, other, owners[other], foreign_identity, profile("payment", "other", adapter_version=adapter_version))

    placed = client.post(ORDERS, headers=host, json={"items": [{"offer_id": offer, "qty": 1}],
                         "fulfillment_method": "pickup", "sale_terms_acceptance": {"version": terms}})
    assert placed.status_code == 201
    order = placed.json()["id"]
    guest = {**host, "X-Guest-Order-Session": placed.headers["X-Guest-Order-Session"]}
    payment_path = f"{FRONT}/orders/{order}/payment"
    selection = {"profile_id": identity, "profile_version": version, "method_id": "card"}
    first = client.post(payment_path, headers=guest, json=selection)
    assert first.status_code == 200 and first.json()["status"] == "pending"
    operation = first.json()["operation_id"]
    next_version = put(client, tenant, owners[tenant], identity, profile("payment", "next", version, adapter_version=adapter_version))

    def route(shop, profile_id, profile_version):
        return dict(tenant_id=shop, profile_id=profile_id, profile_version=profile_version, headers=["x-fixture-signature"])

    monkeypatch.setenv("CHECKOUT_ADAPTER_PAYMENT_NOTIFICATION_ROUTES", json.dumps({
        "pin": route(tenant, identity, version),
        "rotated": route(tenant, identity, next_version),
        "foreign": route(other, foreign_identity, other_version),
    }))
    payload = {"binding": operation, "event": "event-001", "status": "succeeded", "unsigned": _PRIVATE}
    headers = {"X-Fixture-Signature": signed_notice(payload), "X-Tenant-Id": other, "X-Other": _PRIVATE}
    assert client.post(f"{PATH}/pin", json=payload).status_code == 404
    assert client.post(f"{PATH}/pinned-unknown", headers=headers, json=payload).status_code == 404
    assert client.post(f"{PATH}/foreign", headers=headers, json=payload).status_code == 404
    assert client.post(f"{PATH}/rotated", headers=headers, json=payload).status_code == 404
    assert client.post(f"{PATH}/pin", headers=headers, json={**payload, "status": "pending"}).status_code == 404
    repeated_headers = [("X-Fixture-Signature", headers["X-Fixture-Signature"])] * 2
    assert client.post(f"{PATH}/pin", headers=repeated_headers, json=payload).status_code == 400
    assert client.post(f"{PATH}/pin", headers=headers, content=bytes(16_385)).status_code == 413
    with monkeypatch.context() as off:
        off.setenv("CHECKOUT_ADAPTER_PAYMENT_NOTIFICATIONS_V1", "0")
        assert client.post(f"{PATH}/pin", headers=headers, json=payload).status_code == 404
    with monkeypatch.context() as missing_pin:
        missing_pin.setenv("CHECKOUT_ADAPTERS_V1_INSTALLED", "")
        assert client.post(f"{PATH}/pin", headers=headers, json=payload).status_code == 404

    def send_body(i):
        raw = json.dumps({**payload, "unsigned": f"{_PRIVATE}-{i}"}, indent=2 if i else None)
        reply = client.post(f"{PATH}/pin", headers=headers, content=raw)
        return reply.status_code, reply.content, reply.headers["Cache-Control"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(send_body, range(8))) == [(204, b"", "no-store")] * 8
    second_event = {**payload, "event": "event-002"}
    second = client.post(f"{PATH}/pin", json=second_event, headers={"X-Fixture-Signature": signed_notice(second_event)})
    assert second.status_code == 204
    assert writes == [(tenant, operation)] and reads == []
    with session_scope(tenant_id=tenant) as session:
        bindings = session.execute(text("SELECT binding_hash, wake_at IS NOT NULL FROM checkout_payment_notification_bindings")).all()
        assert [(bytes(digest), queued) for digest, queued in bindings] == [(sha256(operation.encode()).digest(), True)]
        events = session.execute(text("SELECT event_hash FROM checkout_payment_notification_events")).scalars().all()
        assert {bytes(value) for value in events} == {sha256(key.encode()).digest() for key in ("event-001", "event-002")}
        assert session.scalar(text("SELECT status FROM payments WHERE id=:id"), {"id": operation}) == "pending"
    with session_scope(tenant_id=other) as session:
        assert session.scalar(text("SELECT count(*) FROM checkout_payment_notification_events")) == 0
        assert session.scalar(text("SELECT count(*) FROM checkout_payment_notification_bindings")) == 0

    monkeypatch.setattr(worker, "maintenance_tenants", lambda: [tenant])
    monkeypatch.setattr(worker, "_installed_position", ("", {}))
    worker._scan_installed(monotonic() + 8, 4)
    assert reads == [(tenant, version, operation)]
    assert send_body(9) == (204, b"", "no-store")
    with session_scope(tenant_id=tenant) as session:
        assert session.execute(text("SELECT wake_at FROM checkout_payment_notification_bindings")).one() == (None,)
        assert session.scalar(text("SELECT count(*) FROM checkout_payment_notification_events")) == 2
        assert session.scalar(text("SELECT status FROM payments WHERE id=:id"), {"id": operation}) == "pending"

    settings["lookup_unavailable"] = True
    worker._scan_installed(monotonic() + 8, 4)
    assert reads == [(tenant, version, operation)] * 2
    settings.update(status="succeeded", lookup_unavailable=False)
    worker._scan_installed(monotonic() + 8, 4)
    assert reads == [(tenant, version, operation)] * 3
    assert send_body(10) == (204, b"", "no-store")
    worker._scan_installed(monotonic() + 8, 4)
    assert len(reads) == 3 and writes == [(tenant, operation)]
    with session_scope(tenant_id=tenant) as session:
        counts = session.execute(text("""
            SELECT (SELECT count(*) FROM payments WHERE order_id=:order),
                   (SELECT count(*) FROM checkout_adapter_refunds WHERE payment_id=:operation),
                   (SELECT status FROM orders WHERE id=:order)
        """), {"order": order, "operation": operation}).one()
        assert counts == (1, 0, "paid")
    assert _PRIVATE not in caplog.text and headers["X-Fixture-Signature"] not in caplog.text
    assert "notice-external-fixture" not in caplog.text
    assert all(not path.startswith(PATH) for path in client.get("/openapi.json").json()["paths"])
