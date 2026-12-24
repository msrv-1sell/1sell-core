import pytest
from sqlalchemy import text

from src.core.db import session_scope
from src.core.mw.tenant import STOREFRONT_MCP_PATH
from src.core.payments.connectors.dev import DevPaymentConnector

from test_saas_self_service import account, saas, shop
from test_sale_terms_acceptance import acceptance, configured_sale


@pytest.fixture
def storefronts(saas, monkeypatch):
    client, _, _, _ = saas
    monkeypatch.setenv("AGENT_PAYMENT_PROVIDER", "dev")
    monkeypatch.delenv("AGENT_TENANT_PAYMENT_CONFIG", raising=False)
    owner_a, owner_b = [account(saas, label) for label in ("owner-a", "owner-b")]
    a, b = [shop(saas, label, owner) for label, owner in (("shop-a", owner_a), ("shop-b", owner_b))]
    for store, owner, suffix in ((a, owner_a, "A"), (b, owner_b, "B")):
        tenant = store["tenant_id"]
        row = {"tenant": tenant, "product": "product-" + tenant, "title": f"Рюкзак {suffix}",
               "offer": "blue-" + tenant, "other": "red-" + tenant}
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("""
                INSERT INTO products (tenant_id, id, external_id, title) VALUES (:tenant, :product, :product, :title)
            """), row)
            session.execute(text("""
                INSERT INTO offers (id, product_id, sku) VALUES (:offer, :product, 'BLUE'), (:other, :product, 'RED')
            """), row)
            session.execute(text("""
                INSERT INTO prices (offer_id, price_type, amount, currency)
                VALUES (:offer, 'regular', 19.99, 'RUB'), (:other, 'regular', 29.99, 'RUB')
            """), row)
            session.execute(text("""
                INSERT INTO stocks (offer_id, warehouse_id, qty) VALUES (:offer, 'main', 3), (:other, 'main', 0)
            """), row)
        store.update(row)
        terms = client.put(f"/api/v1/seller/shops/{tenant}/sale-terms", headers=owner,
                           json={"expected_version": None, "settings": configured_sale()})
        assert terms.status_code == 200, terms.text
        store["terms_version"] = terms.json()["version"]
    try:
        with client:
            yield client, a, b, owner_a, owner_b
    finally:
        for store in (a, b):
            with session_scope(tenant_id=store["tenant_id"]) as session:
                session.execute(text("DELETE FROM payments WHERE tenant_id=:tenant"), store)
                session.execute(text("DELETE FROM order_items WHERE order_id IN (SELECT id FROM orders WHERE tenant_id=:tenant)"), store)
                session.execute(text("DELETE FROM orders WHERE tenant_id=:tenant"), store)
                session.execute(text("DELETE FROM prices WHERE offer_id IN (:offer, :other)"), store)
                session.execute(text("DELETE FROM stocks WHERE offer_id IN (:offer, :other)"), store)
                session.execute(text("DELETE FROM offers WHERE product_id=:product"), store)
                session.execute(text("DELETE FROM products WHERE tenant_id=:tenant"), store)


def rpc(client, host, method="tools/list", params=None, *, auth=None, extra=None, status=200):
    headers = {
        "Host": host, "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25",
        **(auth or {}), **(extra or {}),
    }
    request = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        request["params"] = params
    response = client.post(STOREFRONT_MCP_PATH, json=request, headers=headers)
    assert response.status_code == status, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()["result"] if status == 200 else response.json()


def call(client, host, name, arguments, auth=None):
    return rpc(client, host, "tools/call", {"name": name, "arguments": arguments}, auth=auth)


def buyer_grant(client, host, buyer):
    response = client.post("/api/v1/agent-checkout/grants", headers={"Host": host, **buyer},
                           json={"max_amount": "40", "currency": "RUB"})
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['agent_token']}"}, response.json()["id"]


def test_public_mcp_uses_registered_host_and_only_catalog_tools(storefronts):
    client, a, b, buyer, _ = storefronts
    host = a["hostname"]
    assert rpc(client, host, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                         "clientInfo": {"name": "integration test", "version": "1"}})["serverInfo"]["name"]
    assert {tool["name"] for tool in rpc(client, host)["tools"]} == {"search_products", "get_product"}
    assert rpc(client, host, extra={"Origin": "https://foreign.example.test"}, status=403)["error"] == "invalid_origin"
    assert rpc(client, "unknown.example.test", status=404)["error"]["code"] == "storefront_not_found"
    assert rpc(client, host, auth=buyer, status=401)["error"] == "invalid_buyer_grant"
    query = {"name": "search_products", "arguments": {"query": "Рюкзак", "price_max": "20.00"}}
    result = rpc(client, host, "tools/call", query, extra={"X-Tenant-Id": b["tenant_id"]})["structuredContent"]
    assert [product["title"] for product in result["products"]] == ["Рюкзак A"]
    assert result["products"][0]["product_url"] == f"https://{host}/product/{a['product']}"
    assert call(client, host, "get_product", {"product_id": b["product"]})["isError"]
    product = call(client, host, "get_product", {"product_id": a["product"], "offer_limit": 1})["structuredContent"]
    assert product["next_offer_offset"] == 1
    assert product["offers"][0]["available_quantity"] == 3
    assert product["offers"][0]["price"]["amount"] == 19.99
    assert call(client, host, "create_quote", {"items": [{"sku": "BLUE", "qty": 1}]})["isError"]


