"""Independent registration of the full refund receipt, without real API calls."""

import os
from importlib.metadata import version

import pytest
from sqlalchemy import text

from src.core.db import session_scope
from src.core.services import payment_reconciliation
from test_checkout_providers import (
    FISCAL, GUEST_SESSION, ORDERS, REFUNDS, carrier_order, configure_payment, payment_profile, request_quote,
)
from test_checkout_providers import carrier, cdek, checkout, sandbox_payment, storefront  # noqa: F401
from test_payment_reconciliation import runtime_role  # noqa: F401


@pytest.fixture
def paid_carrier(carrier, cdek, sandbox_payment, monkeypatch):  # noqa: F811
    client, shop, offer, host, foreign, integration, _, terms = carrier
    calls, receipts, payments, controls = sandbox_payment
    monkeypatch.setattr(payment_reconciliation, "_sweeps", {})
    monkeypatch.setattr(payment_reconciliation, "_last_tenant", "")
    configure_payment(monkeypatch, {shop: payment_profile("123", {**FISCAL, "delivery_vat_code": 2})})
    quote = request_quote(client, host, offer).json()["quote_id"]
    order = client.post(ORDERS, headers=host, json=carrier_order(offer, quote, terms))
    assert order.status_code == 201
    guest = {**host, GUEST_SESSION: order.headers[GUEST_SESSION]}
    path = f"{ORDERS}/{order.json()['id']}/checkout/payment"
    started = client.post(path, headers=guest).json()
    assert started["amount"] == "1596.00" and len(receipts) == 1
    assert len(receipts[0][1]["receipt"]["items"]) == 2
    payments["sandbox-1"].update(status="succeeded", receipt_registration="succeeded")
    assert client.get(path, headers=guest).json()["payment_status"] == "succeeded"
    return client, shop, started["payment_id"], integration, calls, controls


def request_refund(client, integration, payment_id, amount="1596.00"):
    response = client.post(REFUNDS, headers={**integration, "Idempotency-Key": "fiscal-refund"},
                           json={"payment_id": payment_id, "amount": amount})
    assert response.status_code == 201
    return response.json()


def snapshot(shop, payment_id):
    with session_scope(tenant_id=shop) as session:
        return session.execute(text("""
            SELECT p.status, o.status, payment_receipt.registration_status, r.status, r.payload
            FROM payments p JOIN orders o ON (o.id, o.tenant_id) = (p.order_id, p.tenant_id)
            JOIN yookassa_payment_receipts payment_receipt ON payment_receipt.payment_id = p.id
            JOIN payment_refunds r ON r.payment_id = p.id
            WHERE p.tenant_id=:shop AND p.id=:payment
        """), {"shop": shop, "payment": payment_id}).one()


def supports_registration():
    return (os.getenv("CHECKOUT_TEST_INSTALLED_CONNECTORS") != "1"
            or version("onesell-connector-yookassa") != "0.1.0")


@pytest.mark.parametrize("final,immediate", [("succeeded", True), ("canceled", False)])
def test_receipt_outlives_successful_refund(paid_carrier, runtime_role, final, immediate):  # noqa: F811
    client, shop, payment_id, integration, calls, controls = paid_carrier
    controls["refund_create_override"] = {
        "status": "succeeded" if immediate else "pending", "receipt_registration": "pending",
        "receipt": {"contact": "must-not-persist"}, "other": "must-not-persist",
    }
    refund = request_refund(client, integration, payment_id)
    path = REFUNDS + "/" + refund["id"]
    expected = {"receipt_registration": "pending"} if supports_registration() else {}
    assert refund["payload"] == expected
    assert refund["status"] == ("succeeded" if immediate else "pending")
    calls.clear()
    if not immediate:
        controls.update(refund_status="succeeded", refund_read_override={"receipt_registration": None})
        assert payment_reconciliation.reconcile_once() >= 1
        assert ("GET", "/v3/refunds/sandbox-refund-1") in calls
    assert snapshot(shop, payment_id) == ("refunded", "refunded", "succeeded", "succeeded", expected)
    with session_scope(tenant_id="other-" + shop) as session:
        assert not session.scalar(text("SELECT count(*) FROM payment_refunds WHERE id=:id"), {"id": refund["id"]})
    calls.clear()
    replay = request_refund(client, integration, payment_id)
    assert replay["id"] == refund["id"] and replay["payload"] == expected and not calls
    if not supports_registration():
        assert client.get(path, headers=integration).json()["payload"] == {}
        payment_reconciliation.reconcile_once()
        assert not calls
        return

    controls.update(refund_status="succeeded", refund_timeout=True)
    assert payment_reconciliation.reconcile_once() >= 1
    controls.update(refund_timeout=False, refund_read_override={"receipt_registration": "unrecognized"})
    assert payment_reconciliation.reconcile_once() >= 1
    assert snapshot(shop, payment_id)[-1] == expected
    for changes in ({"status": "pending"}, {"status": "canceled"}, {"id": "wrong-refund"},
                    {"amount": {"value": "1250.50", "currency": "RUB"}}):
        controls["refund_read_override"] = {"receipt_registration": final, **changes}
        assert client.get(path, headers=integration).status_code == 400
        assert snapshot(shop, payment_id) == ("refunded", "refunded", "succeeded", "succeeded", expected)
    controls["refund_read_override"] = {"receipt_registration": final}
    if immediate:
        assert payment_reconciliation.reconcile_once() >= 1
    else:
        assert client.get(path, headers=integration).status_code == 200
    assert ("GET", "/v3/refunds/sandbox-refund-1") in calls
    assert all(method == "GET" for method, _ in calls)
    assert snapshot(shop, payment_id) == (
        "refunded", "refunded", "succeeded", "succeeded", {"receipt_registration": final},
    )
    calls.clear()
    controls["refund_read_override"] = {"receipt_registration": "pending"}
    payment_reconciliation.reconcile_once()
    assert client.get(path, headers=integration).json()["payload"] == {"receipt_registration": final}
    assert request_refund(client, integration, payment_id)["payload"] == {"receipt_registration": final}
    assert not calls


def test_partial_refund_does_not_infer_fiscal_items(paid_carrier):
    client, shop, payment_id, integration, calls, controls = paid_carrier
    controls["refund_create_override"] = {"status": "succeeded", "receipt_registration": "pending"}
    refund = request_refund(client, integration, payment_id, "250.25")
    assert refund["status"] == "succeeded" and refund["payload"] == {}
    assert snapshot(shop, payment_id) == ("succeeded", "paid", "succeeded", "succeeded", {})
    assert calls.count(("POST", "/v3/refunds")) == 1
    calls.clear()
    payment_reconciliation.reconcile_once()
    assert not calls
