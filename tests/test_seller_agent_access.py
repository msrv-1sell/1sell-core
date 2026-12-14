from io import BytesIO
from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import pytest
from sqlalchemy import text
from PIL import Image

from src.core.api.seller_agent import SelectedTool, SuggestedAppearance
from src.core.db import session_scope
from src.core.media_config import media_config
from src.core.services import assistant_model
from src.core.services.order_channels import BUILTIN_ORDER_CHANNELS, additional_order_read_channels
from src.core.services import storefront_catalog
from src.core.tasks.cleanup import cleanup_orphaned_media
import test_saas_self_service
from test_saas_self_service import account, shop

saas = test_saas_self_service.saas


@pytest.fixture
def seller_stores(saas):
    client, identifier, _, _ = saas
    owner_a, owner_b, staff = [account(saas, name) for name in ("owner-a", "owner-b", "staff")]
    a = shop(saas, "shop-a", owner_a)["tenant_id"]
    b = shop(saas, "shop-b", owner_b)["tenant_id"]
    one_c = uuid4().hex
    for tenant, suffix, channel in ((a, "A", "ozon"), (b, "B", "wildberries")):
        with session_scope(tenant_id=tenant) as session:
            params = {"tenant": tenant, "product": tenant + "-sku", "title": "SKU " + suffix,
                      "order": tenant + "-order", "channel": channel, "job": uuid4()}
            session.execute(text("""
                INSERT INTO products (tenant_id, id, external_id, title) VALUES (:tenant, :product, :product, :title)
            """), params)
            session.execute(text("""
                INSERT INTO orders (tenant_id, id, status, channel, total, guest_email)
                VALUES (:tenant, :order, 'new', :channel, 100, 'private-buyer@example.com')
            """), params)
            session.execute(text("""
                INSERT INTO connector_jobs (id, tenant_id, channel, request_key, job_type, payload, status, max_attempts)
                VALUES (:job, :tenant, :channel, 'e2e', 'pull_orders', '{}', 'pending', 3)
            """), params)
    with session_scope(tenant_id=a) as session:
        staff_id = session.scalar(text("SELECT id FROM users WHERE email = :email"),
                                 {"email": f"staff-{identifier}@example.com"})
        session.execute(text("INSERT INTO seller_memberships (tenant_id,user_id,role) VALUES (:tenant,:user,'staff')"),
                        {"tenant": a, "user": staff_id})
        session.execute(text("INSERT INTO api_keys (tenant_id,key,role,integration_source) VALUES (:tenant,:key,'readwrite','1c')"),
                        {"tenant": a, "key": one_c})
    try:
        with client:
            yield client, a, b, owner_a, owner_b, staff, one_c
    finally:
        for tenant in (a, b):
            with session_scope(tenant_id=tenant) as session:
                for table in ("orders", "products", "api_keys"):
                    session.execute(text(f"DELETE FROM {table} WHERE tenant_id=:tenant"), {"tenant": tenant})


def mcp(client, token, method, params=None, *, status=200):
    headers = {"MCP-Protocol-Version": "2025-11-25", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        payload["params"] = params
    response = client.post("/mcp", headers=headers, json=payload)
    assert response.status_code == status, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json().get("result")


def test_seller_and_mcp_share_block_settings_with_shop_isolation(seller_stores):
    client, a, b, owner_a, owner_b, staff, one_c = seller_stores
    root = "/api/v1/seller/shops"
    shop_a, shop_b = f"{root}/{a}/assistant", f"{root}/{b}/assistant"
    blocked = client.get(shop_a, headers=owner_a).json()
    assert blocked["available"] == [] and blocked["can_manage"]
    assert client.post(shop_a + "/report/catalog", headers=owner_a, json={}).status_code == 403
    assert client.get(shop_a, headers=owner_b).status_code == 403
    assert client.put(shop_a, headers=staff, json={"blocks": ["sync"]}).status_code == 403
    assert client.put(shop_a, headers=owner_a, json={"blocks": ["catalog", "orders", "sync"]}).status_code == 200
    assert client.put(shop_b, headers=owner_b, json={"blocks": ["catalog", "sync"]}).status_code == 200
    assert client.get(shop_a, headers=staff).json()["available"] == ["catalog", "orders"]
    assert client.post(shop_a + "/report/sync", headers=staff, json={}).status_code == 403
    assert client.post(shop_b + "/report/catalog", headers=owner_a, json={}).status_code == 403
    assert client.get("/api/v1/orders", headers={"Authorization": f"Bearer {one_c}"}).status_code == 200
    sync_a = client.post(shop_a + "/report/sync", headers=owner_a, json={}).json()
    assert sync_a["one_c_configured"] is True
    assert {(row["source"], row.get("operation") or row.get("channel")) for row in sync_a["records"]} == {
        ("1c", "orders"), ("marketplace", "ozon"),
    }
    sync_b = client.post(shop_b + "/report/sync", headers=owner_b, json={}).json()
    assert sync_b["one_c_configured"] is False
    assert [(row["source"], row["channel"]) for row in sync_b["records"]] == [("marketplace", "wildberries")]
    assert client.post(shop_a + "/mcp-grants", headers=staff, json={"blocks": ["sync"]}).status_code == 403
    owner_grant = client.post(shop_a + "/mcp-grants", headers=owner_a, json={"blocks": ["catalog", "orders", "sync"]}).json()
    staff_grant = client.post(shop_a + "/mcp-grants", headers=staff, json={"blocks": ["catalog"]}).json()
    foreign_grant = client.post(shop_b + "/mcp-grants", headers=owner_b, json={"blocks": ["catalog"]}).json()
    token = owner_grant["token"]
    mcp(client, None, "tools/list", status=401)
    assert mcp(client, token, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                            "clientInfo": {"name": "integration test", "version": "1"}})["serverInfo"]["name"]
    assert {tool["name"] for tool in mcp(client, token, "tools/list")["tools"]} == {
        "list_catalog", "list_orders", "get_sync_status",
    }
    assert mcp(client, token, "tools/call", {"name": "get_payment_discrepancies"})["isError"]
    assert client.get(f"{root}/{a}/payment-discrepancies", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    result = mcp(client, token, "tools/call", {"name": "list_catalog", "arguments": {"query": "SKU"}})
    assert [row["title"] for row in result["structuredContent"]["records"]] == ["SKU A"]
    b_result = mcp(client, foreign_grant["token"], "tools/call", {"name": "list_catalog"})
    assert [row["title"] for row in b_result["structuredContent"]["records"]] == ["SKU B"]
    result = mcp(client, token, "tools/call", {"name": "list_orders"})
    row, = result["structuredContent"]["records"]
    assert row["id"] == a + "-order" and set(row) == {"id", "status", "total", "channel", "created_at"}
    assert mcp(client, token, "tools/call", {"name": "list_catalog", "arguments": {"tenant_id": b}})["isError"]
    assert mcp(client, staff_grant["token"], "tools/call", {"name": "list_orders"})["isError"]
    assert client.put(shop_a, headers=owner_a, json={"blocks": ["orders"]}).status_code == 200
    assert client.post(shop_a + "/report/catalog", headers=owner_a, json={}).status_code == 403
    assert {tool["name"] for tool in mcp(client, token, "tools/list")["tools"]} == {"list_orders"}
    assert mcp(client, token, "tools/call", {"name": "list_catalog"})["isError"]
    assert client.delete(f"{shop_b}/mcp-grants/{owner_grant['id']}", headers=owner_b).status_code == 404
    assert client.delete(f"{shop_a}/mcp-grants/{owner_grant['id']}", headers=owner_a).status_code == 204
    mcp(client, token, "tools/list", status=401)
    with session_scope(tenant_id=b) as session:
        session.execute(text("UPDATE seller_mcp_grants SET expires_at = now() - interval '1 minute' WHERE id = :id"),
                        {"id": foreign_grant["id"]})
    mcp(client, foreign_grant["token"], "tools/list", status=401)


def test_natural_language_cannot_override_allowed_tools(seller_stores, monkeypatch):
    client, a, _, owner, _, staff, _ = seller_stores
    root = f"/api/v1/seller/shops/{a}/assistant"
    monkeypatch.setenv("AI_ASSISTANT_PROVIDER_KEY", "test-fixture-no-egress")
    monkeypatch.setenv("AI_ASSISTANT_MODEL", "test-model")
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "10000")
    invoked = []

    async def mock_model(_tenant, _model, text, _instructions, _output):
        assert "sync_retry" not in _instructions
        invoked.append(text)
        block = "catalog" if text == "Покажи товары" else "sync"
        return SelectedTool(block=block, query=None, channel=None)

    monkeypatch.setattr(assistant_model, "run_model", mock_model)
    assert client.post(root + "/ask", headers=staff, json={"text": "Покажи товары"}).status_code == 403
    assert invoked == []
    assert client.put(root, headers=owner, json={"blocks": ["catalog", "sync", "sync_retry"]}).status_code == 200
    assert client.post(root + "/ask", headers=staff, json={"text": "Покажи синхронизации"}).status_code == 403
    result = client.post(root + "/ask", headers=staff, json={"text": "Покажи товары"})
    assert result.status_code == 200 and result.json()["records"][0]["title"] == "SKU A"


