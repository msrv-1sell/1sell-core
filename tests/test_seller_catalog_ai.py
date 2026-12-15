import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from threading import Event
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import anyio
import httpx
from PIL import Image
import pytest
from sqlalchemy import text

from src.core.api import ai_budget
from src.core.db import session_scope
from src.core.media_config import media_config
from src.core.services import catalog_ai_drafts, catalog_ai_provider as provider, hosting
from test_catalog_ai_provider import chat_reply, local_vision, proxy, photo, receipt, response
from test_seller_agent_access import saas, seller_stores


OPERATOR = {"Authorization": "Bearer test-operator-billing-token"}


@pytest.fixture
def catalog_assistant(seller_stores, proxy, monkeypatch, tmp_path):
    client, a, b, owner_a, owner_b, staff, _ = seller_stores
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({"a.example.test": a, "b.example.test": b}))
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "50000")
    monkeypatch.setenv("AI_ASSISTANT_GITSELL_MICRORUBLES_PER_CREDIT", "2500")
    monkeypatch.setattr(media_config, "local_path", str(tmp_path))
    try:
        yield client, a, b, owner_a, owner_b, staff, tmp_path
    finally:
        for tenant_id in (a, b):
            with session_scope(tenant_id=tenant_id) as session:
                session.execute(text("DELETE FROM ai_pack_invoices WHERE tenant_id=:tenant"), {"tenant": tenant_id})


def paths(tenant):
    shop = f"/api/v1/seller/shops/{tenant}"
    return shop, shop + "/catalog/assistant", {"external_id": tenant + "-sku"}


def enable(client, tenant, owner, blocks=("catalog",)):
    shop, _, _ = paths(tenant)
    result = client.put(shop + "/assistant", headers=owner, json={"blocks": blocks})
    assert result.status_code == 200, result.text


def state(client, tenant, owner):
    _, endpoint, params = paths(tenant)
    result = client.get(endpoint, params=params, headers=owner)
    assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store", result.text
    return result.json()


def draft_body(current, params, **change):
    return {**params, "expected_version": current["version"], "request_id": str(uuid4()), "action": "content",
            "instruction": "Подготовь карточку", **change}


def upload(client, tenant, owner, raw=None):
    shop, _, params = paths(tenant)
    response = client.post(shop + "/catalog/gallery/photos", params=params, headers=owner,
                           files={"photo": ("product.png", raw or photo(), "image/png")})
    assert response.status_code == 200, response.text
    return response.json()


def publish(client, endpoint, draft, owner, **edits):
    return client.post(endpoint + f"/drafts/{draft['draft_id']}/apply", headers=owner,
                       json={"expected_version": draft["version"], **edits})


def consumed(tenant):
    with session_scope(tenant_id=tenant) as session:
        period = hosting.utc_month(datetime.now(timezone.utc))
        return hosting.ai_usage(session, tenant, *period), hosting.ai_budget_usage(session, tenant, *period, included_limit=50000)


def actor_db(session, tenant, **clauses):
    user_id = session.scalar(text("""
        SELECT user_id FROM seller_memberships WHERE tenant_id=:tenant AND role=:role
    """), {"tenant": tenant, "role": clauses.get("role", "owner")})
    catalog_ai_drafts.set_author(session, user_id)


def assign_plan(client, tenant, plan):
    result = client.put(f"/internal/v1/billing/tenants/{tenant}/plan", headers=OPERATOR, json={"plan": plan})
    assert result.status_code == 200, result.text


def buy_ai_pack(client, tenant, owner, monkeypatch):
    shop, _, _ = paths(tenant)
    monkeypatch.setenv("SAAS_AI_PACKS_ENABLED", "1")
    created = client.post(shop + "/hosting/ai-pack-invoices", headers=owner, json={
        "request_id": str(uuid4()), "code": "ai-500k", "tokens": "500000", "amount_kopecks": "29000",
    })
    assert created.status_code == 201, created.text
    paid = client.post(f"/internal/v1/billing/tenants/{tenant}/ai-pack-invoices/{created.json()['id']}/receipt",
                       json={"bank_operation_id": uuid4().hex, "amount_kopecks": "29000"}, headers=OPERATOR)
    assert paid.status_code == 200, paid.text


