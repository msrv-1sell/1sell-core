"""Stock imports cannot restore units consumed by a guarded SaaS checkout."""

import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from src.core.app import create_app
from src.core.db import build_database_url, session_scope
from src.core.repositories import offer_batch
from src.core.repositories.agent_stock import AgentStockRepository
from src.core.services import unf_stock_reconciliation as unf
from test_agent_checkout import checkout  # noqa: F401
from test_payment_reconciliation import runtime_role  # noqa: F401
from test_saas_order_checkout import ORDERS, storefront  # noqa: F401

STOCKS = "/api/v1/stocks:batch"


@pytest.fixture
def guarded(storefront, runtime_role, monkeypatch):  # noqa: F811
    client, shop, offer, host, foreign, integration, buyer_token = storefront
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({shop: {"provider": "dev"}}))
    monkeypatch.setenv("UNF_STOCK_GUARD_ENABLED", "1")
    scope = unf.StockScope(shop, uuid4(), offer, "main")
    buyer = {**host, "Authorization": f"Bearer {buyer_token}"}
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE api_keys SET integration_source='1c' WHERE tenant_id=:tenant"), {"tenant": shop})
    initial = client.post(STOCKS, headers={**integration, "Idempotency-Key": "old"}, json=[{
        "offer_id": offer, "warehouse_id": "main", "qty": 4,
    }])
    assert initial.status_code == 200 and initial.json()["succeeded"] == 1
    with session_scope(tenant_id=shop) as session:
        assert unf.enable(session, scope, Decimal(4)).revision == 1
    try:
        yield client, scope, buyer, integration, foreign
    finally:
        engine = create_engine(build_database_url())
        try:
            with engine.begin() as conn:
                args = {"tenant": shop}
                conn.execute(text("DELETE FROM unf_stock_movements WHERE tenant_id=:tenant"), args)
                conn.execute(text("DELETE FROM unf_stock_guards WHERE tenant_id=:tenant"), args)
        finally:
            engine.dispose()


def snapshot(trial, qty, key):
    client, scope, _, integration, _ = trial
    return client.post(STOCKS, headers={**integration, "Idempotency-Key": key}, json=[{
        "offer_id": scope.offer_id, "warehouse_id": scope.warehouse_id, "qty": qty,
    }])


def start_purchase(trial, qty=1, *, extra_offers=()):
    client, scope, buyer, _, _ = trial
    items = [{"offer_id": candidate, "qty": qty} for candidate in (scope.offer_id, *extra_offers)]
    order = client.post(ORDERS, headers=buyer, json={"items": items})
    if order.status_code != 201:
        return order, None
    endpoint = f"{ORDERS}/{order.json()['id']}/checkout/payment"
    payment = client.post(endpoint, headers=buyer)
    assert payment.status_code == 200, payment.text
    return order, payment.json()["payment_id"]


def settle(trial, payment):
    client, _, _, integration, _ = trial
    result = client.post("/api/v1/payments/webhook/dev", headers=integration, json={
        "payment_id": payment, "status": "succeeded",
    })
    assert result.status_code == 200, result.text
    return result


def view(trial):
    _, scope, _, _, _ = trial
    with session_scope(tenant_id=scope.tenant_id) as session:
        return unf.inspect(session, scope)


