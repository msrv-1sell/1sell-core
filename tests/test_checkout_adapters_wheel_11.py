"""Offline PostgreSQL acceptance of installed checkout-adapter/v1 wheels."""

from importlib.metadata import entry_points
from uuid import uuid4

import json
import os
import pytest
from sqlalchemy import text

from src.core.db import session_scope
from src.core.services import checkout_adapter_storage, payment_reconciliation

from test_checkout_adapters_v1 import FRONT, isolated, put, seller  # noqa: F401
from test_saas_order_checkout import ORDERS, storefront  # noqa: F401
from test_agent_checkout import PREFIX, checkout  # noqa: F401


@pytest.fixture
def wheels11(isolated, monkeypatch):  # noqa: F811
    version = os.getenv("CHECKOUT_REHEARSAL_ADAPTER_VERSION", "1.1.0")
    for kind, name in (("payment", "fixture-pay"), ("shipping", "fixture-ship")):
        installed = [ep for ep in entry_points(group=f"onesell.checkout.{kind}.v1", name=name)
                     if ep.dist.version == version]
        if not installed:
            pytest.skip("requires separately installed Hub fixture wheels 1.1.0")
        assert len(installed) == 1
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_INSTALLED", f"payment:fixture-pay@{version},shipping:fixture-ship@{version}")
    return isolated


def setup_profile(client, tenant, owner, kind, *, currency="EUR", outcome="lost-once",
                  ident=None, expected_version=None, adapter_version=None, account=None):
    ident = ident or str(uuid4())
    adapter_version = adapter_version or os.getenv("CHECKOUT_REHEARSAL_ADAPTER_VERSION", "1.1.0")
    name = f"fixture-{'pay' if kind == 'payment' else 'ship'}"
    pin, = [ep for ep in entry_points(group=f"onesell.checkout.{kind}.v1", name=name)
            if ep.dist.version == adapter_version]
    fields = pin.load()().manifest()["fields"]
    secrets = {"credential": "fixture-only"} if any(field["id"] == "credential" for field in fields) else {}
    settings = {"account": account or "fixture-payment"} if kind == "payment" else {"depot": account or "fixture-depot"}
    version = put(client, tenant, owner, ident, {
        "expected_version": expected_version, "kind": kind, "adapter_id": name,
        "adapter_version": adapter_version, "country": "DE", "currency": currency,
        "settings": {**settings, "outcome": outcome}, "secrets": secrets,
    })
    return {"profile_id": ident, "profile_version": version, "method_id": "card" if kind == "payment" else "collect"}


