"""PostgreSQL acceptance of the neutral fiscal document contract."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal
import json
import logging
from threading import Barrier, Event, Lock
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from src.core.api.sale_terms import SaleTermsRepository, ShopSaleSettings
from src.core.db import session_scope
from src.core.services import checkout_adapters as wire, payment_reconciliation
from test_agent_checkout import PREFIX, checkout  # noqa: F401
from test_checkout_adapters_v1 import FRONT, isolated, put, seller  # noqa: F401
from test_checkout_providers import publish
from test_payment_reconciliation import runtime_role  # noqa: F401
from test_saas_order_checkout import ORDERS, storefront  # noqa: F401
from test_sale_terms_acceptance import configured_sale


def test_fiscal_transport_logs_stay_private(caplog):
    from src.core.services import checkout_fiscal

    def adapter_call(_context, _request):
        logging.getLogger("httpx").info("private receipt URL")
        logging.getLogger("httpcore.http11").debug("private receipt headers")
        raise TimeoutError

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(TimeoutError):
            checkout_fiscal.call_adapter(adapter_call, {}, {})
        logging.getLogger("httpx").info("public request outside fiscal dispatch")
    assert "private receipt" not in caplog.text
    assert "public request outside fiscal dispatch" in caplog.text


class FiscalTransport:
    def __init__(self):
        self.lock = Lock()
        self.writes = {}
        self.reads = []
        self.drop = set()
        self.drop_before = set()
        self.start_attempts = []
        self.pending_refunds = set()
        self.failed_registration = set()

    def monetary(self, request, kind, start):
        with self.lock:
            operation = request["operation_id"]
            if start:
                self.start_attempts.append(operation)
                if kind in self.drop_before:
                    self.drop_before.remove(kind)
                    raise TimeoutError
                assert operation not in self.writes
                assert isinstance(request["fiscal"]["email"], str)
                scale = 2 if request["money"]["currency"] == "RUB" else 0
                total = sum(Decimal(line["quantity"]) * Decimal(line["unit_amount"]) for line in request["fiscal"]["lines"])
                assert total.scaleb(scale) == request["money"]["minor_units"]
                self.writes[operation] = kind, deepcopy(request)
                if kind in self.drop:
                    self.drop.remove(kind)
                    raise TimeoutError
            else:
                assert "fiscal" not in request
                self.reads.append((kind, deepcopy(request)))
            if operation not in self.writes:
                return {"status": "unknown", "money": request["money"]}
            doc_id = self.writes[operation][1]["fiscal"]["document_id"]
            if not start:
                assert request["fiscal_document_id"] == doc_id
            marker = "failed" if operation in self.failed_registration else ("pending" if kind == "refund" else "registered")
            return {"status": "pending" if operation in self.pending_refunds else "succeeded",
                    "external_id": f"external-{operation}", "money": request["money"], "receipt_status": marker,
                    "fiscal_document": {"document_id": doc_id, "registration_status": marker, "delivery_status": "unknown"}}

    def settlement(self, request, start):
        with self.lock:
            identity = request["fiscal_document_id"]
            if start:
                assert identity not in self.writes
                assert request["operation_id"] == identity == request["fiscal"]["document_id"]
                self.writes[identity] = "settlement", deepcopy(request)
                if "settlement" in self.drop:
                    self.drop.remove("settlement")
                    raise TimeoutError
            else:
                assert "fiscal" not in request
                self.reads.append(("settlement", deepcopy(request)))
            reference = f"receipt-{identity}"
            known = request.get("fiscal_external_id") == reference
            return {"document_id": identity,
                    "registration_status": "registered" if known else ("pending" if start else "unknown"),
                    "delivery_status": "delivered" if known else "unknown",
                    **({"fiscal_external_id": reference} if start or known else {})}


class FiscalAdapter:
    def __init__(self, identity, transport):
        self.identity = identity
        self.transport = transport

    def manifest(self):
        return {"contract": "checkout-adapter/v1", "kind": "payment", "adapter_id": self.identity,
                "adapter_version": "1.0.0", "title": "Synthetic fiscal profile",
                "capabilities": ["payment.start", "payment.lookup", "payment.minor-units", "payment.refund",
                                 "payment.partial-refund", "payment.receipt", wire.FISCAL_DOCUMENTS, wire.FISCAL_SETTLEMENT,
                                 *([wire.FISCAL_DELIVERY_OBSERVATION] if self.identity == "fixture-fiscal-a" else [])],
                "countries": ["RU"], "currencies": ["RUB"],
                "methods": [{"id": "card", "title": "Test card"}],
                "fields": [{"id": "fiscal", "title": "Fiscal mode", "type": "select", "required": True,
                            "values": ["off", "sale", "prepayment_and_settlement"]}]}

    def check(self, context):
        return "verified"

    def fiscal_policy(self, settings):
        return {"mode": settings["fiscal"]}

    def start_payment(self, context, request):
        return self.transport.monetary(request, "payment", True)

    def lookup_payment(self, context, request):
        return self.transport.monetary(request, "payment", False)

    def start_refund(self, context, request):
        return self.transport.monetary(request, "refund", True)

    def lookup_refund(self, context, request):
        return self.transport.monetary(request, "refund", False)

    def issue_fiscal_document(self, context, request):
        return self.transport.settlement(request, True)

    def lookup_fiscal_document(self, context, request):
        return self.transport.settlement(request, False)


@pytest.fixture
def fiscal_checkout(isolated, monkeypatch):
    context, terms, owners = isolated
    client, tenant, offer, host, foreign, *_ = context
    transport = FiscalTransport()
    identities = ("fixture-fiscal-a", "fixture-fiscal-b")
    installed = wire.entry_points

    def entry_points(group, name):
        if group == "onesell.checkout.payment.v1" and name in identities:
            return [SimpleNamespace(dist=SimpleNamespace(version="1.0.0"),
                                    load=lambda: lambda: FiscalAdapter(name, transport))]
        return installed(group=group, name=name)

    monkeypatch.setattr(wire, "entry_points", entry_points)
    monkeypatch.setenv("CHECKOUT_ADAPTER_FISCAL_V1", "1")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_RECONCILIATION", "1")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_CURRENCY_SCALES", '{"RUB":2}')
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_INSTALLED", ",".join(f"payment:{name}@1.0.0" for name in identities))
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_SHOPS", json.dumps({tenant: [f"payment:{name}" for name in identities]}))
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("UPDATE prices SET currency='RUB' WHERE offer_id=:offer"), {"offer": offer})
    try:
        yield client, tenant, offer, host, foreign, owners, terms, transport
    finally:
        with session_scope(tenant_id=tenant) as session:
            for name in ("checkout_fiscal_documents", "checkout_fiscal_acceptances"):
                session.execute(text(f"DELETE FROM {name} WHERE tenant_id=:tenant"), {"tenant": tenant})


def setup(data, adapter="fixture-fiscal-a", mode="prepayment_and_settlement"):
    client, tenant, _, _, _, owners, *_ = data
    profile_id = str(uuid4())
    profile = {"expected_version": None, "kind": "payment", "adapter_id": adapter, "adapter_version": "1.0.0",
               "country": "RU", "currency": "RUB", "settings": {"fiscal": mode}, "secrets": {}}
    response = client.post(f"{seller(tenant)}/{profile_id}/check", headers=owners[tenant], json=profile)
    assert response.status_code == 200 and response.json()["fiscal_policy"] == {"mode": mode}
    selection = {"profile_id": profile_id, "profile_version": put(client, tenant, owners[tenant], profile_id, profile),
                 "method_id": "card"}
    return selection, profile


def create(data, qty=2, *, buyer=None, shipping=True, terms=None):
    client, _, offer, host, _, _, accepted, _ = data
    request = {"items": [{"offer_id": offer, "qty": qty}], "guest_email": "private-028@example.test",
               "sale_terms_acceptance": {"version": terms or accepted},
               "fulfillment_method": "delivery" if shipping else "pickup"}
    if shipping:
        request["shipping"] = {"address": {"display": "Synthetic address"}, "fee": "0.00"}
    headers = {**host, **(buyer or {})}
    response = client.post(ORDERS, headers=headers, json=request)
    assert response.status_code == 201, response.text
    if buyer is None:
        headers["X-Guest-Order-Session"] = response.headers["X-Guest-Order-Session"]
    return response.json()["id"], headers


def order_fiscal(data, order_id, auth):
    reply = data[0].get(f"{FRONT}/orders/{order_id}/fiscal-documents", headers=auth)
    assert reply.status_code == 200 and reply.headers["Cache-Control"] == "private, no-store", reply.text
    assert "private-028" not in reply.text and "external-" not in reply.text and "receipt-" not in reply.text
    return reply.json()


def fulfill(data, order_id):
    client, tenant, _, _, _, owners, *_ = data
    url = f"/api/v1/seller/shops/{tenant}/orders/{order_id}/fulfillment"
    for status in ("packed", "shipped", "delivered", "delivered"):
        result = client.patch(url, headers=owners[tenant], json={"status": status})
        assert result.status_code == 200, result.text


def scan(tenant, monkeypatch):
    monkeypatch.setattr(payment_reconciliation, "maintenance_tenants", lambda: [tenant])
    monkeypatch.setattr(payment_reconciliation, "_installed_position", ("", {}))
    return payment_reconciliation._scan_installed(monotonic() + 8, 8)


def begin(data, order, auth, selection):
    response = data[0].post(f"{FRONT}/orders/{order}/payment", headers=auth, json=selection)
    assert response.status_code == 200, response.text
    return response.json()


def issue_refund(data, order, key, selection):
    client, tenant, _, _, _, owners, *_ = data
    return client.post(f"{seller(tenant)}/orders/{order}/refunds", headers={**owners[tenant], "Idempotency-Key": key}, json=selection)


def test_prepayment_loss_profile_disable_and_exact_settlement(fiscal_checkout, monkeypatch):
    client, tenant, _, host, foreign, owners, terms, upstream = fiscal_checkout
    selection, profile = setup(fiscal_checkout)
    order, auth = create(fiscal_checkout)
    first = order_fiscal(fiscal_checkout, order, auth)
    assert first["confirmation"]["sale_terms_version"] == terms and first["payment"] is None and first["documents"] == []
    with session_scope(tenant_id=tenant) as session:
        sales = SaleTermsRepository(session, tenant)
        next_terms = configured_sale()
        next_terms["shipping"]["pickup"] = "Updated"
        sales.publish(ShopSaleSettings.model_validate(next_terms), terms)
    upstream.drop.add("payment")
    started = begin(fiscal_checkout, order, auth, selection)
    assert started["status"] == "unknown"
    assert len(upstream.writes) == 1
    updated = put(client, tenant, owners[tenant], selection["profile_id"],
                  {**profile, "expected_version": selection["profile_version"], "settings": {"fiscal": "off"}})
    disabled = client.post(f"{seller(tenant)}/{selection['profile_id']}/disable", headers=owners[tenant],
                           json={"expected_version": updated})
    assert disabled.status_code == 200
    assert scan(tenant, monkeypatch) > 0
    assert begin(fiscal_checkout, order, auth, selection)["status"] == "succeeded"
    paid = order_fiscal(fiscal_checkout, order, auth)
    assert paid["confirmation"]["sale_terms_version"] == terms and paid["payment"]["status"] == "succeeded"
    assert len(upstream.writes) == 1 and len(paid["documents"]) == 1
    assert (paid["documents"][0]["purpose"], paid["documents"][0]["registration_status"],
            paid["documents"][0]["delivery_status"]) == ("prepayment", "registered", "unknown")
    fulfill(fiscal_checkout, order)
    assert scan(tenant, monkeypatch) > 0
    assert scan(tenant, monkeypatch) > 0
    current = order_fiscal(fiscal_checkout, order, auth)
    assert [doc["purpose"] for doc in current["documents"]] == ["prepayment", "settlement"]
    assert current["documents"][1]["delivery_status"] == "delivered"
    assert current["documents"][1]["money"] == paid["payment"]["money"]
    assert len(upstream.writes) == 2
    assert client.get(f"{FRONT}/orders/{order}/fiscal-documents", headers=host).status_code == 401
    assert client.get(f"{FRONT}/orders/{order}/fiscal-documents", headers={**auth, **foreign}).status_code == 404
    assert client.get(f"{FRONT}/orders/{order}/fiscal-documents", headers={**auth, "X-Guest-Order-Session": "A"*43}).status_code == 404
    assert client.get(f"{seller(tenant)}/orders/{order}/fiscal-documents", headers=owners[tenant]).json() == current
    assert client.get(f"{seller(tenant)}/orders/{order}/fiscal-documents", headers=owners[f"other-{tenant}"]).status_code == 403
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT count(*) FROM checkout_adapter_operations WHERE order_id=:order "
                                   "AND request::text LIKE '%private-028%'"), {"order": order}) == 0
        assert session.scalar(text("SELECT count(*) FROM checkout_fiscal_documents WHERE order_id=:order "
                                   "AND COALESCE(encode(recipient,'escape'),'') LIKE '%private-028%'"), {"order": order}) == 0


def test_partial_before_handover_and_refund_leftover_stay_independent(fiscal_checkout, monkeypatch):
    client, tenant, _, _, _, owners, _, upstream = fiscal_checkout
    selection, _ = setup(fiscal_checkout, adapter="fixture-fiscal-b")
    order, auth = create(fiscal_checkout)
    paid = begin(fiscal_checkout, order, auth, selection)
    assert paid["status"] == "succeeded" and paid["money"]["minor_units"] == 28998
    options = client.get(f"{seller(tenant)}/orders/{order}/refunds", headers=owners[tenant]).json()
    item = next(row["line_id"] for row in options["available_lines"] if row["line_id"] != "delivery")
    one = {"full": False, "lines": [{"line_id": item, "quantity": "1"}]}
    shipment = {"full": False, "lines": [{"line_id": "delivery", "minor_units": 250}]}
    upstream.drop.add("refund")
    lost = issue_refund(fiscal_checkout, order, "item-1", one)
    assert lost.status_code == 200 and lost.json()["status"] == "pending", lost.text
    assert scan(tenant, monkeypatch) > 0
    replay = issue_refund(fiscal_checkout, order, "item-1", one)
    assert replay.status_code == 200 and replay.json()["status"] == "succeeded"
    assert replay.json()["refund_id"] == lost.json()["refund_id"]
    assert issue_refund(fiscal_checkout, order, "item-1", shipment).status_code == 409
    delivery = issue_refund(fiscal_checkout, order, "delivery-1", shipment)
    assert delivery.status_code == 200 and delivery.json()["amount"] == "2.50"
    fulfill(fiscal_checkout, order)
    for _ in range(3):
        scan(tenant, monkeypatch)
    current = order_fiscal(fiscal_checkout, order, auth)["documents"]
    settlement = next(doc for doc in current if doc["purpose"] == "settlement")
    assert settlement["money"]["minor_units"] == 26749
    assert settlement["registration_status"] == "registered"
    request = upstream.writes[settlement["document_id"]][1]
    assert [(row["kind"], row["quantity"], row["unit_amount"]) for row in request["fiscal"]["lines"]] == [
        ("item", "1", "19.99"), ("delivery", "1", "247.50"),
    ]
    rest = issue_refund(fiscal_checkout, order, "remainder", {"full": True})
    assert rest.status_code == 200 and rest.json()["amount"] == "267.49", rest.text
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT status FROM orders WHERE id=:id"), {"id": order}) == "refunded"
    final = order_fiscal(fiscal_checkout, order, auth)
    refunds = [doc for doc in final["documents"] if doc["purpose"] == "refund"]
    assert sum(doc["money"]["minor_units"] for doc in refunds) == final["payment"]["money"]["minor_units"]
    assert all(doc["delivery_status"] == "unknown" for doc in refunds)
    assert len(upstream.writes) == 5


def test_legacy_and_changed_accepted_order(fiscal_checkout, monkeypatch):
    client, tenant, _, _, _, _, _, upstream = fiscal_checkout
    selection, _ = setup(fiscal_checkout, mode="sale")
    with monkeypatch.context() as legacy:
        legacy.delenv("CHECKOUT_ADAPTER_FISCAL_V1")
        old, old_auth = create(fiscal_checkout, 1, shipping=False)
    assert order_fiscal(fiscal_checkout, old, old_auth)["documents"] == []
    response = client.post(f"{FRONT}/orders/{old}/payment", headers=old_auth, json=selection)
    assert response.status_code == 503 and response.json()["error"]["code"] == "checkout_fiscal_snapshot_unavailable"
    order, auth = create(fiscal_checkout, 1, shipping=False)
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("UPDATE order_items SET qty=2 WHERE tenant_id=:tenant AND order_id=:id"),
                        {"tenant": tenant, "id": order})
    response = client.post(f"{FRONT}/orders/{order}/payment", headers=auth, json=selection)
    assert response.status_code in {409, 422} and not upstream.writes
    assert order_fiscal(fiscal_checkout, order, auth)["payment"] is None


def test_unknown_payment_started_once_and_fiscal_rls(fiscal_checkout, runtime_role, monkeypatch):
    _, tenant, _, _, _, _, _, upstream = fiscal_checkout
    selection, _ = setup(fiscal_checkout, mode="sale")
    order, auth = create(fiscal_checkout, 1, shipping=False)
    upstream.drop_before.add("payment")
    started = begin(fiscal_checkout, order, auth, selection)
    assert started["status"] == "unknown"
    assert scan(tenant, monkeypatch) > 0
    assert begin(fiscal_checkout, order, auth, selection)["operation_id"] == started["operation_id"]
    assert upstream.start_attempts == [started["operation_id"]] and upstream.writes == {}
    owned = order_fiscal(fiscal_checkout, order, auth)
    assert owned["documents"][0]["reconciliation_required"] is True
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT count(*) FROM checkout_fiscal_documents WHERE order_id=:id"), {"id": order}) == 1
    with session_scope(tenant_id=f"other-{tenant}") as session:
        for table in ("checkout_fiscal_documents", "checkout_fiscal_acceptances"):
            assert session.scalar(text(f"SELECT count(*) FROM {table} WHERE order_id=:id"), {"id": order}) == 0


def test_delivery_lost_and_pending_refund_are_fenced(fiscal_checkout, monkeypatch):
    client, tenant, _, _, _, _, _, upstream = fiscal_checkout
    selection, _ = setup(fiscal_checkout)
    order, auth = create(fiscal_checkout, 1, shipping=False)
    begin(fiscal_checkout, order, auth, selection)
    fulfill(fiscal_checkout, order)
    upstream.drop.add("settlement")
    with ThreadPoolExecutor(max_workers=2) as pool:
        from src.core.services import checkout_fiscal

        doc = next(doc for doc in order_fiscal(fiscal_checkout, order, auth)["documents"] if doc["purpose"] == "settlement")
        gate = Barrier(2)

        def worker():
            gate.wait(timeout=4)
            checkout_fiscal.reconcile_settlement(tenant, doc["document_id"], bind=payment_reconciliation._engine)

        results = [pool.submit(worker) for _ in range(2)]
        for result in results:
            result.result(timeout=12)
    assert sum(kind == "settlement" for kind, _ in upstream.writes.values()) == 1
    scan(tenant, monkeypatch)
    doc = order_fiscal(fiscal_checkout, order, auth)["documents"][-1]
    assert doc["registration_status"] == "unknown" and doc["reconciliation_required"] is True
    assert sum(kind == "settlement" for kind, _ in upstream.writes.values()) == 1

    pending, pending_auth = create(fiscal_checkout, 1, shipping=False)
    begin(fiscal_checkout, pending, pending_auth, selection)
    upstream.drop.add("refund")
    response = issue_refund(fiscal_checkout, pending, "unknown-refund", {"full": True})
    assert response.status_code == 200 and response.json()["status"] == "pending"
    fulfill(fiscal_checkout, pending)
    assert scan(tenant, monkeypatch) > 0
    docs = order_fiscal(fiscal_checkout, pending, pending_auth)["documents"]
    blocked = next(doc for doc in docs if doc["purpose"] == "settlement")
    assert blocked["money"] is None and blocked["reconciliation_required"] is True
    assert blocked["document_id"] not in upstream.writes

    refunded, refunded_auth = create(fiscal_checkout, 1, shipping=False)
    begin(fiscal_checkout, refunded, refunded_auth, selection)
    response = issue_refund(fiscal_checkout, refunded, "full-refund", {"full": True})
    assert response.status_code == 200 and response.json()["status"] == "succeeded"
    owned = order_fiscal(fiscal_checkout, refunded, refunded_auth)
    assert [doc["purpose"] for doc in owned["documents"]] == ["prepayment", "refund"]
    assert owned["documents"][0]["money"] == owned["documents"][1]["money"]


def test_agent_sale_and_background_stops_after_unobservable_delivery(fiscal_checkout, monkeypatch):
    client, tenant, _, host, _, owners, terms, upstream = fiscal_checkout
    selection, _ = setup(fiscal_checkout, adapter="fixture-fiscal-b", mode="sale")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_AGENT_CHOICES", json.dumps({tenant: {"RUB": selection}}))
    buyer = {**host, **owners[tenant]}
    grant = client.post(PREFIX + "/grants", headers=buyer)
    assert grant.status_code == 201, grant.text
    agent = {**host, "Authorization": "Bearer " + grant.json()["agent_token"]}
    chosen = client.post(PREFIX + "/quotes", headers=agent, json={"items": [{"sku": "sku-1", "qty": "1"}]})
    assert chosen.status_code == 201, chosen.text
    path = f"{PREFIX}/quotes/{chosen.json()['id']}"
    confirmed = client.post(path + "/confirm", headers=buyer,
                            json={"sale_terms_acceptance": {"version": terms}})
    assert confirmed.status_code == 200, confirmed.text
    purchase = client.post(path + "/purchase", headers={**agent, "Idempotency-Key": "fiscal-agent"})
    assert purchase.status_code == 200, purchase.text
    order_id = purchase.json()["order_id"]
    docs = order_fiscal(fiscal_checkout, order_id, {**host, **owners[tenant]})
    assert docs["confirmation"]["sale_terms_version"] == terms and docs["payment"]["status"] == "succeeded"
    assert [doc["purpose"] for doc in docs["documents"]] == ["sale"]
    assert docs["documents"][0]["registration_status"] == "registered"
    assert docs["documents"][0]["delivery_status"] == "unknown"
    assert client.get(path + "/purchase", headers=agent).status_code == 200
    from test_storefront_mcp import call

    looked_up = call(client, host["Host"], "get_purchase", {"quote_id": chosen.json()["id"]}, agent)
    assert looked_up["structuredContent"]["payment_id"] == docs["payment"]["operation_id"]
    assert scan(tenant, monkeypatch) == 0
    assert upstream.reads == [] and len(upstream.writes) == 1


@pytest.mark.parametrize("first", ["delivery", "refund"])
def test_fulfillment_refund_race_uses_the_locked_handover(fiscal_checkout, monkeypatch, first):
    from src.core.services import checkout_fiscal

    client, tenant, _, _, _, owners, _, upstream = fiscal_checkout
    selection, _ = setup(fiscal_checkout)
    order, auth = create(fiscal_checkout, 2, shipping=False)
    begin(fiscal_checkout, order, auth, selection)
    item = client.get(f"{seller(tenant)}/orders/{order}/refunds", headers=owners[tenant]).json()["available_lines"][0]
    path = f"/api/v1/seller/shops/{tenant}/orders/{order}/fulfillment"
    for status in ("packed", "shipped"):
        assert client.patch(path, headers=owners[tenant], json={"status": status}).status_code == 200
    entered, finish = Event(), Event()
    if first == "delivery":
        reserve = checkout_fiscal.reserve_settlement

        def reserve_while_locked(*args):
            reserve(*args)
            entered.set()
            assert finish.wait(5)

        monkeypatch.setattr(checkout_fiscal, "reserve_settlement", reserve_while_locked)
    else:
        dispatch = upstream.monetary

        def dispatch_after_reservation(request, kind, start):
            if kind == "refund" and start:
                entered.set()
                assert finish.wait(5)
            return dispatch(request, kind, start)

        monkeypatch.setattr(upstream, "monetary", dispatch_after_reservation)

    def deliver():
        return client.patch(path, headers=owners[tenant], json={"status": "delivered"})

    def refund():
        return issue_refund(fiscal_checkout, order, "race", {
            "full": False, "lines": [{"line_id": item["line_id"], "quantity": "1"}],
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        lead = pool.submit(deliver if first == "delivery" else refund)
        try:
            assert entered.wait(5)
            follow = pool.submit(refund if first == "delivery" else deliver)
            if first == "refund":
                assert follow.result(timeout=5).status_code == 200
        finally:
            finish.set()
        assert lead.result(timeout=5).status_code == follow.result(timeout=5).status_code == 200
    docs = order_fiscal(fiscal_checkout, order, auth)["documents"]
    settlement = next(doc for doc in docs if doc["purpose"] == "settlement")
    if first == "delivery":
        assert settlement["money"]["minor_units"] == 3998
    else:
        assert settlement["money"] is None and settlement["reconciliation_required"] is True
    assert sum(doc["purpose"] == "refund" for doc in docs) == 1
