from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from secrets import token_urlsafe
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from src.core import db
from src.core.app import create_app
from src.core.db import session_scope
from src.core.repositories.access_tokens import AccessTokensRepository


CART = "/api/v1/cart"
ITEMS = f"{CART}/items"
ORDERS = "/api/v1/orders"


@pytest.fixture
def stores(monkeypatch):
    marker = uuid4().hex[:12]
    shops = {name: f"cart-clear-{name}-{marker}" for name in ("first", "second")}
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({
        f"{name}.example.test": tenant for name, tenant in shops.items()
    }))
    tokens = {}
    for name, tenant in shops.items():
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("INSERT INTO tenants (id, name) VALUES (:id, :id)"), {"id": tenant})
            user = session.scalar(text("INSERT INTO users (email, is_confirmed) VALUES (:email, true) RETURNING id"),
                                  {"email": f"{tenant}@example.test"})
            token = token_urlsafe(32)
            AccessTokensRepository(session).create(user, token, datetime.now(timezone.utc) + timedelta(hours=1))
            tokens[name] = (user, token)
            session.execute(text("INSERT INTO products (tenant_id, id, external_id, title) VALUES (:tenant, :tenant, :tenant, 'Cart test')"),
                            {"tenant": tenant})
            for sku in ("one", "two"):
                offer = f"{tenant}-{sku}"
                params = {"product": tenant, "offer": offer, "sku": sku}
                session.execute(text("INSERT INTO offers (id, product_id, sku) VALUES (:offer, :product, :sku)"), params)
                session.execute(text("INSERT INTO prices (offer_id, price_type, amount, currency) VALUES (:offer, 'regular', 500, 'RUB')"),
                                params)
                session.execute(text("INSERT INTO stocks (offer_id, warehouse_id, qty) VALUES (:offer, 'main', 20)"), params)
    return shops, tokens


def add(client, offer, qty=1):
    response = client.post(ITEMS, json={"offer_id": offer, "qty": qty})
    assert response.status_code == 201, response.text
    return response


def positions(response):
    return [(line["offer_id"], line["qty"]) for line in response.json()["items"]]


@pytest.mark.parametrize("signed_in", [False, True], ids=["guest", "buyer"])
def test_clear_cart_after_checkout_and_checkout_another_sku(stores, signed_in):
    shops, tokens = stores
    user, token = tokens["first"]
    headers = {"Authorization": f"Bearer {token}"} if signed_in else {}
    first, second = [f"{shops['first']}-{sku}" for sku in ("one", "two")]
    with TestClient(create_app(), base_url="https://first.example.test", headers=headers) as browser:
        add(browser, first, 2)
        snapshot = browser.get(CART)
        assert positions(snapshot) == [(first, 2)]
        order_body = {"items": [{"offer_id": first, "qty": 2}], "guest_email": "guest@example.test"}
        order = browser.post(ORDERS, json=order_body, headers={"Idempotency-Key": "first-order"})
        assert order.status_code == 201, order.text
        assert order.json()["user_id"] == (str(user) if signed_in else None)
        assert positions(order) == [(first, 2)]
        cleared = browser.delete(CART, headers={"If-Match": snapshot.headers["ETag"]})
        assert cleared.status_code == 204 and not cleared.content
        assert browser.delete(CART, headers={"If-Match": snapshot.headers["ETag"]}).status_code == 409
        replay_headers = {"Idempotency-Key": "first-order"}
        if not signed_in:
            replay_headers["X-Guest-Order-Session"] = order.headers["X-Guest-Order-Session"]
        replay = browser.post(ORDERS, json=order_body, headers=replay_headers)
        assert replay.status_code == 201
        assert replay.json()["id"] == order.json()["id"]

        with TestClient(create_app(), base_url="https://first.example.test", headers=headers, cookies=browser.cookies) as reopened:
            empty = reopened.get(CART)
            assert empty.json()["id"] == snapshot.json()["id"]
            assert positions(empty) == []
            add(reopened, second)
            current = reopened.get(CART)
            followup = reopened.post(ORDERS, json={
                "items": [{"offer_id": offer, "qty": count} for offer, count in positions(current)],
                "guest_email": "guest@example.test",
            }, headers={"Idempotency-Key": "second-order"})
            assert followup.status_code == 201, followup.text
            assert positions(followup) == [(second, 1)]
            assert followup.json()["id"] != order.json()["id"]
            assert reopened.delete(CART, headers={"If-Match": current.headers["ETag"]}).status_code == 204
            assert positions(reopened.get(CART)) == []