@pytest.fixture
def external_orders(seller_stores):
    _, a, b, *_ = seller_stores
    tag = uuid4().hex[:12]
    second = f"regional-{tag}"
    ids = {channel: f"ext-{tag}-{channel}" for channel in ("example", second, *BUILTIN_ORDER_CHANNELS)}
    foreign_id = f"ext-{tag}-foreign"
    payment = f"ext-{tag}-payment"
    now = datetime.now(timezone.utc)
    with session_scope(tenant_id=a) as session:
        rows = [
            {"id": order_id, "tenant": a, "channel": channel, "created": now + timedelta(seconds=index),
             "status": "packed" if channel == second else "paid"}
            for index, (channel, order_id) in enumerate(ids.items())
        ]
        session.execute(text("""
            INSERT INTO orders (tenant_id, id, status, channel, total, created_at, updated_at, guest_email)
            VALUES (:tenant, :id, :status, :channel, 100.25, :created, :created, 'synthetic@example.test')
        """), rows)
        session.execute(text("""
            INSERT INTO payments (id, tenant_id, order_id, amount, currency, provider, status)
            VALUES (:id, :tenant, :order, 100.25, 'EUR', 'dev', 'succeeded')
        """), {"id": payment, "tenant": a, "order": ids["example"]})
    with session_scope(tenant_id=b) as session:
        session.execute(text("""
            INSERT INTO orders (tenant_id, id, status, channel, total, created_at)
            VALUES (:tenant, :id, 'paid', 'example', 98, :created)
        """), {"tenant": b, "id": foreign_id, "created": now})
    try:
        yield second, ids, foreign_id
    finally:
        with session_scope(tenant_id=a) as session:
            session.execute(text("DELETE FROM payments WHERE id=:id AND tenant_id=:tenant"), {"id": payment, "tenant": a})


def test_order_read_profile_validates_channels_and_cannot_reuse_deleted_grants(monkeypatch):
    env = "SELLER_ORDER_READ_CHANNELS"
    monkeypatch.setenv(env, '{"a":["example","acme-eu","example"],"b":["other"]}')
    assert additional_order_read_channels("a") == ["acme-eu", "example"]
    assert additional_order_read_channels("b") == ["other"]
    assert additional_order_read_channels("missing") == []
    for bad in ("not JSON", '["example"]', '{"a":"example"}', '{"a":["example",42]}',
                '{"a":["example","web"]}', '{"a":["example","ozon-sandbox"]}',
                '{"a":["example","Example"]}', '{"a":["example","name_with_underscore"]}',
                '{"a":["example","z12345678901234567890123456789012"]}',
                '{"a":["example"],"a":[]}'):
        monkeypatch.setenv(env, bad)
        assert additional_order_read_channels("a") == []
    monkeypatch.setenv(env, '{"b":["other"]}')
    assert additional_order_read_channels("a") == []
    monkeypatch.delenv(env)
    assert additional_order_read_channels("b") == []