def generation_event_id(tenant, request_id):
    with session_scope(tenant_id=tenant) as session:
        owner_id = session.scalar(text("""
            SELECT user_id FROM seller_memberships WHERE tenant_id=:tenant AND role='owner'
        """), {"tenant": tenant})
    return str(uuid5(NAMESPACE_URL, f"1sell:catalog-ai:{tenant}:{owner_id}:{request_id}"))


@pytest.mark.parametrize("free_case", ["free", "legacy", "demo", "pack", "expired_pro"])
def test_catalog_ai_free_cannot_reserve_or_start_generation(catalog_assistant, proxy, monkeypatch, free_case):
    client, a, b, owner, foreign, _, media = catalog_assistant
    calls, _, _ = proxy
    shop, endpoint, params = paths(a)
    assign_plan(client, b, "pro")
    monkeypatch.setenv("SAAS_AI_PRO_TOKENS_PER_MONTH", "100000")
    enable(client, a, owner)
    enable(client, b, foreign)
    assert "generate" in state(client, b, foreign)["actions"]
    if free_case == "legacy":
        with session_scope(tenant_id=a) as session:
            session.execute(text("UPDATE tenants SET legacy_free_limits = true WHERE id=:tenant"), {"tenant": a})
    elif free_case == "demo":
        monkeypatch.setenv("AI_ASSISTANT_DEMO_TENANT", a)
        monkeypatch.setenv("AI_ASSISTANT_DEMO_TOKENS_PER_MONTH", "150000")
    elif free_case == "pack":
        buy_ai_pack(client, a, owner, monkeypatch)
        assert consumed(a)[1].pack_remaining == 500000
    elif free_case == "expired_pro":
        assign_plan(client, a, "pro")
        now = datetime.now(timezone.utc)
        invoice_url = f"/internal/v1/billing/tenants/{a}/invoices"
        invoice = client.post(invoice_url, headers=OPERATOR, json={
            "plan": "pro", "external_number": uuid4().hex, "amount_kopecks": 269000,
            "period_start": (now - timedelta(days=32)).isoformat(),
            "period_end": (now - timedelta(days=1)).isoformat(),
        })
        assert invoice.status_code == 200, invoice.text
        paid = client.post(f"{invoice_url}/{invoice.json()['id']}/receipt", headers=OPERATOR, json={
            "bank_operation_id": uuid4().hex, "amount_kopecks": 269000,
        })
        assert paid.status_code == 200, paid.text
        assert client.get(shop + "/hosting", headers=owner).json()["plan"] == "free"

    current = state(client, a, owner)
    assert current["enabled"] and current["actions"] == ["content", "analyze", "edit"]
    assert current["reservations"] == dict(content="3000", analyze="5000", edit="5000")
    req = draft_body(current, params, action="generate")
    before = consumed(a)
    for _ in range(2):
        denied = client.post(endpoint + "/drafts", headers=owner, json=req)
        assert denied.status_code == 403 and denied.json()["error"]["code"] == "catalog_ai_disabled"
    assert client.post(endpoint + "/drafts", headers=foreign, json=req).status_code == 403
    with session_scope(tenant_id=a) as session:
        actor_db(session, a)
        assert session.scalar(text("SELECT count(*) FROM catalog_ai_drafts WHERE tenant_id=:tenant"), {"tenant": a}) == 0
        assert session.scalar(text("SELECT count(*) FROM ai_usage_events WHERE tenant_id=:tenant"), {"tenant": a}) == 0
    assert consumed(a) == before and not calls and not list(media.rglob("*.webp"))