def test_clear_requires_precondition_and_uses_only_current_shop_and_session(stores):
    shops, tokens = stores
    user, token = tokens["first"]
    with TestClient(create_app(), base_url="https://first.example.test") as guest, \
         TestClient(create_app(), base_url="https://first.example.test") as anonymous, \
         TestClient(create_app(), base_url="https://first.example.test",
                    headers={"Authorization": f"Bearer {token}"}) as buyer, \
         TestClient(create_app(), base_url="https://second.example.test") as other_shop:
        guest_offer, buyer_offer, other_offer = f"{shops['first']}-one", f"{shops['first']}-two", f"{shops['second']}-one"
        guest_cart = add(guest, guest_offer)
        buyer_cart = add(buyer, buyer_offer)
        # Reusing a guest session value on another storefront still selects that storefront.
        other_shop.cookies.set("guest_token", guest.cookies.get("guest_token"), domain="second.example.test", path="/")
        add(other_shop, other_offer)
        tag = guest_cart.headers["ETag"]
        spoofed = {"If-Match": tag, "X-Cart-Id": guest_cart.json()["id"], "X-User-Id": str(user)}
        assert anonymous.delete(CART + "?cart_id=" + guest_cart.json()["id"], headers=spoofed).status_code == 404
        with session_scope(tenant_id=shops["first"]) as session:
            assert session.scalar(text("SELECT count(*) FROM carts WHERE tenant_id=:tenant"),
                                  {"tenant": shops["first"]}) == 2
        assert guest.delete(CART).status_code == 428
        assert guest.delete(CART, headers={"If-Match": "*"}).status_code == 409
        assert guest.request("DELETE", CART, headers={"If-Match": tag}, json={}).status_code == 422
        assert guest.delete(CART, headers={"If-Match": tag, "Authorization": "Bearer invalid"}).status_code == 401
        assert positions(guest.get(CART)) == [(guest_offer, 1)]

        buyer_headers = {"If-Match": buyer_cart.headers["ETag"], "X-Cart-Id": guest_cart.json()["id"]}
        buyer.cookies.set("guest_token", guest.cookies.get("guest_token"), domain="first.example.test", path="/")
        assert buyer.delete(CART + "?cart_id=" + guest_cart.json()["id"], headers=buyer_headers).status_code == 204
        assert positions(buyer.get(CART)) == []
        assert positions(guest.get(CART)) == [(guest_offer, 1)]
        assert positions(other_shop.get(CART)) == [(other_offer, 1)]
        assert guest.delete(CART, headers={"If-Match": tag, "X-Tenant-Id": shops["second"]}).status_code == 204
        assert positions(guest.get(CART)) == []
        assert positions(other_shop.get(CART)) == [(other_offer, 1)]


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_clear_serializes_with_item_changes(stores, method):
    shops, _ = stores
    offer = f"{shops['first']}-one"
    with TestClient(create_app(), base_url="https://first.example.test") as writer:
        initial = add(writer, offer)
        with TestClient(create_app(), base_url="https://first.example.test", cookies=writer.cookies) as clearer:
            changed = Event()
            commit = Event()

            def pause_before_commit(conn, cursor, statement, params, context, executemany):
                if statement.startswith("UPDATE carts SET") and initial.json()["id"] in params.values():
                    changed.set()
                    assert commit.wait(timeout=10)

            event.listen(db._engine, "after_cursor_execute", pause_before_commit)
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    if method == "POST":
                        written = pool.submit(add, writer, offer, 3)
                    else:
                        written = pool.submit(writer.patch, f"{ITEMS}/{offer}", json={"qty": 3},
                                              headers={"If-Match": initial.headers["ETag"]})
                    try:
                        assert changed.wait(timeout=5)
                        cleared = pool.submit(clearer.delete, CART, headers={"If-Match": initial.headers["ETag"]})
                        deadline = monotonic() + 5
                        while monotonic() < deadline:
                            with db._engine.connect() as observer:
                                waiting = observer.scalar(text("""
                                    SELECT EXISTS (SELECT 1 FROM pg_stat_activity
                                        WHERE datname=current_database() AND cardinality(pg_blocking_pids(pid))>0
                                          AND query LIKE '%FROM carts%' AND query LIKE '%FOR UPDATE%')
                                """))
                            if waiting:
                                break
                            sleep(0.02)
                        else:
                            pytest.fail("Clear did not wait for the real cart row lock")
                    finally:
                        commit.set()
                    assert written.result(timeout=5).status_code == (201 if method == "POST" else 200)
                    assert cleared.result(timeout=5).status_code == 409
            finally:
                event.remove(db._engine, "after_cursor_execute", pause_before_commit)
            assert positions(clearer.get(CART)) == [(offer, 3)]
