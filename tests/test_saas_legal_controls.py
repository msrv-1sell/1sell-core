from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

from sqlalchemy import text

from scripts.audit_saas_free_retention import assess
from src.core.api.sale_terms import SaleTermsRepository, ShopSaleSettings
from src.core.db import session_scope
from src.core.repositories.access_tokens import AccessTokensRepository
from test_agent_checkout import PREFIX, checkout
from test_checkout_stock_reservations import buy
from test_saas_legal import assert_error
from test_saas_order_checkout import ORDERS, order_body, storefront
from test_saas_self_service import account, saas, shop
from test_sale_terms_acceptance import configured_sale
from test_seller_catalog_ai import catalog_assistant, consumed, draft_body, enable, paths, state
from test_catalog_ai_provider import proxy
from test_seller_agent_access import seller_stores
from test_storefront_order_payment import refund_summary_seller


OPERATOR = {"Authorization": "Bearer test-operator-billing-token"}


def store_policy():
    return {"policy": {"approved": True, "version": "TEST-STORE-POLICY", "reference": "TEST-STORE-REVIEW",
                       "document": {"url": "https://example.test/approved/privacy", "sha256": "a" * 64}},
            "restriction": None}


def test_required_store_policy_and_addressed_restriction_preserve_old_checkout(storefront, refund_summary_seller, monkeypatch):
    client, tenant, offer, host, foreign_host, _, buyer_token = storefront
    buyer = {**host, "Authorization": f"Bearer {buyer_token}"}
    other_token = uuid4().hex
    other = {**host, "Authorization": f"Bearer {other_token}"}
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({tenant: {"provider": "dev"}}))
    with session_scope(tenant_id=tenant) as session:
        other_user = session.scalar(text("INSERT INTO users (email, is_confirmed) VALUES (:email, true) RETURNING id"),
                                    {"email": f"other-{uuid4().hex}@example.com"})
        AccessTokensRepository(session).create(other_user, other_token, datetime.now(timezone.utc) + timedelta(minutes=10))
        session.execute(text("UPDATE stocks SET qty=4 WHERE offer_id=:offer"), {"offer": offer})
        token = refund_summary_seller["Authorization"].removeprefix("Bearer ")
        seller = AccessTokensRepository(session).get_valid(token)["user_id"]
        session.execute(text("UPDATE seller_memberships SET role='owner' WHERE tenant_id=:tenant AND user_id=:seller"),
                        {"tenant": tenant, "seller": seller})
    legacy = client.post(ORDERS, headers={**buyer, "Idempotency-Key": "legal-order"}, json=order_body(offer))
    assert legacy.status_code == 201, legacy.text
    old_id = legacy.json()["id"]
    grant = client.post(f"{PREFIX}/grants", headers=buyer)
    agent = {**host, "Authorization": f"Bearer {grant.json()['agent_token']}"}
    quote_body = {"items": [{"offer_id": offer, "qty": 1}]}
    quote = client.post(f"{PREFIX}/quotes", headers=agent, json=quote_body)
    assert quote.status_code == 201
    quote_url = f"{PREFIX}/quotes/{quote.json()['id']}"
    assert client.post(quote_url + "/confirm", headers=buyer).status_code == 200
    purchased = buy(client, (quote_url, agent))
    assert purchased.status_code == 200, purchased.text

    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    monkeypatch.delenv("SAAS_LEGAL_STORES", raising=False)
    email = f"unknown-{uuid4().hex}@example.com"
    password = "synthetic-password-16"
    assert_error(client.post("/api/v1/auth/register", headers=host, json={"email": email, "password": password}),
                 403, "store_legal_unavailable")
    assert client.post("/api/v1/auth/signup", headers=host, json={"email": email}).json() == {"status": "ok"}
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT id FROM users WHERE email=:email"), {"email": email}) is None
        assert session.scalar(text("SELECT count(*) FROM email_outbox WHERE to_email=:email"), {"email": email}) == 0
    assert_error(client.post(ORDERS, headers=buyer, json=order_body(offer)), 403, "store_legal_unavailable")
    assert_error(client.post(f"{PREFIX}/grants", headers=buyer), 403, "store_legal_unavailable")
    assert_error(client.post(f"{PREFIX}/quotes", headers=agent, json=quote_body), 403, "store_legal_unavailable")
    assert client.get("/api/v1/cart", headers=host).status_code == 403
    assert client.get("/api/v1/utils/address/suggest", headers=host, params={"q": "Synthetic street"}).status_code == 403
    assert client.get(f"{ORDERS}/{old_id}", headers=buyer).status_code == 200
    assert client.get(f"{ORDERS}/{old_id}/checkout/payment", headers=buyer).json()["payment_status"] == "not_started"
    assert client.post(f"{ORDERS}/{old_id}/checkout/payment", headers=buyer).json()["payment_status"] == "requires_action"
    assert client.post(ORDERS, headers={**buyer, "Idempotency-Key": "legal-order"}, json=order_body(offer)).json() == legacy.json()
    assert buy(client, (quote_url, agent)).json() == purchased.json()

    decisions = {tenant: store_policy(), f"other-{tenant}": store_policy()}
    monkeypatch.setenv("SAAS_LEGAL_STORES", json.dumps(decisions))
    assert client.get("/api/v1/catalog/products", headers=host).status_code == 200
    assert_error(client.post(ORDERS, headers=buyer, json=order_body(offer)), 403, "store_legal_unavailable")
    with session_scope(tenant_id=tenant) as session:
        published = SaleTermsRepository(session, tenant).publish(ShopSaleSettings.model_validate(configured_sale()), None)
    new_order = {**order_body(offer), "fulfillment_method": "pickup", "sale_terms_acceptance": {"version": published.version}}
    assert client.post(ORDERS, headers=buyer, json=new_order).status_code == 201

    restriction = {"reason": "content_review", "decision_ref": "PRIVATE-TEST-DECISION",
                   "decided_at": "2026-01-01T10:00:00Z", "review_at": "2026-01-08T10:00:00Z"}
    decisions[tenant]["restriction"] = restriction
    monkeypatch.setenv("SAAS_LEGAL_STORES", json.dumps(decisions))
    assert_error(client.get("/api/v1/catalog/products", headers=host), 403, "seller_store_restricted")
    assert client.get("/media/anything.webp", headers=host).status_code == 403
    assert client.get("/api/v1/catalog/products", headers=foreign_host).status_code == 200
    assert_error(client.post(ORDERS, headers=buyer, json=new_order), 403, "seller_store_restricted")
    assert client.get(f"{ORDERS}/{old_id}/checkout/payment", headers=buyer).status_code == 200
    cabinet = f"/api/v1/seller/shops/{tenant}"
    restricted = client.get(cabinet + "/legal/restriction", headers=refund_summary_seller)
    assert restricted.status_code == 200 and restricted.headers["Cache-Control"] == "no-store"
    assert restricted.json()["restricted"] and restricted.json()["scope"] == "store"
    assert restricted.json()["reason"] == "content_review" and "PRIVATE-TEST" not in restricted.text
    assert client.get(cabinet + "/legal/restriction", headers=other).status_code == 403
    assert client.get(cabinet + "/orders/export", headers=refund_summary_seller).status_code == 200

    restriction.update(released_at="2026-01-10T10:00:00Z", release_ref="TEST-RELEASE")
    monkeypatch.setenv("SAAS_LEGAL_STORES", json.dumps(decisions))
    assert client.get("/api/v1/catalog/products", headers=host).status_code == 200
    assert not client.get(cabinet + "/legal/restriction", headers=refund_summary_seller).json()["restricted"]