def test_catalog_ai_permission_version_preview_and_selected_apply(catalog_assistant, proxy, monkeypatch):
    client, a, b, owner, foreign, staff, _ = catalog_assistant
    calls, replies, _ = proxy
    shop, endpoint, params = paths(a)
    assert client.get(endpoint, params=params).status_code == 401
    assert client.get(endpoint, params=params, headers=owner).status_code == 403
    assert client.get(endpoint, params=params, headers=foreign).status_code == 403
    enable(client, a, owner)
    with monkeypatch.context() as change:
        from src.core.services.seller_memberships import ROLE_OPERATIONS
        change.setitem(ROLE_OPERATIONS, "staff", ("catalog.read",))
        assert client.get(endpoint, params=params, headers=staff).status_code == 403
    current = state(client, a, staff)
    assert current["actions"] == ["content", "analyze", "edit"]
    assert current["reservations"] == dict(content="3000", analyze="5000", edit="5000")
    req = draft_body(current, params, fields=["description", "specifications"])
    assert client.post(endpoint + "/drafts", headers=foreign, json=req).status_code == 403
    assert client.post(endpoint + "/drafts", headers=staff, json={**req, "expected_version": "0" * 64}).status_code == 409
    invalid = client.post(endpoint + "/drafts", headers=staff, json={**req, "instruction": "x" * 501})
    assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "catalog_ai_invalid_input"
    assert "xxx" not in invalid.text and not calls
    initial = client.get(shop + "/catalog/detail", headers=owner, params=params).json()
    replies.append(response({"description": "Описание **черновика**", "specifications": [{"name": "Цвет", "value": "Синий"}]}))
    created = client.post(endpoint + "/drafts", headers=staff, json=req)
    assert created.status_code == 200 and created.headers["Cache-Control"] == "no-store", created.text
    draft = created.json()
    assert set(draft) == {"draft_id", "version", "external_id", "action", "description", "specifications",
                          "photo_id", "alt", "image_base64", "tokens"}
    assert draft["tokens"] == "480" and draft["image_base64"] is None
    assert client.get(shop + "/catalog/detail", headers=owner, params=params).json() == initial
    assert client.post(endpoint + "/drafts", headers=staff, json=req).json() == draft
    assert client.post(endpoint + "/drafts", headers=staff, json={**req, "instruction": "Другое"}).status_code == 409
    assert client.get(f"/api/v1/catalog/products/{a}-sku", headers={"Host": "a.example.test"}).json()["description_md"] is None
    usage, budget = consumed(a)
    assert usage == {"tokens": "480", "cost_microrubles": "42500", "gitsell_credits": "17", "unpriced_events": "0"}
    assert budget.reserved == 0 and consumed(b)[0]["tokens"] == "0"
    assert publish(client, endpoint, draft, owner, description="Чужой черновик").status_code == 404
    with session_scope(tenant_id=a) as session:
        actor_db(session, a)
        assert session.scalar(text("SELECT count(*) FROM catalog_ai_drafts")) == 0
    enable(client, a, owner, blocks=())
    assert publish(client, endpoint, draft, staff, description="После отзыва").status_code == 403
    enable(client, a, owner)
    body = {"description": "Проверенное описание", "specifications": [{"name": "Цвет", "value": "Синий"}]}
    assert publish(client, endpoint, draft, staff, **body).json() == {"applied": True}
    assert publish(client, endpoint, draft, staff, **body).json() == {"applied": True}
    assert publish(client, endpoint, draft, staff, description="Иная версия").status_code == 409
    public = client.get(f"/api/v1/catalog/products/{a}-sku", headers={"Host": "a.example.test"}).json()
    assert public["description_md"] == "Проверенное описание" and public["specifications"]["Цвет"] == "Синий"
    assert len(calls) == 2


def test_catalog_ai_photo_alt_survives_manual_reorder_and_rejects_replaced_bytes(catalog_assistant, proxy):
    client, a, _, owner, _, _, media = catalog_assistant
    calls, replies, _ = proxy
    shop, endpoint, params = paths(a)
    enable(client, a, owner)
    first = upload(client, a, owner)["photos"][0]
    current = state(client, a, owner)
    assert current["photo_ids"] == [first["id"]]
    req = draft_body(current, params, action="analyze", photo_id=first["id"], fields=["alt"])
    denied = client.post(endpoint + "/drafts", headers=owner, json={**req, "photo_id": "0" * 64})
    assert denied.status_code == 422 and not calls
    replies.append(response({"alt": "Синяя вещь на светлом фоне"}, tokens=330, credits=4))
    review = client.post(endpoint + "/drafts", headers=owner, json=req)
    assert review.status_code == 200, review.text
    draft = review.json()
    assert draft["alt"] == "Синяя вещь на светлом фоне"
    assert b"private-metadata" not in calls[-1].content
    public_url = f"/api/v1/catalog/products/{a}-sku"
    public = client.get(public_url, headers={"Host": "a.example.test"}).json()
    assert "alt" not in public["gallery"][0]
    assert publish(client, endpoint, draft, owner, alt="Синяя вещь").json() == {"applied": True}
    assert client.get(shop + "/catalog/detail", params=params, headers=owner).json()["gallery"]["photos"][0]["alt"] == "Синяя вещь"
    new_gallery = upload(client, a, owner, photo(color=(90, 45, 28)))
    first_item, second_item = new_gallery["photos"]
    assert first_item["alt"] == "Синяя вещь" and "alt" not in second_item
    reorder = client.patch(shop + "/catalog/gallery", params=params, headers=owner, json={
        "expected_version": new_gallery["version"], "photo_ids": [second_item["id"], first_item["id"]],
    })
    assert reorder.status_code == 200, reorder.text
    assert reorder.json()["photos"] == [second_item, first_item]
    assert [item.get("alt") for item in client.get(public_url, headers={"Host": "a.example.test"}).json()["gallery"]] == [None, "Синяя вещь"]
    current = state(client, a, owner)
    latest = draft_body(current, params, action="analyze", photo_id=first["id"], fields=["alt"])
    replies.append(response({"alt": "Новая подпись"}))
    drafted = client.post(endpoint + "/drafts", headers=owner, json=latest).json()
    changed = media / first_item["preview_url"].split("/media/", 1)[1]
    changed.write_bytes(photo(color=(1, 2, 3)))
    assert publish(client, endpoint, drafted, owner, alt="Подпись к заменённому фото").status_code == 409