def test_real_wheels_two_shipments_three_refunds_and_one_erp_order(wheels11, monkeypatch):
    provider_db = os.getenv("CHECKOUT_REHEARSAL_PROVIDER_DB")
    if provider_db:
        from importlib.util import module_from_spec, spec_from_file_location
        provider_spec = spec_from_file_location("ext027_authority", "/var/tmp/onesell-qa-027.xm6NuuXM/server.py")
        authority = module_from_spec(provider_spec)
        provider_spec.loader.exec_module(authority)

        def settle_refund(context, request, status, receipt):
            authority.control(provider_db, request["operation_id"], status, receipt)
    else:
        from onesell_fixture_pay.commerce import simulate_refund_result as settle_refund

    (client, tenant, primary, host, foreign, integration, _), terms, owners = wheels11
    secondary = primary.replace("offer-", "alt-", 1)
    # Force A's ID to compare earlier than B while B still has to enter the large box first.
    sku_a, sku_b = secondary, primary
    owner = owners[tenant]
    with session_scope(tenant_id=tenant) as session:
        for offer, price in ((sku_a, 9), (sku_b, 8)):
            session.execute(text("UPDATE prices SET currency='EUR',amount=:price WHERE offer_id=:offer"),
                            {"offer": offer, "price": price})
    logistics = seller(tenant) + "/logistics"
    for offer, size in ((sku_a, (140, 100, 50, 400)), (sku_b, (180, 120, 70, 650))):
        assert client.put(f"{logistics}/offers/{offer}", headers=owner,
                          json=dict(zip(("length_mm", "width_mm", "height_mm", "weight_g"), size))).status_code == 200
    product_path = f"/api/v1/seller/shops/{tenant}/catalog/detail"
    query = {"external_id": primary.removeprefix("offer-")}
    reloaded = client.get(product_path, headers=owner, params=query)
    assert reloaded.status_code == 200 and {row["logistics"]["weight_g"] for row in reloaded.json()["variants"]} == {400, 650}
    assert client.get(product_path, headers=owners[f"other-{tenant}"], params=query).status_code == 403
    packaging = client.get(logistics + "/packaging", headers=owner).json()
    boxes = []
    for dims, gross in (((200, 150, 100), 650), ((400, 300, 200), 1300)):
        size = dict(zip(("length_mm", "width_mm", "height_mm"), dims))
        boxes.append({"inner": size, "outer": size, "tare_g": 250, "max_gross_g": gross})
    updated = client.put(logistics + "/packaging", headers=owner, json={
        "expected_version": packaging["version"], "origin": "Hamburg", "warehouse_id": "main", "boxes": boxes,
    })
    assert updated.status_code == 200, updated.text
    ship = setup_profile(client, tenant, owner, "shipping")
    pay = setup_profile(client, tenant, owner, "payment")
    items = [{"offer_id": sku_a, "qty": 2}, {"offer_id": sku_b, "qty": 1}]
    estimate = client.post(FRONT + "/shipping/quotes", headers=host, json={
        **ship, "items": items, "destination": {"locality": "Berlin", "address": "Fixture street 1"},
    })
    assert estimate.status_code == 200, estimate.text
    quote = estimate.json()
    courier = client.post(FRONT + "/shipping/quotes", headers=host, json={
        **ship, "method_id": "door", "items": items, "destination": {"locality": "Berlin", "address": "Fixture street 1"},
    })
    assert courier.status_code == 200 and courier.json()["money"]["minor_units"] == 1050, courier.text
    assert courier.json()["points"] == [] and courier.json()["delivery_mode"] == "door"
    assert quote["money"] == {"currency": "EUR", "minor_units": 950, "scale": 2}
    assert quote["eta"] == {"min_days": 2, "max_days": 3}
    assert quote["points"][0]["address"] == "Fixture street 1"
    assert [row["gross_weight_g"] for row in quote["parcels"]] == [1300, 650]
    assert [row["chargeable_g"] for row in quote["masses"]] == [4800, 650]
    assert quote["parcels"][0]["contents"] == {sku_a: 1, sku_b: 1}
    place_body = {"items": items, "fulfillment_method": "carrier", "shipping_quote_id": quote["quote_id"],
                  "pickup_point_code": "P1", "recipient_name": "Fixture", "recipient_phone": "+491234567890",
                  "guest_email": "fixture@example.test", "sale_terms_acceptance": {"version": terms}}
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("UPDATE prices SET amount=10 WHERE offer_id=:offer"), {"offer": sku_a})
    stale = client.post(ORDERS, headers=host, json=place_body)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "checkout_shipping_quote_price_changed", stale.text
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT count(*) FROM orders WHERE tenant_id=:tenant"), {"tenant": tenant}) == 0
        assert session.scalar(text("SELECT count(*) FROM agent_stock_reservations WHERE tenant_id=:tenant"), {"tenant": tenant}) == 0
        session.execute(text("UPDATE prices SET amount=9 WHERE offer_id=:offer"), {"offer": sku_a})
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("UPDATE checkout_adapter_quotes SET expires_at=clock_timestamp()-interval '1 second' "
                             "WHERE tenant_id=:tenant AND id=:id"),
                        {"tenant":tenant,"id":courier.json()["quote_id"].removeprefix("v1a_")})
    expired = client.post(ORDERS, headers=host, json={**place_body, "shipping_quote_id":courier.json()["quote_id"],
                          "pickup_point_code":None,"recipient_address":"Fixture street 1"})
    assert expired.status_code == 409 and expired.json()["error"]["code"] == "shipping_quote_invalid"
    bought = client.post(ORDERS, headers=host, json=place_body)
    assert bought.status_code == 201 and bought.json()["total"] == 35.5, bought.text
    order = bought.json()["id"]
    guest = {**host, "X-Guest-Order-Session": bought.headers["X-Guest-Order-Session"]}
    from test_checkout_providers import publish
    from test_sale_terms_acceptance import configured_sale

    replacement = configured_sale()
    replacement["shipping"]["pickup"] = "Replacement terms"
    current_terms = publish(tenant, replacement, expected=terms)
    assert current_terms != terms
    summary_url = f"{FRONT}/orders/{order}/summary"
    summary = client.get(summary_url, headers=guest)
    assert summary.json()["can_start_payment"] and summary.json()["money"] == quote["total_money"]
    assert summary.headers["X-Sale-Terms-Version"] == terms and summary.headers["Cache-Control"] == "private, no-store"
    denied = client.get(summary_url, headers={**guest, **foreign})
    assert denied.status_code == 404 and "X-Sale-Terms-Version" not in denied.headers
    payment_url = f"{FRONT}/orders/{order}/payment"
    wrong = {**summary.json()["money"], "minor_units": 1200}
    assert client.post(payment_url, headers=guest, json={**pay, "expected_money": wrong}).status_code == 409
    first = client.post(payment_url, headers=guest, json={**pay, "expected_money": summary.json()["money"]})
    assert first.status_code == 200 and first.json()["status"] == "unknown", first.text
    with session_scope(tenant_id=tenant) as session:
        row = checkout_adapter_storage.operation(session, tenant, "payment", order)
        profile = checkout_adapter_storage.profiles(session, tenant, row["profile_id"], row["profile_version"])
        context = checkout_adapter_storage.context(profile)
        assert row["result"] == {"dispatch_state": "in_flight"}
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_RECONCILIATION", "1")
    assert payment_reconciliation.reconcile_once() >= 1
    paid = client.get(payment_url, headers=guest)
    assert paid.json()["status"] == "succeeded" and paid.json()["money"]["minor_units"] == 3550, paid.text
    assert paid.headers["X-Sale-Terms-Version"] == terms and paid.headers["Cache-Control"] == "private, no-store"
    denied = client.get(payment_url, headers={**guest, **foreign})
    assert denied.status_code == 404 and "X-Sale-Terms-Version" not in denied.headers
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("UPDATE checkout_adapter_quotes SET expires_at=clock_timestamp()-interval '1 second' "
                             "WHERE tenant_id=:tenant AND order_id=:order"), {"tenant":tenant,"order":order})
    assert client.post(f"{seller(tenant)}/{ship['profile_id']}/disable", headers=owner,
                       json={"expected_version":ship["profile_version"]}).status_code == 200
    seller_detail = f"/api/v1/seller/shops/{tenant}/orders/detail"
    staged = client.get(seller_detail, headers=owner, params={"order_id":order}).json()["shipping"]
    assert [parcel["gross_g"] for parcel in staged["parcels"]] == [1300, 650]
    assert [parcel["chargeable_weight_g"] for parcel in staged["parcels"]] == [4800, 650]
    assert staged["parcels"][0]["outer_mm"] == {"length":400,"width":300,"height":200}
    assert [shipment["actions"] for shipment in staged["shipments"]] == [["create"],["create"]]
    base = f"{seller(tenant)}/orders/{order}"
    for i, parcel in enumerate(quote["parcels"]):
        path = f"{base}/shipments/dispatch-{i}"
        payload = {"parcel_ids": [parcel["id"]]}
        first = client.post(path, headers=owner, json=payload)
        assert first.status_code == 200 and first.json()["status"] == "unknown", first.text
        second = client.post(path, headers=owner, json=payload)
        assert second.json()["operation_id"] == first.json()["operation_id"] and second.json()["status"] == "created", second.text
        assert client.get(path + "/label", headers=owner).content.startswith(b"%PDF-")
    assert client.post(base + "/shipments/reused", headers=owner, json={"parcel_ids": ["parcel-1"]}).status_code == 409
    assert len(client.get(f"{FRONT}/orders/{order}/shipments", headers=guest).json()["shipments"]) == 2
    assert client.get(f"{FRONT}/orders/{order}/shipments", headers={**guest, **foreign}).status_code == 404
    dispatched = client.get(seller_detail, headers=owner, params={"order_id": order}).json()["shipping"]
    assert dispatched["pickup_point_code"] == "P1" and dispatched["parcels"] == staged["parcels"]

    monkeypatch.setenv("INTEGRATION_ORDERS_CURSOR_SECRET", "synthetic-scope-27-cursor-secret-value")
    erp_url = "/api/v1/integrations/orders"
    erp = client.get(erp_url, headers=integration)
    assert erp.status_code == 200 and len(erp.json()["orders"]) == 1, erp.text
    recorded = erp.json()["orders"][0]
    assert (recorded["id"], recorded["status"], recorded["total"], recorded["shipping_fee"]) == (
        order, "paid", "35.50", "9.50")
    assert len(recorded["items"]) == 2

    url = base + "/refunds"
    lines = {line["minor_units"]: line["line_id"] for line in client.get(url, headers=owner).json()["available_lines"]}
    allocations = (({"lines": [{"line_id": lines[1800], "quantity": "1"}, {"line_id": "delivery", "minor_units": 250}]}, 1150),
                   ({"lines": [{"line_id": lines[800], "quantity": "1"}, {"line_id": "delivery", "minor_units": 200}]}, 1000),
                   ({"full": True}, 1400))
    for index, (payload, amount) in enumerate(allocations):
        headers = {**owner, "Idempotency-Key": f"minor-refund-{index}"}
        first = client.post(url, headers=headers, json=payload)
        assert first.status_code == 200 and first.json()["money"]["minor_units"] == amount, first.text
        expected = first.json()["refund_id"]
        receipt_result = ("registered", "pending", "failed")[index]
        receipt_state = ("succeeded", "pending", "cancelled")[index]
        settle_refund(context, {"operation_id": expected}, "succeeded", receipt_result)
        final = client.post(url, headers=headers, json=payload)
        assert (final.json()["refund_id"], final.json()["status"], final.json()["receipt_status"]) == (
            expected, "succeeded", receipt_state), final.text
    buyer_refunds = client.get(payment_url, headers=guest).json()["refunds"]
    assert [row["money"]["minor_units"] for row in buyer_refunds] == [1150, 1000, 1400]
    assert [row["receipt_status"] for row in buyer_refunds] == ["succeeded", "pending", "cancelled"]
    assert all(set(row) == {"refund_id", "money", "status", "receipt_status"} for row in buyer_refunds)

    with session_scope(tenant_id=tenant) as session:
        status, version = session.execute(text("SELECT status,updated_at FROM orders WHERE id=:id"), {"id": order}).one()
        assert status == "refunded"
    delta = client.get(erp_url, headers=integration, params={"updated_since": erp.json()["watermark"]})
    assert delta.status_code == 200 and len(delta.json()["orders"]) == 1, delta.text
    assert (delta.json()["orders"][0]["id"], delta.json()["orders"][0]["status"]) == (order, "refunded")
    final_replay = client.post(url, headers={**owner, "Idempotency-Key": "minor-refund-2"}, json={"full": True})
    assert final_replay.json()["status"] == "succeeded"
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT updated_at FROM orders WHERE id=:id"), {"id": order}) == version
    assert len(client.get(f"{FRONT}/orders/{order}/shipments", headers=guest).json()["shipments"]) == 2
    shipment = base + "/shipments/dispatch-1"
    denied = client.post(shipment + "/cancel", headers=owners[f"other-{tenant}"])
    assert denied.status_code == 403
    for _ in range(2):
        cancelled = client.post(shipment + "/cancel", headers=owner)
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled", cancelled.text
    assert client.get(shipment + "/label", headers=owner).status_code == 409