def test_extra_order_channels_are_scoped_across_cabinet_assistant_mcp_and_revocation(
    seller_stores, external_orders, monkeypatch,
):
    client, a, b, owner_a, owner_b, staff, _ = seller_stores
    second, ids, foreign_id = external_orders
    shop_a, shop_b = [f"/api/v1/seller/shops/{tenant}" for tenant in (a, b)]
    assistant = shop_a + "/assistant"
    env = "SELLER_ORDER_READ_CHANNELS"
    monkeypatch.delenv(env, raising=False)
    forged = {**owner_a, "X-Tenant-Id": b, "X-Order-Read-Channels": "example",
              "X-Connector-Permissions": "connector:example,orders.import"}
    assert "order_read_channels" not in client.get(shop_a + "/access", headers=forged).json()
    assert client.get(shop_a + "/orders", headers=forged, params={"channel": "example"}).status_code == 403
    assert client.get(shop_a + "/orders/detail", headers=forged, params={"order_id": ids["example"]}).status_code == 404

    monkeypatch.setenv(env, json.dumps({a: ["example", second]}))
    for identity in (owner_a, staff):
        response = client.get(shop_a + "/access", headers=identity, params={"operation": "orders.read"})
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        assert response.json()["order_read_channels"] == ["example", second]
    assert client.get(shop_a + "/access", headers=owner_a).json()["order_read_channels"] == ["example", second]
    assert "order_read_channels" not in client.get(shop_a + "/access", headers=owner_a,
                                                    params={"operation": "integrations.manage"}).json()
    assert "order_read_channels" not in client.get(shop_b + "/access", headers=owner_b).json()
    assert client.get(shop_a + "/access", headers=owner_b).status_code == 403

    def list_orders(shop, identity, **params):
        response = client.get(shop + "/orders", headers=identity, params=params)
        assert response.status_code == 200, response.text
        return {row["id"]: row for row in response.json()}

    def report(identity, **body):
        return client.post(assistant + "/report/orders", headers=identity, json=body)

    def direct(token, **arguments):
        return mcp(client, token, "tools/call", {"name": "list_orders", "arguments": arguments})

    orders = list_orders(shop_a, staff)
    assert set(ids.values()) <= orders.keys()
    assert orders[ids["example"]]["currency"] == "EUR"
    assert orders[ids[second]]["currency"] is None
    assert all("currency" not in orders[ids[channel]] for channel in BUILTIN_ORDER_CHANNELS)
    assert foreign_id not in list_orders(shop_b, owner_b)
    assert client.get(shop_a + "/orders", headers=owner_b, params={"channel": "example"}).status_code == 403
    assert list_orders(shop_a, owner_a, channel=second) == {ids[second]: orders[ids[second]]}
    for channel, currency in (("example", "EUR"), (second, None)):
        detail = client.get(shop_a + "/orders/detail", headers=staff, params={"order_id": ids[channel]})
        assert detail.status_code == 200 and detail.json()["currency"] == currency
        exported = client.get(shop_a + "/orders/export", headers=owner_a,
                              params={"channel": channel, "include_items": "true"})
        assert exported.status_code == 200 and exported.json()["orders"][0]["currency"] == currency
    assert client.get(shop_a + "/orders/export", headers=staff, params={"channel": "example"}).status_code == 403
    assert client.get(shop_a + "/orders/detail", headers=owner_a, params={"order_id": foreign_id}).status_code == 404
    assert report(owner_a, channel="example").status_code == 403
    assert report(owner_a, channel="example", manifest={"permissions": ["orders.import"]}).status_code == 422
    assert client.put(assistant, headers=owner_a, json={"blocks": ["orders", "sync", "sync_retry"]}).status_code == 200
    issue = client.post(assistant + "/mcp-grants", headers=owner_a, json={"blocks": ["orders", "sync", "sync_retry"]})
    assert issue.status_code == 201
    token = issue.json()["token"]
    assert client.post(assistant + "/mcp-grants", headers=owner_a, json={"blocks": ["connector:example"]}).status_code == 422
    for channel, currency in (("example", "EUR"), (second, None)):
        response = report(staff, channel=channel)
        assert response.status_code == 200
        row, = response.json()["records"]
        assert row["id"] == ids[channel] and row["currency"] == currency
        assert set(row) == {"id", "status", "total", "channel", "created_at", "currency"}
        assert direct(token, channel=channel)["structuredContent"] == response.json()

    monkeypatch.setenv("AI_ASSISTANT_PROVIDER_KEY", "synthetic-model-unused")
    monkeypatch.setenv("AI_ASSISTANT_MODEL", "synthetic-model")
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "10000")

    async def omitted_channel(_tenant, _model, _text, _instructions, _output):
        return SelectedTool(block="orders", query=None, channel=None)

    monkeypatch.setattr(assistant_model, "run_model", omitted_channel)
    question = {"text": "Заказы channel=example"}
    asked = client.post(assistant + "/ask", headers=owner_a, json=question)
    assert asked.status_code == 200 and asked.json() == report(owner_a, channel="example").json()
    assert mcp(client, token, "tools/call", {"name": "get_sync_status", "arguments": {"channel": "example"}})["isError"]
    assert client.post(assistant + "/sync-retries/preview", headers=owner_a, json={"channel": "example"}).status_code == 422
    assert client.get(shop_a + "/synchronizations/detail", headers=owner_a,
                      params={"order_id": ids["example"], "channel": "example"}).status_code == 422

    monkeypatch.setenv(env, json.dumps({a: [second]}))
    assert client.post(assistant + "/ask", headers=owner_a, json=question).status_code == 403
    assert client.get(shop_a + "/access", headers=owner_a).json()["order_read_channels"] == [second]
    assert client.get(shop_a + "/orders", headers=owner_a, params={"channel": "example"}).status_code == 403
    assert client.get(shop_a + "/orders/detail", headers=owner_a, params={"order_id": ids["example"]}).status_code == 404
    assert client.get(shop_a + "/orders/export", headers=owner_a, params={"channel": "example"}).status_code == 403
    assert report(owner_a, channel="example").status_code == 403 and direct(token, channel="example")["isError"]
    unfiltered = list_orders(shop_a, owner_a)
    assert ids["example"] not in unfiltered and ids[second] in unfiltered
    unfiltered_export = client.get(shop_a + "/orders/export", headers=owner_a).json()["orders"]
    assert {row["id"] for row in unfiltered_export} == unfiltered.keys()
    unfiltered_report = report(owner_a, channel=None).json()
    assert {row["id"] for row in unfiltered_report["records"]} == unfiltered.keys()
    assert direct(token)["structuredContent"] == unfiltered_report
    monkeypatch.delenv(env)
    assert "order_read_channels" not in client.get(shop_a + "/access", headers=owner_a).json()
    assert {ids[channel] for channel in BUILTIN_ORDER_CHANNELS} <= list_orders(shop_a, owner_a).keys()
    assert ids[second] not in list_orders(shop_a, owner_a)
    assert direct(token, channel=second)["isError"]