def test_catalog_ai_generation_recovers_on_free_without_second_paid_request(catalog_assistant, proxy, monkeypatch):
    client, a, b, owner, foreign, _, media = catalog_assistant
    calls, replies, _ = proxy
    _, endpoint, params = paths(a)
    monkeypatch.setenv("SAAS_AI_PRO_TOKENS_PER_MONTH", "100000")
    assign_plan(client, a, "pro")
    enable(client, a, owner)
    info = state(client, a, owner)
    assert info["actions"] == ["content", "analyze", "edit", "generate"]
    assert info["reservations"]["generate"] == "6000"
    req = draft_body(info, params, action="generate", instruction="Иллюстрация на нейтральном фоне")
    event_id = generation_event_id(a, req["request_id"])
    replies.extend((httpx.ReadTimeout("synthetic loss"), httpx.Response(202, json={"status": "processing"})))
    failed = client.post(endpoint + "/drafts", headers=owner, json=req)
    assert failed.status_code == 502 and consumed(a)[1].reserved == 6000
    assert not list(media.rglob("*.webp"))
    assign_plan(client, a, "free")
    assert "generate" not in state(client, a, owner)["actions"]
    denied = client.post(endpoint + "/drafts", headers=owner, json={**req, "request_id": str(uuid4())})
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "catalog_ai_disabled"
    assert client.post(endpoint + "/drafts", headers=foreign, json=req).status_code == 403
    enable(client, a, owner, blocks=())
    assert client.post(endpoint + "/drafts", headers=owner, json=req).status_code == 403
    enable(client, a, owner)
    assert len(calls) == 3 and consumed(b)[0]["tokens"] == "0"
    with session_scope(tenant_id=a) as session:
        actor_db(session, a)
        session.execute(text("UPDATE catalog_ai_drafts SET recover_after = clock_timestamp() - interval '1 second'"))
    replies.append(httpx.Response(200, json=receipt(event_id)))
    answer = client.post(endpoint + "/drafts", headers=owner, json=req)
    assert answer.status_code == 200, answer.text
    recovered = answer.json()
    private_photo = base64.b64decode(recovered["image_base64"], validate=True)
    with Image.open(BytesIO(private_photo)) as image:
        assert image.format == "WEBP" and "exif" not in image.info
    assert recovered["tokens"] == "320" and recovered["alt"] is None
    assert [call.method for call in calls] == ["POST", "POST", "GET", "GET"]
    assert calls[-1].url.path == "/api/v1/images/generations/by-request/" + event_id
    assert client.post(endpoint + "/drafts", headers=owner, json=req).json() == recovered
    assert consumed(a)[1].reserved == 0 and consumed(a)[0]["tokens"] == "320"
    assert not list(media.rglob("*.webp"))
    assert publish(client, endpoint, recovered, owner, add_image=True, alt="Иллюстрация").json() == {"applied": True}
    assert publish(client, endpoint, recovered, owner, add_image=True, alt="Иллюстрация").json() == {"applied": True}
    assert len(list(media.rglob("*.webp"))) == 1
    gallery = client.get(f"/api/v1/catalog/products/{a}-sku", headers={"Host": "a.example.test"}).json()["gallery"]
    assert len(gallery) == 1 and gallery[0]["alt"] == "Иллюстрация"