def test_agent_pins_wheel_and_keeps_jpy_minor_units(wheels11, monkeypatch):
    (client, tenant, offer, host, foreign, _, buyer_token), terms, owners = wheels11
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("UPDATE prices SET currency='JPY', amount=1200 WHERE offer_id=:offer"), {"offer": offer})
    payment = setup_profile(client, tenant, owners[tenant], "payment", currency="JPY")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_AGENT_CHOICES", json.dumps({tenant: {"JPY": payment}}))
    buyer = {**host, "Authorization": f"Bearer {buyer_token}"}
    response = client.post(PREFIX + "/grants", headers=buyer)
    assert response.status_code == 201, response.text
    agent = {**host, "Authorization": "Bearer " + response.json()["agent_token"]}
    quote = client.post(PREFIX + "/quotes", headers=agent, json={"items": [{"offer_id": offer, "qty": "1"}]})
    assert quote.status_code == 201, quote.text
    url = f"{PREFIX}/quotes/{quote.json()['id']}"
    confirmed = client.post(url + "/confirm", headers=buyer, json={"sale_terms_acceptance": {"version": terms}})
    assert confirmed.status_code == 200, confirmed.text
    from test_storefront_mcp import call
    buy = call(client, host["Host"], "purchase_quote", {"quote_id": quote.json()["id"]}, agent)["structuredContent"]
    assert buy["payment_status"] == "pending", buy
    own = client.get(url + "/purchase", headers=buyer)
    assert own.status_code == 200 and own.json()["payment_status"] == "succeeded", own.text
    follow = call(client, host["Host"], "get_purchase", {"quote_id": quote.json()["id"]}, agent)["structuredContent"]
    assert follow["payment_status"] == "succeeded" and follow["payment_id"] == buy["payment_id"]
    assert "pickup_address" not in follow
    assert client.get(url + "/purchase", headers={**buyer, **foreign}).status_code == 404
    with session_scope(tenant_id=tenant) as session:
        row = checkout_adapter_storage.operation(session, tenant, "payment", buy["order_id"])
        assert str(row["id"]) == buy["payment_id"]
        assert row["request"]["money"] == {"minor_units": 1200, "currency": "JPY"}
        assert row["request"]["currency_scale"] == 0