def test_reflected_sale_does_not_restore_or_subtract_stock_twice(guarded, monkeypatch):
    client, scope, buyer, integration, foreign = guarded
    order, payment = start_purchase(guarded)
    assert order.status_code == 201
    settle(guarded, payment)
    settle(guarded, payment)
    sold = view(guarded)
    movement, = sold.pending
    assert (sold.qty, movement.qty, movement.order_id) == (3, 1, order.json()["id"])
    assert snapshot(guarded, 4, "old").json()["succeeded"] == 1
    replayed = snapshot(guarded, 4, "new")
    assert replayed.status_code == 200
    assert replayed.json()["errors"][0]["code"] == "unf_stock_reconciliation_required"
    assert start_purchase(guarded, 4)[0].status_code == 422

    assert snapshot(guarded, 3, "equal").json()["succeeded"] == 1
    assert view(guarded) == sold
    with session_scope(tenant_id=scope.tenant_id) as session:
        foreign_source = unf.StockScope(scope.tenant_id, uuid4(), scope.offer_id, scope.warehouse_id)
        with pytest.raises(unf.StockReconciliationError, match="unf_stock_scope_not_found"):
            unf.reconcile(session, foreign_source, sold.revision, Decimal(3), frozenset({movement.id}))
        missing_warehouse = unf.StockScope(scope.tenant_id, scope.source_id, scope.offer_id, "another")
        with pytest.raises(unf.StockReconciliationError, match="unf_stock_scope_not_found"):
            unf.reconcile(session, missing_warehouse, sold.revision, Decimal(3), frozenset({movement.id}))
        with pytest.raises(unf.StockReconciliationError, match="unf_stock_movements_mismatch"):
            unf.reconcile(session, scope, sold.revision, Decimal(3), frozenset({uuid4()}))
        with pytest.raises(unf.StockReconciliationError, match="unf_stock_restock_requires_confirmed_balance"):
            unf.reconcile(session, scope, sold.revision, Decimal(4), frozenset({movement.id}))
        with pytest.raises(unf.StockReconciliationError, match="unf_stock_reconciliation_required"):
            unf.disable(session, scope, sold.revision)
    assert view(guarded) == sold

    with session_scope(tenant_id=scope.tenant_id) as session:
        reflected = unf.reconcile(session, scope, sold.revision, Decimal(3), frozenset({movement.id}))
    assert reflected.qty == 3 and not reflected.pending
    assert snapshot(guarded, 4, "late-after-ack").json()["errors"][0]["code"] == "unf_stock_reconciliation_required"
    with session_scope(tenant_id=scope.tenant_id) as session:
        with pytest.raises(unf.StockReconciliationError, match="unf_stock_revision_conflict"):
            unf.reconcile(session, scope, sold.revision, Decimal(4), frozenset())
        replenished = unf.reconcile(session, scope, reflected.revision, Decimal(4), frozenset())
    assert replenished.qty == 4

    unpaid = client.post(ORDERS, headers=buyer, json={"items": [{"offer_id": scope.offer_id, "qty": 1}]})
    assert unpaid.status_code == 201
    assert client.post(f"{ORDERS}/{unpaid.json()['id']}/cancel", headers=buyer).status_code == 200
    assert view(guarded) == replenished
    assert client.post("/api/v1/payments/refunds", headers=integration, json={
        "payment_id": payment, "amount": "19.99",
    }).status_code == 201
    assert view(guarded) == replenished
    assert client.get("/api/v1/catalog/offers", headers=foreign, params={"offer_id": scope.offer_id}).json() == []

    assert snapshot(guarded, 0, "native-zero").json()["succeeded"] == 1
    assert start_purchase(guarded, 1)[0].status_code == 422
    zero = view(guarded)
    assert zero.qty == 0 and not zero.pending
    with session_scope(tenant_id=scope.tenant_id) as session:
        assert not unf.disable(session, scope, zero.revision).active
    monkeypatch.delenv("UNF_STOCK_GUARD_ENABLED")
    assert snapshot(guarded, 4, "stale-after-disable").json()["errors"][0]["code"] == "unf_stock_reconciliation_required"
    with session_scope(tenant_id=scope.tenant_id) as session:
        session.execute(text("UPDATE api_keys SET enabled=false WHERE tenant_id=:tenant"), {"tenant": scope.tenant_id})
    assert snapshot(guarded, 0, "closed-source").status_code == 401


def test_old_enable_does_not_restore_disabled_profile(guarded):
    _, scope, _, _, _ = guarded
    with session_scope(tenant_id=scope.tenant_id) as session:
        first = unf.inspect(session, scope)
        assert unf.enable(session, scope, first.qty) == first
        stopped = unf.disable(session, scope, first.revision)
    with session_scope(tenant_id=scope.tenant_id) as session:
        for revision in (None, first.revision, True):
            with pytest.raises(unf.StockReconciliationError, match="unf_stock_revision_conflict"):
                unf.enable(session, scope, stopped.qty, expected_inactive_revision=revision)
        assert unf.inspect(session, scope) == stopped
        restarted = unf.enable(session, scope, stopped.qty, expected_inactive_revision=stopped.revision)
        assert (restarted.active, restarted.revision) == (True, stopped.revision + 1)
        with pytest.raises(unf.StockReconciliationError, match="unf_stock_revision_conflict"):
            unf.enable(session, scope, stopped.qty, expected_inactive_revision=stopped.revision)
        assert unf.inspect(session, scope) == restarted