def test_extra_order_channels_remain_read_only_in_both_patches(seller_stores, external_orders, monkeypatch):
    client, a, _, owner, _, staff, one_c = seller_stores
    second, ids, _ = external_orders
    base = f"/api/v1/seller/shops/{a}/orders"
    integration = {"Authorization": f"Bearer {one_c}"}
    env = "SELLER_ORDER_READ_CHANNELS"
    monkeypatch.setenv(env, json.dumps({a: ["example", second]}))

    def timestamps():
        with session_scope(tenant_id=a) as session:
            return session.execute(text("""
                SELECT id, status, updated_at FROM orders WHERE tenant_id=:tenant AND id=ANY(:ids) ORDER BY id
            """), {"tenant": a, "ids": [ids["example"], ids[second]]}).all()

    original = timestamps()
    updates = [{"id": ids["example"], "status": "packed"}, {"id": ids[second], "status": "packed"}]
    for active in (True, False):
        if not active:
            monkeypatch.delenv(env)
        for item in updates:
            assert client.patch(f"{base}/{item['id']}/fulfillment", headers=owner,
                                json={"status": "packed"}).status_code == 404
        response = client.patch("/api/v1/orders/statuses:batch", headers=integration, json=updates)
        assert response.status_code == 200 and response.json() == {
            "succeeded": 0, "failed": 2, "errors": [
                {"index": i, "code": "not_found", "message": "order_not_found", "details": None} for i in range(2)
            ],
        }
        assert timestamps() == original
    assert client.patch("/api/v1/orders/marketplace-statuses:batch", headers=integration,
                        json={"channel": "example", "items": updates[:1]}).status_code == 422
    assert client.patch(f"{base}/{ids['ozon-sandbox']}/fulfillment", headers=staff,
                        json={"status": "packed"}).status_code == 200
    response = client.patch("/api/v1/orders/statuses:batch", headers=integration,
                            json=[{"id": ids["web"], "status": "packed"}])
    assert response.status_code == 200 and response.json()["succeeded"] == 1


def test_sync_report_preserves_last_success_and_scopes_all_operations(seller_stores):
    client, a, b, owner_a, owner_b, staff, one_c = seller_stores
    a_shop, b_shop = [f"/api/v1/seller/shops/{tenant}" for tenant in (a, b)]
    now = datetime.now(timezone.utc)
    window = now - timedelta(hours=1)
    for tenant, channel, operation, status, date, data in (
        (a, "ozon", "sync_statuses", "succeeded", window,
         {"updated": 2, "unchanged": 7, "stale": 1, "missing": 3, "private": "fixture-outcome-private"}),
        (a, "ozon", "sync_statuses", "pending", now, {"code": "provider_or_core_http_error", "status": 429}),
        (a, "wildberries", "push_statuses", "failed", now, {"code": "provider_action_unconfirmed", "status": 500}),
        (a, "yandex-market", "sync_statuses", "running", now, {}),
        (b, "yandex-market", "sync_statuses", "succeeded", now, {"updated": 500, "missing": 999}),
        (a, "ozon", "sync_statuses", "succeeded", window - timedelta(minutes=5),
         {"updated": 25, "missing": 9}),
    ):
        with session_scope(tenant_id=tenant) as session:
            job = uuid4()
            session.execute(text("""
                INSERT INTO connector_jobs (id, tenant_id, channel, request_key, job_type, payload, outcome, status,
                    created_at, not_before, attempt, max_attempts, claim_id, lease_end)
                VALUES (:id, :tenant, :channel, :key, :type, CAST(:payload AS jsonb), CAST(:outcome AS jsonb), :status,
                    :created, :due, 1, 3, :claim, :lease)
            """), {"id": job, "tenant": tenant, "channel": channel, "key": job.hex,
                   "type": "push_statuses" if operation == "push_statuses" else "pull_orders",
                   "payload": json.dumps({"operation": operation, "seller_id": "fixture-private-seller"}),
                   "outcome": json.dumps({"data": data}), "status": status, "created": date,
                   "due": date + timedelta(minutes=1) if status == "pending" else date,
                   "claim": uuid4(), "lease": date - timedelta(seconds=1)})
    assert client.get("/api/v1/orders", headers={"Authorization": f"Bearer {one_c}"}).status_code == 200
    direct = client.get(a_shop + "/synchronizations", headers=owner_a)
    assert direct.status_code == 200 and direct.headers["Cache-Control"] == "no-store"
    assert "fixture-private-seller" not in direct.text and "fixture-outcome-private" not in direct.text
    assert client.get(a_shop + "/synchronizations", headers=staff).status_code == 403
    assert client.get(a_shop + "/synchronizations", headers=owner_b).status_code == 403
    assert client.get(b_shop + "/synchronizations", headers=owner_b).json()["records"][-1]["last_success_counts"] == {
        "updated": 500, "missing": 999,
    }

    assistant = a_shop + "/assistant"
    assert client.post(assistant + "/report/sync", headers=owner_a, json={}).status_code == 403
    assert client.put(assistant, headers=owner_a, json={"blocks": ["sync"]}).status_code == 200
    from_assistant = client.post(assistant + "/report/sync", headers=owner_a, json={}).json()
    assert from_assistant == direct.json()
    token = client.post(assistant + "/mcp-grants", headers=owner_a, json={"blocks": ["sync"]}).json()["token"]
    tool = "get_sync_status"
    from_mcp = mcp(client, token, "tools/call", {"name": tool})["structuredContent"]
    assert from_mcp == from_assistant
    market = {(record["channel"], record["marketplace_operation"]): record for record in from_mcp["records"]
              if record["source"] == "marketplace"}
    assert set(market) == {
        ("ozon", "import"), ("ozon", "sync_statuses"), ("wildberries", "push_statuses"), ("yandex-market", "sync_statuses"),
    }
    retry = market["ozon", "sync_statuses"]
    assert (retry["status"], retry["reason"], retry["error_http_status"], retry["retrying"]) == (
        "retry_scheduled", "provider_or_core_http_error", 429, 1,
    )
    assert retry["last_success_counts"] == {"updated": 2, "unchanged": 7, "stale": 1, "missing": 3}
    assert datetime.fromisoformat(retry["last_success_at"]) == window
    assert market["wildberries", "push_statuses"]["error_http_status"] is None
    expired = market["yandex-market", "sync_statuses"]
    assert expired["reason"] == "lease_expired" and expired["running"] == 0 and expired["retrying"] == 1
    one_c_report = mcp(client, token, "tools/call", {"name": tool, "arguments": {"channel": "1c"}})["structuredContent"]
    assert one_c_report["one_c_configured"] and [row["source"] for row in one_c_report["records"]] == ["1c"]
    ozon = mcp(client, token, "tools/call", {"name": tool, "arguments": {"channel": "ozon"}})["structuredContent"]
    assert ozon["one_c_configured"] is None and len(ozon["records"]) == 2
    assert mcp(client, token, "tools/call", {"name": tool, "arguments": {"channel": "web"}})["isError"]
    legacy = client.get(a_shop + "/marketplace-imports", headers=owner_a).json()
    assert len(legacy) == 1 and legacy[0]["channel"] == "ozon"