def test_claim_before_network_is_only_reconciled(wheels11, monkeypatch):
    from src.core.services import checkout_adapter_flow
    (client, tenant, offer, host, _, _, _), terms, owners = wheels11
    method = setup_profile(client, tenant, owners[tenant], "payment")
    placed = client.post(ORDERS, headers=host, json={"items": [{"offer_id": offer, "qty": 1}],
                         "fulfillment_method": "pickup", "guest_email": "fixture@example.test",
                         "sale_terms_acceptance": {"version": terms}})
    assert placed.status_code == 201, placed.text
    order = placed.json()["id"]
    guest = {**host, "X-Guest-Order-Session": placed.headers["X-Guest-Order-Session"]}
    url = f"{FRONT}/orders/{order}/payment"
    claim = checkout_adapter_flow._claim_dispatch

    def stop_after_claim(row):
        assert claim(row)
        raise ConnectionError("synthetic process failure before transport")

    with monkeypatch.context() as fault:
        fault.setattr(checkout_adapter_flow, "_claim_dispatch", stop_after_claim)
        with pytest.raises(ConnectionError, match="before transport"):
            client.post(url, headers=guest, json=method)

    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_RECONCILIATION", "1")
    assert payment_reconciliation.reconcile_once() >= 1
    replay = client.post(url, headers=guest, json=method)
    assert replay.status_code == 200 and replay.json()["dispatch_state"] == "reconciliation_required", replay.text
    with session_scope(tenant_id=tenant) as session:
        assert session.execute(text("SELECT state,dispatch_started FROM agent_stock_reservations WHERE order_id=:order"),
                               {"order": order}).one() == ("held", True)
    if provider_db := os.getenv("CHECKOUT_REHEARSAL_PROVIDER_DB"):
        import sqlite3
        with sqlite3.connect(provider_db) as authority:
            calls = authority.execute("SELECT method FROM events WHERE operation=?", (replay.json()["operation_id"],)).fetchall()
        assert calls and {name for name, in calls} == {"lookup_payment"}