def test_catalog_ai_enterprise_ready_generation_survives_downgrade(catalog_assistant, proxy, monkeypatch):
    client, a, _, owner, _, _, _ = catalog_assistant
    calls, replies, _ = proxy
    _, endpoint, params = paths(a)
    assign_plan(client, a, "enterprise")
    enable(client, a, owner)
    monkeypatch.setenv("SAAS_AI_ENTERPRISE_TOKENS_PER_MONTH", "0")
    current = state(client, a, owner)
    assert current["actions"] == [] and current["reservations"] == {}
    req = draft_body(current, params, action="generate")
    assert client.post(endpoint + "/drafts", headers=owner, json=req).status_code == 403 and not calls
    monkeypatch.setenv("SAAS_AI_ENTERPRISE_TOKENS_PER_MONTH", "100000")
    assert state(client, a, owner)["reservations"]["generate"] == "6000"
    replies.append(httpx.Response(200, json=receipt(generation_event_id(a, req["request_id"]))))
    ready = client.post(endpoint + "/drafts", headers=owner, json=req)
    assert ready.status_code == 200 and ready.json()["image_base64"]
    assign_plan(client, a, "free")
    assert "generate" not in state(client, a, owner)["reservations"]
    assert client.post(endpoint + "/drafts", headers=owner, json=req).json() == ready.json()
    assert publish(client, endpoint, ready.json(), owner, add_image=True).json() == {"applied": True}
    assert consumed(a)[0]["tokens"] == "320" and consumed(a)[1].reserved == 0
    assert [call.url.path for call in calls] == ["/api/ai-proxy/privacy/check-text", "/api/v1/bounded/images/generations"]


def test_catalog_ai_free_can_edit_a_copy_using_local_vision(catalog_assistant, proxy, monkeypatch):
    client, a, _, owner, _, _, _ = catalog_assistant
    calls, replies, _ = proxy
    _, endpoint, params = paths(a)
    enable(client, a, owner)
    local_vision(monkeypatch)
    image = upload(client, a, owner)["photos"][0]
    current = state(client, a, owner)
    replies.append(chat_reply({"alt": "Товар", "crop": [0, 0, 100, 100], "brightness": 110,
                               "contrast": 100, "max_side": 128}, tokens=74))
    req = draft_body(current, params, action="edit", photo_id=image["id"])
    result = client.post(endpoint + "/drafts", headers=owner, json=req)
    assert result.status_code == 200 and result.json()["image_base64"] and result.json()["photo_id"] == image["id"]
    assert state(client, a, owner) == current
    assert consumed(a)[0] == {"tokens": "74", "cost_microrubles": "0", "gitsell_credits": "0", "unpriced_events": "1"}
    assert [call.url.path for call in calls] == ["/api/ai-proxy/privacy/check-text", "/v1/chat/completions"]


def test_catalog_ai_keeps_on_prem_budget_behavior(catalog_assistant, proxy, monkeypatch):
    client, a, _, owner, _, _, _ = catalog_assistant
    calls, _, _ = proxy
    _, endpoint, params = paths(a)
    enable(client, a, owner)
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
    current = state(client, a, owner)
    assert not current["enabled"] and current["actions"] == [] and current["reservations"] == {}
    result = client.post(endpoint + "/drafts", headers=owner, json=draft_body(current, params, action="generate"))
    assert result.status_code == 403 and result.json()["error"]["code"] == "catalog_ai_disabled" and not calls