@pytest.fixture
def sync_order_items(seller_stores):
    _, a, b, *_ = seller_stores
    first, second, empty, foreign = f"{a}-order", f"{a}-order-2", f"{a}-without-items", f"{b}-order"
    sku = "SHARED SKU"
    for tenant, order_ids in ((a, [first, first, second]), (b, [foreign])):
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("""
                INSERT INTO offers (id, product_id, sku) VALUES (:id, :product, :sku)
            """), {"id": tenant + "-offer", "product": tenant + "-sku", "sku": sku})
            if tenant == a:
                session.execute(text("""
                    INSERT INTO orders (tenant_id, id, status, channel)
                    VALUES (:tenant, :second, 'new', 'wildberries-sandbox'), (:tenant, :empty, 'new', 'ozon')
                """), {"tenant": a, "second": second, "empty": empty})
                session.execute(text("UPDATE orders SET status = 'packed' WHERE id = :id"), {"id": first})
            else:
                session.execute(text("UPDATE orders SET channel = 'ozon' WHERE id = :id"), {"id": foreign})
            session.execute(text("""
                INSERT INTO order_items (tenant_id, order_id, offer_id, qty)
                VALUES (:tenant, :order, :offer, 1)
            """), [{"tenant": tenant, "order": order, "offer": tenant + "-offer"} for order in order_ids])
    try:
        yield first, second, empty, foreign, sku
    finally:
        for tenant in (a, b):
            with session_scope(tenant_id=tenant) as session:
                session.execute(text("DELETE FROM order_items WHERE tenant_id = :tenant"), {"tenant": tenant})
                session.execute(text("DELETE FROM offers WHERE id = :id"), {"id": tenant + "-offer"})