@pytest.mark.skipif(os.getenv("CHECKOUT_REHEARSAL_PROVIDER_DB") is None, reason="requires loopback fixture authority")
def test_rotated_wheel_and_independent_worker_resolve_old_provider_operation(wheels11, monkeypatch):
    from subprocess import run
    from sys import executable
    import sqlite3

    if not any(ep.dist.version == "1.3.0" for ep in entry_points(group="onesell.checkout.payment.v1", name="fixture-pay")):
        pytest.skip("requires coinstalled fixture wheel 1.3.0")
    (client, tenant, offer, host, _, _, _), terms, owners = wheels11
    policy = "payment:fixture-pay@1.2.0,payment:fixture-pay@1.3.0,shipping:fixture-ship@1.2.0,shipping:fixture-ship@1.3.0"
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_INSTALLED", policy)
    old = setup_profile(client, tenant, owners[tenant], "payment", adapter_version="1.2.0", account="fixture-old")

    def checkout_guest(method):
        created = client.post(ORDERS, headers=host, json={"items": [{"offer_id": offer, "qty": 1}],
                              "fulfillment_method": "pickup", "guest_email": "fixture@example.test",
                              "sale_terms_acceptance": {"version": terms}})
        assert created.status_code == 201, created.text
        headers = {**host, "X-Guest-Order-Session": created.headers["X-Guest-Order-Session"]}
        url = f"{FRONT}/orders/{created.json()['id']}/payment"
        result = client.post(url, headers=headers, json=method)
        assert result.status_code == 200 and result.json()["status"] == "unknown", result.text
        return url, headers, result.json()["operation_id"]

    url, headers, operation = checkout_guest(old)
    new = setup_profile(client, tenant, owners[tenant], "payment", ident=old["profile_id"],
                        expected_version=old["profile_version"], adapter_version="1.3.0", account="fixture-new")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_INSTALLED", "payment:fixture-pay@1.3.0")
    assert client.post(url, headers=headers, json=old).status_code == 503
    assert client.post(url, headers=headers, json=new).status_code == 409
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_INSTALLED", policy)
    new_url, new_headers, new_operation = checkout_guest(new)
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_RECONCILIATION", "1")
    worker = run([executable, "-c", "from src.core.services.payment_reconciliation import reconcile_once; assert reconcile_once() >= 2"],
                 capture_output=True, timeout=30, check=False)
    assert worker.returncode == 0, worker.stderr.decode(errors="replace")
    assert client.get(url, headers=headers).json()["status"] == "succeeded"
    assert client.get(new_url, headers=new_headers).json()["status"] == "succeeded"
    with sqlite3.connect(os.environ["CHECKOUT_REHEARSAL_PROVIDER_DB"]) as authority:
        old_events = authority.execute("SELECT method,scope,created FROM events WHERE operation=?", (operation,)).fetchall()
        new_events = authority.execute("SELECT method,scope,created FROM events WHERE operation=?", (new_operation,)).fetchall()
    assert [row[0] for row in old_events] == ["start_payment", "lookup_payment"]
    assert [row[0] for row in new_events] == ["start_payment", "lookup_payment"]
    assert old_events[0][1] == old_events[1][1] != new_events[0][1] == new_events[1][1]
    assert [row[2] for row in old_events + new_events] == [1, 0, 1, 0]