def test_catalog_ai_privacy_receipt_releases_budget_and_uncertain_text_does_not(catalog_assistant, proxy, monkeypatch):
    client, a, _, owner, _, _, _ = catalog_assistant
    calls, replies, _ = proxy
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "5000")
    _, endpoint, params = paths(a)
    enable(client, a, owner)
    image = upload(client, a, owner)["photos"][0]
    current = state(client, a, owner)
    text_request = draft_body(current, params)
    req = draft_body(current, params, action="analyze", photo_id=image["id"])
    proxy_id = uuid4().hex
    replies.append(httpx.Response(422, headers={"X-Request-ID": proxy_id}, json={"error": {
        "code": "provider_privacy_blocked", "stage": "media_policy", "upstream_called": False, "request_id": proxy_id,
    }}))
    blocked = client.post(endpoint + "/drafts", headers=owner, json=req)
    assert blocked.status_code == 422 and blocked.json()["error"]["code"] == "catalog_ai_privacy_blocked"
    assert "upstream_called" not in blocked.text and consumed(a)[1].reserved == 0
    assert client.post(endpoint + "/drafts", headers=owner, json=req).status_code == 422
    assert len(calls) == 2
    replies.append(httpx.ReadTimeout("synthetic timeout"))
    unknown = client.post(endpoint + "/drafts", headers=owner, json=text_request)
    assert unknown.status_code == 502 and consumed(a)[1].reserved == 3000
    assert client.post(endpoint + "/drafts", headers=owner, json=text_request).status_code == 502
    assert len(calls) == 4
    exhausted = client.post(endpoint + "/drafts", headers=owner, json={**text_request, "request_id": str(uuid4())})
    assert exhausted.status_code == 429 and exhausted.json()["error"]["code"] == "ai_token_limit_reached"
    assert "remaining" not in exhausted.text and len(calls) == 4


def test_catalog_ai_database_claim_and_expiry_prevent_duplicate_model_calls(catalog_assistant, monkeypatch):
    client, a, b, owner, _, _, _ = catalog_assistant
    _, endpoint, params = paths(a)
    enable(client, a, owner)
    req = draft_body(state(client, a, owner), params, fields=["description"])
    started, release = Event(), Event()
    calls = []

    async def stalled(**work):
        calls.append(work["event_id"])
        started.set()
        assert await anyio.to_thread.run_sync(release.wait, 15)
        return provider.ProviderResult("Факт", [], None, None, 100, 1)

    monkeypatch.setattr(provider, "request_draft", stalled)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, endpoint + "/drafts", headers=owner, json=req)
        try:
            assert started.wait(10)
            retry = client.post(endpoint + "/drafts", headers=owner, json=req)
            assert retry.status_code == 409 and retry.json()["error"]["code"] == "catalog_ai_request_pending"
        finally:
            release.set()
        assert first.result().status_code == 200
    assert len(calls) == 1
    with session_scope(tenant_id=a) as session:
        actor_db(session, a)
        session.execute(text("UPDATE catalog_ai_drafts SET expires_at = clock_timestamp() - interval '1 second'"))
    with session_scope(tenant_id=b) as session:
        assert catalog_ai_drafts.cleanup_expired_drafts(session, b) == 0
    with session_scope(tenant_id=a) as session:
        assert catalog_ai_drafts.cleanup_expired_drafts(session, a) == 1
    expired = client.post(endpoint + "/drafts", headers=owner, json=req)
    assert expired.status_code == 409 and expired.json()["error"]["code"] == "catalog_ai_draft_expired"
    assert len(calls) == 1 and consumed(a)[0]["tokens"] == "100"


def test_catalog_ai_unpriced_local_usage_keeps_zero_gitsell_credits(catalog_assistant, proxy, monkeypatch):
    client, a, _, owner, _, _, _ = catalog_assistant
    calls, replies, _ = proxy
    shop, endpoint, params = paths(a)
    enable(client, a, owner)
    image = upload(client, a, owner)["photos"][0]
    local_vision(monkeypatch)
    monkeypatch.delenv("AI_ASSISTANT_PROVIDER_KEY")
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "5000")
    event = uuid4()
    ai_budget.reserve_budget(a, ai_budget.ReservationRequest(event_id=event, max_tokens=5000))
    ai_budget.settle_model_usage(a, event, tokens=5000, gitsell_credits=0)
    local = state(client, a, owner)
    assert local["actions"] == ["analyze", "edit"]
    req = draft_body(local, params, action="analyze", photo_id=image["id"], fields=["alt"])
    assert client.post(endpoint + "/drafts", headers=owner, json=req).status_code == 429
    buy_ai_pack(client, a, owner, monkeypatch)
    replies.append(chat_reply({"alt": "Товар на светлом фоне"}, tokens=74))
    result = client.post(endpoint + "/drafts", headers=owner, json=req)
    assert result.status_code == 200 and result.json()["tokens"] == "74"
    assert client.post(endpoint + "/drafts", headers=owner, json=req).json() == result.json()
    assert consumed(a)[0] == {"tokens": "5074", "cost_microrubles": "0", "gitsell_credits": "0", "unpriced_events": "1"}
    summary = client.get(shop + "/hosting", headers=owner).json()
    assert summary["assistant_details"]["pack_remaining"] == "499926"
    assert [call.url.path for call in calls] == ["/api/ai-proxy/privacy/check-text", "/v1/chat/completions"]
    with session_scope(tenant_id=a) as session:
        event = session.execute(text("""
            SELECT cost_known, gitsell_credits, tokens, gitsell_microrubles_per_credit
            FROM ai_usage_events WHERE event_id=:event
        """), {"event": UUID(result.json()["draft_id"])}).one()
        assert event == (False, 0, 74, None)


