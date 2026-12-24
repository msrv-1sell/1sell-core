"""Itemized test refunds use the saved purchase receipt and an independent fiscal status."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from test_checkout_providers import (  # noqa: F401
    GUEST_SESSION,
    ORDERS,
    REFUNDS,
    carrier,
    carrier_order,
    cdek,
    checkout,
    configure_payment,
    payment_profile,
    request_quote,
    sandbox_payment,
    storefront,
)
from test_payment_reconciliation import runtime_role  # noqa: F401
from test_yookassa_refund_receipts import paid_carrier, snapshot  # noqa: F401

from src.core.db import build_database_url, session_scope
from src.core.payments.service import PaymentService
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.services import payment_reconciliation


@pytest.fixture
def fiscal_trial(paid_carrier, runtime_role, monkeypatch):  # noqa: F811
    client, shop, payment_id, integration, calls, controls = paid_carrier
    auth = {}
    with session_scope(tenant_id=shop) as session:
        order_id = session.scalar(text("SELECT order_id FROM payments WHERE id=:id"), {"id": payment_id})
        for actor, role in (("owner", "owner"), ("staff", "staff"), ("outsider", None)):
            marker = uuid4().hex
            user_id = session.scalar(text("""
                INSERT INTO users (email, is_confirmed) VALUES (:email, true) RETURNING id
            """), {"email": f"{marker}@example.test"})
            if role:
                session.execute(text("""
                    INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:shop, :user, :role)
                """), {"shop": shop, "user": user_id, "role": role})
            AccessTokensRepository(session).create(user_id, marker, datetime.now(UTC) + timedelta(hours=1))
            auth[actor] = {"Authorization": f"Bearer {marker}"}
    path = f"/internal/v1/seller/shops/{shop}/orders/{order_id}/fiscal-refunds"
    monkeypatch.setenv("YOOKASSA_TEST_ITEMIZED_REFUNDS_ENABLED", "1")
    controls.update(itemized=True, refund_create_override={"status": "succeeded", "receipt_registration": "pending"})
    calls.clear()
    try:
        yield client, shop, payment_id, integration, calls, controls, auth, path
    finally:
        # Use the test database owner outside the runtime-role fixture.
        engine = create_engine(build_database_url())
        try:
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM yookassa_refund_receipts WHERE tenant_id=:shop"), {"shop": shop})
        finally:
            engine.dispose()


def supports_items():
    return (os.getenv("CHECKOUT_TEST_INSTALLED_CONNECTORS") != "1"
            or version("onesell-connector-yookassa") not in {"0.1.0", "0.2.0", "0.2.1"})


def request_refund(trial, line_id, key, *, quantity="1", who="owner", payment_id=None):
    client, _, actual, _, _, _, auth, path = trial
    return client.post(path, headers={**auth[who], "Idempotency-Key": key}, json={
        "payment_id": payment_id or actual, "lines": [{"line_id": line_id, "quantity": quantity}],
    })


def test_itemized_refunds_use_saved_receipt_and_read_only_reconciliation(fiscal_trial):
    client, shop, payment, integration, calls, controls, auth, path = fiscal_trial
    options = client.get(path, headers=auth["owner"])
    assert options.status_code == 200 and options.headers["Cache-Control"] == "private, no-store"
    assert options.json()["refunds"] == []
    assert [(line["kind"], line["unit_amount"]) for line in options.json()["lines"]] == [
        ("item", "1250.50"), ("delivery", "345.50"),
    ]
    assert "customer" not in options.text and not calls
    assert client.get(path, headers=auth["staff"]).status_code == 403
    assert client.get(path, headers=auth["outsider"]).status_code == 404
    assert request_refund(fiscal_trial, "receipt-0", "staff", who="staff").status_code == 403
    assert request_refund(fiscal_trial, "receipt-0", "foreign", payment_id="foreign-payment").status_code == 404
    old_path = client.post(REFUNDS, headers={**integration, "Idempotency-Key": "old-amount"}, json={
        "payment_id": payment, "amount": "1250.50",
    })
    assert old_path.status_code == 409
    envelope = old_path.json()
    assert set(envelope) == {"error"}
    assert set(envelope["error"]) == {"code", "message", "trace_id"}
    assert envelope["error"]["code"] == "fiscal_refund_lines_required"
    assert all(isinstance(value, str) for value in envelope["error"].values())
    if not supports_items():
        assert options.json()["block_reason"] == "fiscal_refund_provider_unavailable"
        assert request_refund(fiscal_trial, "receipt-0", "unsupported").status_code == 503
        assert not calls
        full = client.post(REFUNDS, headers={**integration, "Idempotency-Key": "full"}, json={
            "payment_id": payment, "amount": "1596.00",
        })
        assert full.status_code == 201 and full.json()["status"] == "succeeded"
        sent, _ = next(iter(controls["refund_transfers"].values()))
        assert sent["receipt"] is None
        return

    assert options.json()["can_create"] is True
    assert request_refund(fiscal_trial, "receipt-0", "fraction", quantity="0.001").status_code == 409
    assert request_refund(fiscal_trial, "receipt-1", "fraction", quantity="0.5").status_code == 409
    assert not calls
    first = request_refund(fiscal_trial, "receipt-0", "product")
    assert first.status_code == 201, first.text
    first = first.json()
    assert first["amount"] == "1250.50" and first["status"] == "succeeded"
    assert first["receipt_registration"] == "pending" and "customer" not in first
    assert snapshot(shop, payment)[:2] == ("succeeded", "paid")
    assert request_refund(fiscal_trial, "receipt-0", "product", quantity="1.000").json() == first
    assert request_refund(fiscal_trial, "receipt-1", "product").status_code == 409
    assert request_refund(fiscal_trial, "receipt-0", "second-product").status_code == 409

    controls["refund_create_override"]["receipt_registration"] = None
    second_response = request_refund(fiscal_trial, "receipt-1", "delivery")
    assert second_response.status_code == 201, second_response.text
    second = second_response.json()
    assert second["amount"] == "345.50" and second["receipt_registration"] is None
    transfers = list(controls["refund_transfers"].values())
    assert len(transfers) == 2
    for (wire, _), amount, subject in zip(transfers, ["1250.50", "345.50"], ["commodity", "service"], strict=True):
        assert wire["amount"] == {"value": amount, "currency": "RUB"}
        item, = wire["receipt"]["items"]
        assert item["payment_subject"] == subject and item["amount"] == wire["amount"] and item["quantity"] == 1

    calls.clear()
    local = client.get(path, headers=auth["owner"]).json()
    assert len(local["refunds"]) == 2 and not calls
    controls.update(refund_status="succeeded", per_refund_read={
        transfers[0][1]: {"receipt_registration": "succeeded"},
        transfers[1][1]: {"receipt_registration": "canceled"},
    })
    assert payment_reconciliation.reconcile_once() >= 2
    checked = client.get(path, headers=auth["owner"]).json()
    assert {row["id"]: row["receipt_registration"] for row in checked["refunds"]} == {
        first["id"]: "succeeded", second["id"]: "canceled",
    }
    assert calls and all(method == "GET" for method, _ in calls)
    with session_scope(tenant_id=shop) as session:
        assert session.execute(text("SELECT status FROM payments WHERE id=:id"), {"id": payment}).scalar() == "refunded"
    with session_scope(tenant_id="wrong-shop") as session:
        assert session.scalar(text("SELECT count(*) FROM yookassa_refund_receipts")) == 0
    with session_scope(tenant_id=shop) as session:
        # Ordinary runtime cannot change an issued snapshot, even for its own tenant.
        assert session.execute(text(
            "UPDATE yookassa_refund_receipts SET lines='[]' WHERE refund_id=:id"
        ), {"id": first["id"]}).rowcount == 0
        assert session.execute(text(
            "DELETE FROM yookassa_refund_receipts WHERE refund_id=:id"
        ), {"id": first["id"]}).rowcount == 0


def test_lost_response_and_concurrent_duplicate_keep_one_reservation(fiscal_trial):
    if not supports_items():
        return
    client, shop, _, _, calls, controls, auth, path = fiscal_trial
    controls["lose_refund_response"] = True
    first = request_refund(fiscal_trial, "receipt-0", "lost")
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "pending"
    assert len(controls["refund_transfers"]) == 1
    assert request_refund(fiscal_trial, "receipt-0", "another").status_code == 409
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = [future.result(timeout=15) for future in (
            pool.submit(request_refund, fiscal_trial, "receipt-0", "lost"),
            pool.submit(request_refund, fiscal_trial, "receipt-0", "lost"),
        )]
    assert a.status_code == b.status_code == 201
    assert a.json() == b.json() and a.json()["id"] == first.json()["id"]
    assert a.json()["status"] == "succeeded" and len(controls["refund_transfers"]) == 1
    controls["lose_refund_response"] = True
    expired = request_refund(fiscal_trial, "receipt-1", "unknown-expired")
    assert expired.status_code == 202
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE payment_refunds SET retry_deadline=now() - interval '1 second' WHERE id=:id"),
                        {"id": expired.json()["id"]})
    calls.clear()
    retry = request_refund(fiscal_trial, "receipt-1", "unknown-expired")
    assert retry.status_code == 202 and retry.json() == expired.json()
    assert not calls and len(controls["refund_transfers"]) == 2
    calls.clear()
    with session_scope(tenant_id=shop) as session:
        session.execute(text("DELETE FROM seller_memberships WHERE tenant_id=:shop AND role='owner'"),
                        {"shop": shop})
    assert client.get(path, headers=auth["owner"]).status_code == 404
    assert request_refund(fiscal_trial, "receipt-0", "lost").status_code == 404
    assert not calls


def test_owner_changes_at_the_reservation_boundary(fiscal_trial, monkeypatch):
    if not supports_items():
        return
    client, shop, _, _, calls, _, auth, path = fiscal_trial
    original = PaymentService._reserve_test_refund

    def transfer_then_recheck(service, *args, recheck, **kwargs):
        def recheck_after_transfer():
            with session_scope(tenant_id=shop) as session:
                session.execute(text("DELETE FROM seller_memberships WHERE tenant_id=:shop AND role='owner'"),
                                {"shop": shop})
                session.execute(text("UPDATE seller_memberships SET role='owner' WHERE tenant_id=:shop AND role='staff'"),
                                {"shop": shop})
            recheck()
        return original(service, *args, recheck=recheck_after_transfer, **kwargs)

    monkeypatch.setattr(PaymentService, "_reserve_test_refund", transfer_then_recheck)
    assert request_refund(fiscal_trial, "receipt-0", "handover").status_code == 404
    assert not calls
    result = request_refund(fiscal_trial, "receipt-0", "handover", who="staff")
    assert result.status_code == 409 and result.json()["error"]["code"] == "fiscal_refund_owner_changed"
    assert request_refund(fiscal_trial, "receipt-0", "another-key", who="staff").status_code == 409
    state = client.get(path, headers=auth["staff"]).json()
    assert [row["status"] for row in state["refunds"]] == ["created"]
    assert not calls


@pytest.mark.parametrize("recorded_mode", [False, True])
def test_amount_only_requires_proven_non_fiscal_mode(carrier, cdek, sandbox_payment, monkeypatch, recorded_mode):  # noqa: F811
    client, shop, offer, host, _, integration, _, terms = carrier
    calls, receipts, payments, _ = sandbox_payment
    configure_payment(monkeypatch, {shop: payment_profile("123", None)})
    monkeypatch.setenv("YOOKASSA_TEST_ITEMIZED_REFUNDS_ENABLED", "1" if recorded_mode else "0")
    quote = request_quote(client, host, offer).json()["quote_id"]
    response = client.post(ORDERS, headers=host, json=carrier_order(offer, quote, terms))
    assert response.status_code == 201
    order_id = response.json()["id"]
    guest = {**host, GUEST_SESSION: response.headers[GUEST_SESSION]}
    payment_path = f"{ORDERS}/{order_id}/checkout/payment"
    started = client.post(payment_path, headers=guest).json()
    assert started["amount"] == "1596.00" and "receipt" not in receipts[0][1]
    payments["sandbox-1"].update(status="succeeded", receipt_registration=None)
    assert client.get(payment_path, headers=guest).json()["payment_status"] == "succeeded"
    monkeypatch.setenv("YOOKASSA_TEST_ITEMIZED_REFUNDS_ENABLED", "1")
    calls.clear()
    result = client.post(REFUNDS, headers={**integration, "Idempotency-Key": "old-amount"}, json={
        "payment_id": started["payment_id"], "amount": "1250.50",
    })
    if recorded_mode:
        assert result.status_code == 201 and ("POST", "/v3/refunds") in calls
    else:
        assert result.status_code == 409 and result.json()["error"]["code"] == "fiscal_refund_snapshot_unavailable"
        assert not calls