def test_cart_current_money_and_sku_scope(wheels11):
    (client, tenant, offer, host, foreign, _, _), _, _ = wheels11
    alt = offer.replace("offer-", "alt-", 1)
    cart = client.get("/api/v1/cart", headers=host)
    try:
        assert cart.status_code == 200 and cart.json()["money"] is None
        original = client.post("/api/v1/cart/items", headers=host, json={"offer_id": offer, "qty": 2})
        assert original.status_code == 201, original.text
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("UPDATE prices SET currency='JPY', amount=1200 WHERE offer_id=:offer"), {"offer": offer})
        priced = client.get("/api/v1/cart", headers=host)
        assert priced.headers["Cache-Control"] == "private, no-store"
        assert priced.json()["money"] == {"minor_units": 2400, "currency": "JPY", "scale": 0}
        assert priced.json()["items"][0]["unit_money"] == {"minor_units": 1200, "currency": "JPY", "scale": 0}
        assert priced.json()["items"][0]["line_money"] == priced.json()["money"]
        assert client.get("/api/v1/cart", headers=foreign, params={"cart_id": priced.json()["id"]}).status_code == 404
        assert client.post("/api/v1/cart/items", headers=host, json={"offer_id": alt, "qty": 1}).status_code == 201
        mixed = client.get("/api/v1/cart", headers=host).json()
        assert mixed["money"] is None
        assert all(row["offer_id"] in {offer, alt} for row in mixed["items"])
    finally:
        if cart.status_code == 200:
            with session_scope(tenant_id=tenant) as session:
                session.execute(text("DELETE FROM carts WHERE tenant_id=:tenant AND id=:id"),
                                {"tenant": tenant, "id": cart.json()["id"]})