@pytest.mark.parametrize("invalid_description", [24, "Bag\nDescription: []\nSpecifications: []"])
def test_catalog_ai_paid_invalid_output_and_apply_version_conflict(catalog_assistant, proxy, invalid_description):
    client, a, _, owner, _, _, _ = catalog_assistant
    calls, replies, _ = proxy
    shop, endpoint, params = paths(a)
    enable(client, a, owner)
    latest = state(client, a, owner)
    req = draft_body(latest, params, fields=["description"])
    replies.append(response({"description": invalid_description}, tokens=72, credits=2))
    invalid = client.post(endpoint + "/drafts", headers=owner, json=req)
    assert invalid.status_code == 502 and invalid.json()["error"]["code"] == "catalog_ai_invalid_output"
    usage, budget = consumed(a)
    assert usage == {"tokens": "72", "cost_microrubles": "5000", "gitsell_credits": "2", "unpriced_events": "0"}
    assert budget.reserved == 0
    assert client.post(endpoint + "/drafts", headers=owner, json=req).status_code == 502
    assert consumed(a)[0] == usage and len(calls) == 2
    replies.append(response({"description": "Описание"}, tokens=26, credits=1))
    reply = client.post(endpoint + "/drafts", headers=owner, json={**req, "request_id": str(uuid4())})
    assert reply.status_code == 200, reply.text
    manual = client.put(shop + "/catalog", headers=owner, json={**params, "title": "Исправленное имя"})
    assert manual.status_code == 200, manual.text
    assert publish(client, endpoint, reply.json(), owner, description="Устаревший текст").status_code == 409
    assert len(calls) == 4


def test_catalog_ai_source_must_be_a_managed_photo_of_the_shop(catalog_assistant, proxy):
    from src.core.catalog_media import catalog_photo_id
    from src.core.media_scope import media_prefix

    client, a, b, owner, _, _, _ = catalog_assistant
    calls, _, _ = proxy
    _, endpoint, params = paths(a)
    enable(client, a, owner)
    urls = ["https://outside.example.test/remote.jpg", f"/media/{media_prefix(b)}other.png"]
    with session_scope(tenant_id=a) as session:
        session.execute(text("UPDATE products SET images = CAST(:src AS jsonb) WHERE tenant_id=:tenant"),
                        {"src": json.dumps(urls), "tenant": a})
    current = state(client, a, owner)
    assert current["photo_ids"] == []
    for url in urls:
        req = draft_body(current, params, action="analyze", photo_id=catalog_photo_id(url))
        denied = client.post(endpoint + "/drafts", headers=owner, json=req)
        assert denied.status_code == 422 and denied.json()["error"]["code"] == "catalog_ai_photo_unavailable"
    assert not calls and consumed(a)[1].reserved == 0


def test_s3_source_reader_bounds_the_stream_and_uses_its_object_key():
    from types import SimpleNamespace
    from src.core.s3_client import S3MediaClient

    adapter = object.__new__(S3MediaClient)
    adapter.bucket = "synthetic-media"
    body = BytesIO(b"12345")
    requests = []

    def get_object(**request):
        requests.append(request)
        return {"Body": body}

    adapter.s3_client = SimpleNamespace(get_object=get_object)
    with pytest.raises(ValueError, match="read limit"):
        adapter.read_object("tenants/store/image.webp", 3)
    assert requests == [{"Bucket": "synthetic-media", "Key": "tenants/store/image.webp", "Range": "bytes=0-3"}]
    assert body.closed