def test_sync_details_match_cabinet_assistant_and_direct_mcp(seller_stores, sync_order_items, monkeypatch):
    client, a, b, owner_a, owner_b, staff, writer = seller_stores
    first, second, empty, foreign, sku = sync_order_items
    shop_a, shop_b = [f"/api/v1/seller/shops/{tenant}" for tenant in (a, b)]
    assistant = shop_a + "/assistant"
    detail = shop_a + "/synchronizations/detail"
    report = assistant + "/report/sync"
    ask = assistant + "/ask"
    raw = {"Authorization": f"Bearer {writer}", "X-Tenant-Id": b}
    batches = "/api/v1/orders/marketplace-statuses:batch"
    blocks = ["sync", "orders", "catalog"]
    tool = "get_sync_status"

    async def no_model(*_):
        pytest.fail("Exact filters must not call the model")

    monkeypatch.setattr(assistant_model, "run_model", no_model)

    def observe(channel, *items):
        response = client.patch(batches, headers=raw, json={
            "channel": channel, "items": [{"id": order, "status": status} for order, status in items],
        })
        assert response.status_code == 200, response.text
        return response.json()

    def read(params, *, path=detail, auth=owner_a):
        response = client.get(path, headers=auth, params=params)
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store", response.text
        assert "private-buyer@example.com" not in response.text
        body = response.json()
        assert body["block"] == "sync" and body["detail"] is True
        return body

    no_observation = read({"order_id": empty})
    assert no_observation == {
        "block": "sync", "detail": True, "has_more": False,
        "records": [{"order_id": empty, "channel": "ozon", "sku": None, "status": "new",
                     "observed_status": None, "observed_at": None, "outcome": None}],
    }
    assert observe("ozon", (first, "processing"), (second, "packed"), (foreign, "delivered"),
                   ("missing-order", "processing")) == {"updated": 0, "unchanged": 0, "stale": 1, "missing": 3}
    assert observe("wildberries-sandbox", (second, "processing")) == {
        "updated": 1, "unchanged": 0, "stale": 0, "missing": 0,
    }
    common = read({"sku": sku})
    old, advanced = common["records"]
    assert (old["order_id"], old["status"], old["observed_status"], old["outcome"]) == (
        first, "packed", "processing", "stale",
    )
    assert (advanced["order_id"], advanced["status"], advanced["observed_status"], advanced["outcome"]) == (
        second, "processing", "processing", "updated",
    )
    assert datetime.fromisoformat(old["observed_at"]).tzinfo is not None
    assert old["sku"] == advanced["sku"] == sku
    assert common["has_more"] is False
    assert read({"sku": sku, "limit": 1}) == {**common, "records": [old], "has_more": True}
    assert read({"sku": sku, "channel": "wildberries-sandbox"})["records"] == [advanced]
    for parameters in ({"order_id": foreign}, {"order_id": "missing-order"}, {"sku": sku.lower()},
                       {"sku": sku.split()[0]}, {"order_id": first, "channel": "wildberries-sandbox"}):
        assert read(parameters)["records"] == []
    foreign_result = read({"sku": sku}, path=shop_b + "/synchronizations/detail", auth=owner_b)["records"]
    assert [row["order_id"] for row in foreign_result] == [foreign]
    assert foreign_result[0]["observed_status"] is None

    assert client.get(detail, headers=staff, params={"sku": sku}).status_code == 403
    assert client.get(detail, headers=owner_b, params={"sku": sku}).status_code == 403
    assert client.post(report, headers=owner_a, json={"sku": sku}).status_code == 403
    assert client.put(assistant, headers=owner_a, json={"blocks": blocks}).status_code == 200
    assert client.post(report, headers=staff, json={"sku": sku}).status_code == 403
    grant = client.post(assistant + "/mcp-grants", headers=owner_a, json={"blocks": blocks}).json()
    token = grant["token"]
    sync_only = client.post(assistant + "/mcp-grants", headers=owner_a, json={"blocks": ["sync"]}).json()["token"]

    def call(arguments, *, bearer=token):
        return mcp(client, bearer, "tools/call", {"name": tool, "arguments": arguments})

    schema = next(row["inputSchema"] for row in mcp(client, token, "tools/list")["tools"] if row["name"] == tool)
    assert schema["type"] == "object" and "SyncDetailBody" in schema["$defs"]
    assert call({"sku": sku}, bearer=sync_only)["isError"]
    assert call({}, bearer=sync_only)["structuredContent"]["block"] == "sync"

    assert client.post(report, headers=owner_a, json={"sku": sku}).json() == common
    assert call({"sku": sku})["structuredContent"] == common
    assert call({"order_id": foreign})["structuredContent"]["records"] == []
    assert client.post(report, headers=owner_a, json={"order_id": foreign}).json()["records"] == []
    assert client.post(ask, headers=owner_a, json={"text": f'Сверка sku="{sku}" limit=1'}).json() == {
        **common, "records": [old], "has_more": True,
    }
    assert client.post(ask, headers=staff, json={"text": f"Сверка order_id={first}"}).status_code == 403
    assert client.post(ask, headers=owner_a, json={"text": f"Сверка order_id={first} order_id={second}"}).status_code == 422
    for invalid in (
        {"order_id": ""}, {"sku": " "}, {"order_id": first, "sku": sku},
        {"order_id": "x" * 65}, {"sku": "x" * 129}, {"sku": sku, "channel": "1c"},
        {"sku": sku, "limit": 0}, {"sku": sku, "limit": 21},
    ):
        assert client.get(detail, headers=owner_a, params=invalid).status_code == 422
        assert client.post(report, headers=owner_a, json=invalid).status_code == 422
        assert call(invalid)["isError"]
    assert client.get(detail, headers=owner_a).status_code == 422
    assert client.post(report, headers=owner_a, json={"sku": sku, "limit": "1"}).status_code == 422

    assert observe("ozon", (first, "shipped"))["updated"] == 1
    assert client.post(ask, headers=owner_a, json={"text": f"Сверка order_id={first} channel=ozon"}).json() == read({
        "order_id": first, "channel": "ozon",
    })
    assert observe("ozon", (first, "shipped"))["unchanged"] == 1
    latest = read({"order_id": first})["records"]
    assert len(latest) == 1
    assert (latest[0]["status"], latest[0]["observed_status"], latest[0]["outcome"]) == (
        "shipped", "shipped", "unchanged",
    )
    assert datetime.fromisoformat(latest[0]["observed_at"]) > datetime.fromisoformat(old["observed_at"])

    assert client.put(assistant, headers=owner_a, json={"blocks": ["sync", "orders"]}).status_code == 200
    assert call({"sku": sku})["isError"]
    assert client.post(report, headers=owner_a, json={"sku": sku}).status_code == 403
    assert client.post(ask, headers=owner_a, json={"text": f'Сверка sku="{sku}"'}).status_code == 403
    assert len(read({"sku": sku})["records"]) == 2
    assert client.delete(f"{assistant}/mcp-grants/{grant['id']}", headers=owner_a).status_code == 204
    mcp(client, token, "tools/call", {"name": tool, "arguments": {"sku": sku}}, status=401)


def test_appearance_versions_isolate_drafts_and_keep_media_on_restore(seller_stores, monkeypatch, tmp_path):
    client, a, b, owner_a, owner_b, staff, _ = seller_stores
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({"a.example.test": a, "b.example.test": b}))
    monkeypatch.setattr(media_config, "local_path", str(tmp_path))
    monkeypatch.setattr("src.core.tasks.cleanup.maintenance_tenants", lambda: [a, b])
    root = f"/api/v1/seller/shops/{a}/appearance"
    public = "/api/v1/meta/appearance"
    host_a, host_b = {"Host": "a.example.test"}, {"Host": "b.example.test"}

    assert client.get(root, headers=staff).status_code == 403
    assert client.get(root, headers=owner_b).status_code == 403
    assert client.get(public, headers=host_a).json() == {"version": None, "settings": None, "layout": "standard"}
    settings = {"brand": "Shop A", "theme": "soft", "headline": "New collection",
                "navigation": [{"label": "Shop", "target": "catalog"}]}
    draft = client.put(root + "/draft", headers=owner_a, json={
        "expected_draft_version": None, "settings": settings,
    }).json()["draft_version"]
    photo = BytesIO()
    Image.new("RGB", (4, 4), "blue").save(photo, format="PNG")
    response = client.post(root + "/draft/image", headers=owner_a, data={"kind": "cover_url", "expected_draft_version": draft},
                           files={"photo": ("cover.png", photo.getvalue(), "image/png")})
    assert response.status_code == 200, response.text
    state = response.json()
    cover = state["draft"]["cover_url"]
    assert (tmp_path / cover.removeprefix("/media/")).is_file()
    assert client.get(public, headers=host_a).json()["settings"] is None
    foreign = client.put(f"/api/v1/seller/shops/{b}/appearance/draft", headers=owner_b, json={
        "expected_draft_version": None, "settings": {"cover_url": cover},
    })
    assert foreign.status_code == 422
    publish = {"draft_version": draft, "expected_published_version": None, "confirmed": True}
    assert client.post(root + "/publish", headers=owner_a, json=publish).status_code == 409
    publish["draft_version"] = state["draft_version"]
    assert client.post(root + "/publish", headers=owner_a, json={**publish, "confirmed": False}).status_code == 422
    assert client.post(root + "/publish", headers=staff, json=publish).status_code == 403
    assert client.post(root + "/publish", headers=owner_a, json=publish).status_code == 200
    first = client.get(public, headers=host_a)
    assert first.headers["Cache-Control"] == "no-store"
    assert first.json()["settings"]["brand"] == "Shop A"
    assert client.get(public, headers=host_b).json()["settings"] is None

    revision = first.json()["version"]
    response = client.put(root + "/draft", headers=owner_a, json={
        "expected_draft_version": state["draft_version"], "settings": {"brand": "Shop A v2"},
    })
    second = client.post(root + "/publish", headers=owner_a, json={
        "draft_version": response.json()["draft_version"], "expected_published_version": revision, "confirmed": True,
    }).json()["published_version"]
    cleanup = cleanup_orphaned_media()
    assert cleanup["status"] == "success", cleanup
    assert (tmp_path / cover.removeprefix("/media/")).is_file()
    assert client.post(root + "/restore", headers=owner_a, json={
        "expected_published_version": second, "target_version": revision, "confirmed": True,
    }).status_code == 200
    assert client.get(public, headers=host_a).json()["settings"] == first.json()["settings"]