@pytest.mark.parametrize("payment_first", [False, True])
def test_stock_batch_racing_payment_preserves_fence(guarded, monkeypatch, payment_first):
    client, scope, buyer, integration, foreign = guarded
    extra_offer = f"alt-{scope.offer_id.removeprefix('offer-')}"
    extra_scope = unf.StockScope(scope.tenant_id, scope.source_id, extra_offer, "main")
    extra_trial = client, extra_scope, buyer, integration, foreign
    assert snapshot(extra_trial, 4, "initial-extra").json()["succeeded"] == 1
    with session_scope(tenant_id=scope.tenant_id) as session:
        session.execute(text("UPDATE prices SET currency='RUB' WHERE offer_id IN (:main, :extra)"),
                        {"main": scope.offer_id, "extra": extra_offer})
        unf.enable(session, extra_scope, Decimal(4))
    order, payment = start_purchase(guarded, extra_offers=(extra_offer,))
    assert order.status_code == 201, order.text
    first_locked, second_started, release = Event(), Event(), Event()
    original_lock = offer_batch.lock_snapshot_batch
    original_settle = AgentStockRepository.settle

    def lock_batch(*args, **kwargs):
        if payment_first:
            second_started.set()
        result = original_lock(*args, **kwargs)
        if not payment_first:
            first_locked.set()
            assert release.wait(10)
        return result

    def settled(self, *args, **kwargs):
        if not payment_first:
            second_started.set()
        result = original_settle(self, *args, **kwargs)
        if payment_first and self.tenant_id == scope.tenant_id:
            first_locked.set()
            assert release.wait(10)
        return result

    def reversed_snapshots():
        offers = sorted((scope.offer_id, extra_offer), reverse=True)
        return batch_client.post(STOCKS, headers={**integration, "Idempotency-Key": "race"}, json=[
            {"offer_id": candidate, "warehouse_id": "main", "qty": 4} for candidate in offers
        ])

    monkeypatch.setattr(offer_batch, "lock_snapshot_batch", lock_batch)
    monkeypatch.setattr(AgentStockRepository, "settle", settled)
    if payment_first:
        first, second = lambda: settle(guarded, payment), reversed_snapshots
    else:
        first, second = reversed_snapshots, lambda: settle(guarded, payment)
    with TestClient(create_app()) as batch_client, ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(first)
        try:
            assert first_locked.wait(10)
            b = pool.submit(second)
            assert second_started.wait(10)
        finally:
            release.set()
        result_a, result_b = a.result(timeout=12), b.result(timeout=12)
    batch = result_b if payment_first else result_a
    assert batch.status_code == 200 and batch.json()["succeeded"] == (0 if payment_first else 2)
    if payment_first:
        assert [(row["index"], row["code"]) for row in batch.json()["errors"]] == [
            (0, "unf_stock_reconciliation_required"), (1, "unf_stock_reconciliation_required"),
        ]
    for trial in (guarded, extra_trial):
        assert view(trial).qty == 3
        movement, = view(trial).pending
        assert (movement.qty, movement.order_id) == (1, order.json()["id"])
        assert snapshot(trial, 4, f"later-{trial[1].offer_id}").json()["succeeded"] == 0


def test_unregistered_profiles_keep_absolute_imports(storefront, runtime_role):
    client, shop, offer, host, foreign, integration, buyer_token = storefront
    scope = unf.StockScope(shop, uuid4(), offer, "main")
    trial = client, scope, {**host, "Authorization": f"Bearer {buyer_token}"}, integration, foreign
    assert snapshot(trial, 4, "unmanaged").json()["succeeded"] == 1
    assert snapshot(trial, 8, "unmanaged-restock").json()["succeeded"] == 1
    with session_scope(tenant_id=shop) as session:
        assert session.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user")).one() == (
            False, False,
        )
        assert session.scalar(text("SELECT qty FROM stocks WHERE offer_id=:offer AND warehouse_id='main'"),
                              {"offer": offer}) == 8
        with pytest.raises(unf.StockReconciliationError, match="unf_stock_guard_disabled"):
            unf.enable(session, scope, Decimal(4))