def test_mcp_checkout_reuses_confirmation_limits_and_one_payment(storefronts, monkeypatch):
    client, a, b, buyer, other_buyer = storefronts
    host, foreign = a["hostname"], b["hostname"]
    agent, grant_id = buyer_grant(client, host, buyer)
    other_agent, _ = buyer_grant(client, host, buyer)
    called = []
    create_payment = DevPaymentConnector.create_intent

    def record_payment(self, **kwargs):
        called.append(kwargs["order_id"])
        return create_payment(self, **kwargs)

    monkeypatch.setattr(DevPaymentConnector, "create_intent", record_payment)
    names = {tool["name"] for tool in rpc(client, host, auth=agent)["tools"]}
    assert names == {"search_products", "get_product", "create_quote", "get_quote", "purchase_quote", "get_purchase"}
    assert rpc(client, foreign, auth=agent, status=401)["error"] == "invalid_buyer_grant"
    over = call(client, host, "create_quote", {"items": [{"sku": "BLUE", "qty": 3}]}, agent)
    assert over["structuredContent"]["error"] == "grant_limit_exceeded"
    terms = call(client, host, "create_quote", {"items": [{"sku": "BLUE", "qty": 2}]}, agent)["structuredContent"]
    quote_id = {"quote_id": terms["id"]}
    assert terms["total"] == "39.98" and "buyer_id" not in terms
    assert terms["confirmation_url"] == f"https://{host}/agent-checkout/quotes/{terms['id']}"
    url = f"/api/v1/agent-checkout/quotes/{terms['id']}/confirm"
    pending = call(client, host, "purchase_quote", quote_id, agent)
    assert pending["structuredContent"]["error"] == "quote_unconfirmed" and called == []
    assert client.post(url, headers={"Host": host, **agent}).status_code == 401
    assert client.post(url, headers={"Host": host, **other_buyer}).status_code == 404
    assert call(client, host, "get_quote", quote_id, other_agent)["isError"]
    assert client.post(url, headers={"Host": host, **buyer}).status_code == 409
    verified = acceptance(a["tenant_id"], a["terms_version"])
    assert client.post(url, headers={"Host": host, **buyer}, json=verified).status_code == 200
    assert call(client, host, "get_quote", quote_id, agent)["structuredContent"]["status"] == "confirmed"
    args = {"offer": a["offer"], "tenant": a["tenant"]}
    with session_scope(tenant_id=a["tenant"]) as session:
        session.execute(text("UPDATE stocks SET qty = 1 WHERE offer_id=:offer"), args)
    changed = call(client, host, "purchase_quote", quote_id, agent)
    assert changed["structuredContent"]["error"] == "quote_changed" and called == []
    with session_scope(tenant_id=a["tenant"]) as session:
        session.execute(text("UPDATE stocks SET qty = 3 WHERE offer_id=:offer"), args)

    bought = call(client, host, "purchase_quote", quote_id, agent)["structuredContent"]
    assert bought["payment_status"] == "requires_action", bought
    assert bought["next_action"]["type"] == "redirect"
    assert call(client, host, "purchase_quote", quote_id, agent)["structuredContent"] == bought
    rest_purchase = client.get(url.removesuffix("/confirm") + "/purchase", headers={"Host": host, **agent})
    assert rest_purchase.status_code == 200 and rest_purchase.headers["X-Sale-Terms-Version"] == a["terms_version"]
    assert rest_purchase.json()["pickup_address"] == configured_sale()["shipping"]["pickup"]
    assert call(client, host, "get_purchase", quote_id, agent)["structuredContent"] == bought
    assert called == [bought["order_id"]]
    with session_scope(tenant_id=a["tenant"]) as session:
        assert session.scalar(text("SELECT count(*) FROM orders WHERE tenant_id=:tenant"), args) == 1
    revoked = client.post(f"/api/v1/agent-checkout/grants/{grant_id}/revoke", headers={"Host": host, **buyer})
    assert revoked.status_code == 204
    assert rpc(client, host, auth=agent, status=401)["error"] == "invalid_buyer_grant"