def test_storefront_catalog_selection_permissions_and_restore(seller_stores, monkeypatch, tmp_path):
    client, a, b, owner_a, owner_b, staff, one_c = seller_stores
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({"a.example.test": a, "b.example.test": b}))
    monkeypatch.setattr(media_config, "local_path", str(tmp_path))
    root = f"/api/v1/seller/shops/{a}/appearance"
    other = f"/api/v1/seller/shops/{b}/appearance"
    public = "/api/v1/meta/appearance"
    host_a, host_b = {"Host": "a.example.test"}, {"Host": "b.example.test"}
    catalog = client.get(root + "/storefronts", headers=owner_a)
    assert catalog.status_code == 200 and catalog.headers["Cache-Control"] == "no-store"
    assert client.get(other + "/storefronts", headers=owner_b).json() == catalog.json() == storefront_catalog.snapshot()
    for headers, status in (({}, 401), ({"Authorization": f"Bearer {one_c}"}, 401), (staff, 403), (owner_b, 403)):
        assert client.get(root + "/storefronts", headers=headers).status_code == status

    def save(version, settings, *, status=200, headers=owner_a):
        response = client.put(root + "/draft", headers=headers,
                              json={"expected_draft_version": version, "settings": settings})
        assert response.status_code == status, response.text
        return response.json()

    def publish(draft, current, *, status=200):
        response = client.post(root + "/publish", headers=owner_a, json={
            "draft_version": draft, "expected_published_version": current, "confirmed": True,
        })
        assert response.status_code == status, response.text
        return response.json()

    def restore(current, target, *, status=200):
        response = client.post(root + "/restore", headers=owner_a, json={
            "expected_published_version": current, "target_version": target, "confirmed": True,
        })
        assert response.status_code == status, response.text
        return response.json()

    def photo(version):
        image = BytesIO()
        Image.new("RGB", (4, 4), "blue").save(image, format="PNG")
        return client.post(root + "/draft/image", headers=owner_a, data={
            "kind": "cover_url", "expected_draft_version": version,
        }, files={"photo": ("cover.png", image.getvalue(), "image/png")})

    legacy = {"brand": "Shop A", "description": "Our collection",
              "navigation": [{"label": "Browse", "target": "catalog"}]}
    initial = save(None, legacy)
    upload = photo(initial["draft_version"])
    assert upload.status_code == 200, upload.text
    draft = upload.json()["draft_version"]
    first = publish(draft, None)["published_version"]
    first_public = client.get(public, headers=host_a).json()
    assert first_public["layout"] == "standard" and "storefront_id" not in first_public["settings"]

    pair = {"storefront_id": "atelier-paper", "storefront_version": "1.0.0"}
    for forbidden in ({"storefront_id": "starter-basic"}, {"storefront_id": None},
                      {**pair, "storefront_version": None}, {**pair, "layout": "editorial"},
                      {**pair, "storefront_version": "9.9.9"},
                      {**pair, "storefront_id": "studio-pro"}, {**pair, "storefront_id": "independent-demo"},
                      {**pair, "storefront_id": "unknown-theme"}):
        save(draft, forbidden, status=422)
    save(draft, pair, status=403, headers=owner_b)
    assert client.get(root, headers=owner_a).json()["draft_version"] == draft

    selected = save(draft, pair)
    for name in (*legacy, "cover_url"):
        assert selected["draft"][name] == first_public["settings"][name]
    assert selected["draft"]["theme"] == "soft" and selected["draft"]["accent"] == "#9a3412"
    save(draft, pair, status=409)
    assert save(selected["draft_version"], pair)["draft_version"] == selected["draft_version"]
    assert client.get(public, headers=host_a).json() == first_public

    explicit = {**pair, "storefront_id": "starter-basic", "theme": "soft", "accent": "#01AB23"}
    overridden = save(selected["draft_version"], explicit)
    assert overridden["draft"]["theme"] == "soft" and overridden["draft"]["accent"] == "#01ab23"
    assert save(overridden["draft_version"], explicit)["draft_version"] == overridden["draft_version"]
    chosen = save(overridden["draft_version"], pair)
    uploaded = photo(chosen["draft_version"])
    assert uploaded.status_code == 200 and uploaded.json()["draft"]["storefront_id"] == pair["storefront_id"]
    draft = uploaded.json()["draft_version"]
    second = publish(draft, first)["published_version"]
    editorial = client.get(public, headers=host_a).json()
    assert editorial["layout"] == "editorial" and editorial["settings"]["storefront_version"] == "1.0.0"
    assert client.get(public, headers=host_b).json() == {"version": None, "settings": None, "layout": "standard"}
    assert client.get("/api/v1/catalog/products", headers=host_a).status_code == 200
    other_draft = client.put(other + "/draft", headers=owner_b, json={
        "expected_draft_version": None, "settings": {"brand": "Shop B"},
    })
    assert other_draft.status_code == 200
    other_published = client.post(other + "/publish", headers=owner_b, json={
        "draft_version": other_draft.json()["draft_version"], "expected_published_version": None, "confirmed": True,
    })
    assert other_published.status_code == 200
    assert client.post(other + "/restore", headers=owner_b, json={
        "expected_published_version": other_published.json()["published_version"],
        "target_version": first, "confirmed": True,
    }).status_code == 404
    assert client.get(public, headers=host_b).json()["settings"]["brand"] == "Shop B"

    with session_scope(tenant_id=a) as session:
        legacy_json = session.execute(text("""
            SELECT a.draft, p.settings FROM storefront_appearance AS a
            JOIN storefront_appearance_publications AS p ON a.tenant_id = p.tenant_id
            WHERE a.tenant_id = :tenant AND p.version = :version
        """), {"tenant": a, "version": second}).one()
        assert all(not ({"storefront_id", "storefront_version", "layout"} & entry.keys()) for entry in legacy_json)
    with session_scope(tenant_id=b) as session:
        assert not session.scalars(text("SELECT version FROM storefront_appearance_templates")).all()

    third = restore(second, first)["published_version"]
    assert client.get(public, headers=host_a).json() == {**first_public, "version": third}
    fourth = restore(third, second)["published_version"]
    assert client.get(public, headers=host_a).json() == {**editorial, "version": fourth}

    snapshot = catalog.json()
    monkeypatch.setattr(storefront_catalog, "snapshot", lambda: snapshot)
    atelier = next(card for card in snapshot["items"] if card["id"] == "atelier-paper")
    atelier["version"] = "1.1.0"
    assert client.get(public, headers=host_a).json() == {**editorial, "version": fourth, "layout": "standard"}
    atelier.update(version="1.0.0", compatibility="appearance-v2")
    assert client.get(public, headers=host_a).json() == {**editorial, "version": fourth, "layout": "standard"}
    assert publish(draft, fourth, status=422)["error"]["code"] == "appearance_storefront_unavailable"
    restore(fourth, second, status=422)
    before = set(tmp_path.rglob("*"))
    assert photo(draft).status_code == 422
    assert set(tmp_path.rglob("*")) == before
    assert client.get(root, headers=owner_a).json()["draft_version"] == draft
    assert client.get(public, headers=host_a).json()["version"] == fourth

    replacement = save(draft, {**pair, "storefront_id": "starter-basic"})
    new_public = publish(replacement["draft_version"], fourth)["published_version"]
    assert client.get(public, headers=host_a).json()["layout"] == "standard"
    assert client.get(public, headers=host_a).json()["settings"]["cover_url"] == editorial["settings"]["cover_url"]
    old_editor = save(replacement["draft_version"], {**legacy, "headline": "Legacy edit"})
    assert old_editor["draft"]["storefront_id"] == "starter-basic"
    cleared = save(old_editor["draft_version"], dict.fromkeys(pair))
    assert "storefront_id" not in cleared["draft"] and cleared["draft"]["brand"] == legacy["brand"]
    publish(cleared["draft_version"], new_public)