def test_refund_owner_revision_revalidated_before_authority(wheels11, monkeypatch):
    from src.core.services import checkout_adapter_refunds as ledger
    (client, tenant, offer, host, _, _, _), terms, owners = wheels11
    payment = setup_profile(client, tenant, owners[tenant], "payment", outcome="online")
    placed = client.post(ORDERS, headers=host, json={"items": [{"offer_id": offer, "qty": 1}],
                         "fulfillment_method": "pickup", "guest_email": "fixture@example.test",
                         "sale_terms_acceptance": {"version": terms}})
    assert placed.status_code == 201, placed.text
    order = placed.json()["id"]
    guest = {**host, "X-Guest-Order-Session": placed.headers["X-Guest-Order-Session"]}
    charged = client.post(f"{FRONT}/orders/{order}/payment", headers=guest, json=payment)
    assert charged.status_code == 200 and charged.json()["status"] == "succeeded", charged.text
    reserve = ledger.reserve

    def change_revision(session, *args, **kwargs):
        recorded = reserve(session, *args, **kwargs)
        owner = session.scalar(text("SELECT user_id FROM seller_memberships WHERE tenant_id=:tenant AND role='owner'"),
                               {"tenant": tenant})
        session.execute(text("UPDATE seller_memberships SET role='staff' WHERE tenant_id=:tenant AND user_id=:owner"),
                        {"tenant": tenant, "owner": owner})
        session.execute(text("UPDATE seller_memberships SET role='owner' WHERE tenant_id=:tenant AND user_id=:owner"),
                        {"tenant": tenant, "owner": owner})
        return recorded

    with monkeypatch.context() as fault:
        fault.setattr(ledger, "reserve", change_revision)
        denied = client.post(f"{seller(tenant)}/orders/{order}/refunds", headers={**owners[tenant], "Idempotency-Key": "old"},
                             json={"full": True})
    assert denied.status_code == 409 and denied.json()["error"]["code"] == "checkout_refund_owner_changed", denied.text
    with session_scope(tenant_id=tenant) as session:
        result, = session.execute(text("SELECT result FROM checkout_adapter_refunds WHERE tenant_id=:tenant"), {"tenant": tenant}).one()
        assert result == {"status": "failed", "block_reason": "checkout_refund_owner_changed"}
        assert session.scalar(text("SELECT status FROM orders WHERE tenant_id=:tenant AND id=:id"),
                              {"tenant": tenant, "id": order}) == "paid"

    url = f"{seller(tenant)}/orders/{order}/refunds"
    previous = client.post(url, headers={**owners[tenant], "Idempotency-Key": "old"}, json={"full": True})
    assert previous.status_code == 200 and previous.json()["status"] == "failed"
    assert client.get(url, headers=owners[tenant]).json()["remaining_money"]["minor_units"] == 1999
    replacement = client.post(url, headers={**owners[tenant], "Idempotency-Key": "fresh"}, json={"full": True})
    assert replacement.status_code == 200 and replacement.json()["status"] == "pending", replacement.text
    if provider_db := os.getenv("CHECKOUT_REHEARSAL_PROVIDER_DB"):
        import sqlite3
        with sqlite3.connect(provider_db) as authority:
            calls = authority.execute("SELECT COUNT(*) FROM events WHERE operation=? AND method='start_refund'",
                                      (previous.json()["refund_id"],)).fetchone()[0]
        assert calls == 0



def test_pending_payment_cancel_releases_stock_once(wheels11):
    (client, tenant, offer, host, foreign, _, _), terms, owners = wheels11
    payment = setup_profile(client, tenant, owners[tenant], "payment", outcome="online")
    payment["method_id"] = "bank-transfer"
    created = client.post(ORDERS, headers=host, json={"items": [{"offer_id": offer, "qty": 1}],
                          "fulfillment_method": "pickup", "guest_email": "fixture@example.test",
                          "sale_terms_acceptance": {"version": terms}})
    assert created.status_code == 201, created.text
    order = created.json()["id"]
    headers = {**host, "X-Guest-Order-Session": created.headers["X-Guest-Order-Session"]}
    url = f"{FRONT}/orders/{order}/payment"
    start = client.post(url, headers=headers, json=payment)
    assert start.status_code == 200 and start.json()["status"] == "pending", start.text
    assert client.post(url + "/cancel", headers={**headers, **foreign}).status_code == 404
    for _ in range(2):
        cancel = client.post(url + "/cancel", headers=headers)
        assert (cancel.status_code, cancel.json()["status"], cancel.json()["operation_id"]) == (
            200, "cancelled", start.json()["operation_id"]), cancel.text
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT state FROM agent_stock_reservations WHERE order_id=:order"),
                              {"order": order}) == "released"
        assert session.scalar(text("SELECT qty FROM stocks WHERE offer_id=:offer AND warehouse_id='main'"),
                              {"offer": offer}) == 8