def test_required_models_do_not_call_or_reserve_even_with_quota(catalog_assistant, proxy, monkeypatch):
    client, tenant, _, owner, _, _, _ = catalog_assistant
    calls, _, _ = proxy
    shop_url, catalog, params = paths(tenant)
    enable(client, tenant, owner, blocks=("catalog", "appearance_draft"))
    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    monkeypatch.setenv("SAAS_STOREFRONT_AI_ENABLED", "1")
    monkeypatch.setenv("AI_ASSISTANT_DEMO_TENANT", tenant)
    monkeypatch.setenv("AI_ASSISTANT_DEMO_TOKENS_PER_MONTH", "100000")
    monkeypatch.setenv("AI_ASSISTANT_RUNTIME_TOKEN", "synthetic-runtime-token")
    guest = {"Host": "a.example.test"}
    before = consumed(tenant)
    assert client.get("/api/v1/assistant/search", headers=guest).json() == {"enabled": False}
    assert_error(client.post("/api/v1/assistant/search", headers=guest, json={"query": "Сумка"}), 404, "assistant_unavailable")
    settings = client.get(shop_url + "/assistant", headers=owner).json()
    assert not settings["can_ask"] and not settings["can_suggest_appearance"]
    assert_error(client.post(shop_url + "/assistant/ask", headers=owner, json={"text": "Сумка"}), 403, "ai_budget_unavailable")
    assert_error(client.post(shop_url + "/assistant/appearance-draft", headers=owner,
                             json={"text": "Акцент", "expected_draft_version": None}), 403, "ai_budget_unavailable")
    current = state(client, tenant, owner)
    assert current["actions"] == [] and current["reservations"] == {}
    for action in ("content", "generate", "analyze", "edit"):
        request = draft_body(current, params, action=action, photo_id="0" * 64 if action in {"analyze", "edit"} else None)
        assert_error(client.post(catalog + "/drafts", headers=owner, json=request), 403, "catalog_ai_disabled")
    budget = f"/internal/v1/billing/tenants/{tenant}/ai-usage/reservations"
    assert_error(client.post(budget, headers={"Authorization": "Bearer synthetic-runtime-token"},
                             json={"event_id": str(uuid4()), "max_tokens": 3000}), 403, "ai_budget_unavailable")
    assert client.post(shop_url + "/assistant/report/catalog", headers=owner, json={}).status_code == 200
    assert consumed(tenant) == before and not calls