def test_appearance_agent_draft_permissions_and_model_preview(seller_stores, monkeypatch):
    client, a, b, owner_a, owner_b, staff, _ = seller_stores
    a_shop = f"/api/v1/seller/shops/{a}"
    agent = a_shop + "/assistant"
    edit = "update_storefront_appearance_draft"
    change = {"expected_draft_version": None, "settings": {"brand": "MCP draft"}}
    question = {"text": "Предложи новый заголовок", "expected_draft_version": None}
    assert client.post(agent + "/appearance-draft", headers=owner_a, json=question).status_code == 403
    assert client.put(agent, headers=owner_a, json={"blocks": ["appearance", "appearance_draft"]}).status_code == 200
    assert client.post(agent + "/mcp-grants", headers=staff, json={"blocks": ["appearance_draft"]}).status_code == 403
    reader = client.post(agent + "/mcp-grants", headers=owner_a, json={"blocks": ["appearance"]}).json()["token"]
    writer = client.post(agent + "/mcp-grants", headers=owner_a,
                         json={"blocks": ["appearance", "appearance_draft"]}).json()["token"]
    assert {tool["name"] for tool in mcp(client, reader, "tools/list")["tools"]} == {"get_storefront_appearance"}
    assert mcp(client, reader, "tools/call", {"name": edit, "arguments": change})["isError"]
    assert {tool["name"] for tool in mcp(client, writer, "tools/list")["tools"]} == {"get_storefront_appearance", edit}
    result = mcp(client, writer, "tools/call", {"name": edit, "arguments": change})["structuredContent"]
    assert result["draft"]["brand"] == "MCP draft" and result["published"] is None
    assert mcp(client, writer, "tools/call", {"name": edit, "arguments": change})["isError"]
    assert client.get(f"/api/v1/seller/shops/{b}/appearance", headers=owner_b).json()["draft"] is None
    assert mcp(client, writer, "tools/call", {"name": edit, "arguments": {
        "expected_draft_version": result["draft_version"],
        "settings": {"storefront_id": "studio-pro", "storefront_version": "1.0.0"},
    }})["isError"]
    result = mcp(client, writer, "tools/call", {"name": edit, "arguments": {
        "expected_draft_version": result["draft_version"],
        "settings": {"storefront_id": "atelier-paper", "storefront_version": "1.0.0"},
    }})["structuredContent"]

    monkeypatch.setenv("AI_ASSISTANT_PROVIDER_KEY", "fixture-no-egress")
    monkeypatch.setenv("AI_ASSISTANT_MODEL", "test-model")
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "10000")

    async def suggest(tenant_id, _model, _text, _instructions, output):
        assert tenant_id == a and output is SuggestedAppearance
        return output(theme=None, accent=None, brand=None, headline="AI draft", description=None)

    monkeypatch.setattr(assistant_model, "run_model", suggest)
    assert client.post(agent + "/appearance-draft", headers=owner_a, json=question).status_code == 409
    question["expected_draft_version"] = result["draft_version"]
    response = client.post(agent + "/appearance-draft", headers=owner_a, json=question)
    assert response.status_code == 200, response.text
    assert response.json()["draft"]["headline"] == "AI draft"
    assert response.json()["draft"]["brand"] == "MCP draft"
    assert response.json()["draft"]["storefront_id"] == "atelier-paper"
    assert response.json()["published"] is None
    assert client.put(agent, headers=owner_a, json={"blocks": ["appearance"]}).status_code == 200
    assert mcp(client, writer, "tools/call", {"name": edit, "arguments": {
        **change, "expected_draft_version": response.json()["draft_version"],
    }})["isError"]