def test_required_paid_gate_preserves_existing_invoices_and_operator_settlement(saas, monkeypatch):
    client = saas[0]
    owner = account(saas, "billing-owner")
    tenant = shop(saas, "billing-test", owner)["tenant_id"]
    home = f"/api/v1/seller/shops/{tenant}/hosting"
    internal = f"/internal/v1/billing/tenants/{tenant}"
    monkeypatch.setenv("SAAS_PRO_MONTHLY_KOPECKS", "269000")
    monkeypatch.setenv("SAAS_AI_PACKS_ENABLED", "1")
    pro = client.get(home, headers=owner).json()["pro_quote"]
    existing = client.post(home + "/invoices", headers=owner, json=pro)
    assert existing.status_code == 201
    pack = {"request_id": str(uuid4()), "code": "ai-500k", "tokens": "500000", "amount_kopecks": "29000"}
    existing_pack = client.post(home + "/ai-pack-invoices", headers=owner, json=pack)
    assert existing_pack.status_code == 201
    with session_scope(tenant_id=tenant) as session:
        invoice_id = session.scalar(text("SELECT id FROM hosting_invoices WHERE tenant_id=:tenant"), {"tenant": tenant})
    terms = {**pro, "external_number": existing.json()["external_number"], "amount_kopecks": 269000, "plan": "pro"}
    paid_owner = account(saas, "billing-paid-owner")
    paid_tenant = shop(saas, "billing-paid", paid_owner)["tenant_id"]
    paid_home = f"/api/v1/seller/shops/{paid_tenant}/hosting"
    paid_internal = f"/internal/v1/billing/tenants/{paid_tenant}"
    paid_invoice = client.post(paid_internal + "/invoices", headers=OPERATOR, json=terms)
    assert paid_invoice.status_code == 200
    paid_pack = client.post(paid_home + "/ai-pack-invoices", headers=paid_owner, json=pack)
    assert paid_pack.status_code == 201
    paid_host_path = f"{paid_internal}/invoices/{paid_invoice.json()['id']}/receipt"
    paid_pack_path = f"{paid_internal}/ai-pack-invoices/{paid_pack.json()['id']}/receipt"
    host_receipt = {"bank_operation_id": "test-" + uuid4().hex, "amount_kopecks": 269000}
    pack_receipt = {"bank_operation_id": "test-" + uuid4().hex, "amount_kopecks": "29000"}
    prior_host = client.post(paid_host_path, headers=OPERATOR, json=host_receipt)
    prior_pack = client.post(paid_pack_path, headers=OPERATOR, json=pack_receipt)
    assert prior_host.status_code == prior_pack.status_code == 200

    try:
        monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
        summary = client.get(home, headers=owner).json()
        assert summary["pro_quote"] is None and summary["pro_annual_quote"] is None and summary["ai_pack_offers"] == []
        future = {**pro, "period_start": "2029-01-01T00:00:00Z", "period_end": "2029-02-01T00:00:00Z"}
        assert_error(client.post(home + "/invoices", headers=owner, json=future), 403, "seller_paid_legal_unavailable")
        assert_error(client.post(home + "/ai-pack-invoices", headers=owner, json={**pack, "request_id": str(uuid4())}),
                     403, "seller_paid_legal_unavailable")
        assert_error(client.post(internal + "/invoices", headers=OPERATOR, json={**terms, "external_number": "new-period"}),
                     403, "seller_paid_legal_unavailable")
        assert_error(client.put(internal + "/plan", headers=OPERATOR, json={"plan": "enterprise"}), 403,
                     "seller_paid_legal_unavailable")
        assert client.put(internal + "/plan", headers=OPERATOR, json={"plan": "free"}).status_code == 200
        assert client.post(home + "/invoices", headers=owner, json=pro).json() == existing.json()
        assert client.post(internal + "/invoices", headers=OPERATOR, json=terms).json()["id"] == str(invoice_id)
        assert client.post(home + "/ai-pack-invoices", headers=owner, json=pack).json() == existing_pack.json()
        assert_error(client.post(f"{internal}/invoices/{invoice_id}/receipt", headers=OPERATOR,
                                 json={"bank_operation_id": "test-" + uuid4().hex, "amount_kopecks": 269000}),
                     403, "seller_paid_legal_unavailable")
        assert_error(client.post(f"{internal}/ai-pack-invoices/{existing_pack.json()['id']}/receipt", headers=OPERATOR,
                                 json={"bank_operation_id": "test-" + uuid4().hex, "amount_kopecks": "29000"}),
                     403, "seller_paid_legal_unavailable")
        assert client.post(paid_host_path, headers=OPERATOR, json=host_receipt).json() == prior_host.json()
        assert client.post(paid_pack_path, headers=OPERATOR, json=pack_receipt).json() == prior_pack.json()
        assert client.get(paid_home, headers=paid_owner).json()["plan"] == "pro"
        summary = client.get(home, headers=owner).json()
        assert summary["plan"] == "free" and summary["invoices"][0]["period_status"] == "unpaid"
        assert summary["ai_pack_invoices"][0]["status"] == "issued"
    finally:
        for shop_id in (tenant, paid_tenant):
            with session_scope(tenant_id=shop_id) as session:
                session.execute(text("DELETE FROM ai_pack_invoices WHERE tenant_id=:tenant"), {"tenant": shop_id})


def test_inactivity_audit_only_reports_incomplete_evidence(saas):
    owner = account(saas, "audit")
    tenant = shop(saas, "audit-shop", owner)["tenant_id"]
    now = datetime.now(timezone.utc)
    assert assess(tenant, now)["assessment"] == "not_proven"
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("INSERT INTO orders (tenant_id, id, status, channel, created_at) "
                             "VALUES (:tenant, :id, 'new', 'web', now())"),
                        {"tenant": tenant, "id": uuid4().hex})
    result = assess(tenant, now)
    assert result["assessment"] == "recent_activity_observed" and result["nonfinal_orders"] == 1
    assert "complete_owner_and_staff_login_history" in result["missing_evidence"]
