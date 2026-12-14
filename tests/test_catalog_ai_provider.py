"""No database, model, provider tokens or network required."""

import base64
import hashlib
import json
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from PIL import Image, ImageStat

from src.core.services import catalog_ai_provider as provider

pytestmark = pytest.mark.asyncio


def photo(size=(200, 120), color=(100, 100, 100), fmt="PNG"):
    image = Image.new("RGB", size, color)
    exif = Image.Exif()
    exif[270] = "private-metadata"
    output = BytesIO()
    image.save(output, format=fmt, exif=exif)
    return output.getvalue()


def response(fields, tokens=480, credits=17):
    return httpx.Response(200, json={
        "status": "completed", "usage": {"total_tokens": tokens},
        "output": [{"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": json.dumps(fields)},
        ]}],
    }, headers={"X-Gitsell-Tokens-Spent": str(credits)})


def receipt(key, raw=None):
    raw = raw if raw is not None else photo()
    return {
        "status": "succeeded", "request_key": key, "billed_gt": 320, "usage_tokens_charged": 320,
        "usage": {"total_tokens": 320}, "data": [{"b64_json": base64.b64encode(raw).decode()}],
        "artifact": {"status": "available", "size_bytes": len(raw), "mime_type": "image/png",
                     "sha256": hashlib.sha256(raw).hexdigest()},
    }


@pytest.fixture
def proxy(monkeypatch):
    monkeypatch.delenv("AI_ASSISTANT_TEXT_SCREENING", raising=False)
    monkeypatch.delenv("AI_CATALOG_VISION_BACKEND", raising=False)
    monkeypatch.delenv("AI_CATALOG_LOCAL_VISION_PORT", raising=False)
    for name, value in {
        "AI_CATALOG_ENABLED": "1", "AI_ASSISTANT_PROVIDER_KEY": "synthetic-only",
        "AI_ASSISTANT_PROVIDER_URL": "http://127.0.0.1:39124/api/v1",
        "AI_ASSISTANT_MODEL": "test-text", "AI_CATALOG_VISION_MODEL": "test-vision",
        "AI_CATALOG_IMAGE_MODEL": "gemini-2.5-flash-image", "AI_CATALOG_IMAGE_RESERVATION_TOKENS": "6000",
    }.items():
        monkeypatch.setenv(name, value)

    calls = []
    replies = []

    def handle(request):
        calls.append(request)
        assert request.url.host == "127.0.0.1"
        if request.url.path == "/api/ai-proxy/privacy/check-text":
            assert "Authorization" not in request.headers
            text = json.loads(request.content)["text"]
            return httpx.Response(200, json={"masked_text": text.replace("hidden", "filtered"),
                                            "foreign_transfer": "forbidden" in text},
                                  headers={"Set-Cookie": "privacy=session; Path=/"})
        if request.url.port == 39080:
            assert "Authorization" not in request.headers and "Cookie" not in request.headers
        else:
            assert request.headers["Authorization"] == "Bearer synthetic-only"
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(handle)))
    kwargs = {"action": "content", "event_id": uuid4(), "instruction": "hidden", "context": {"name": "Товар"},
                  "fields": [], "photo": None}
    return calls, replies, kwargs


async def test_gates_and_reservations(proxy, monkeypatch):
    calls, _, kwargs = proxy
    assert {a: provider.reservation_tokens(a) for a in provider.available_actions()} == {
        "content": 3000, "analyze": 5000, "edit": 5000, "generate": 6000,
    }
    for value in ("0", "", "-1", "1.5", "100000001", "1" * 10000):
        monkeypatch.setenv("AI_CATALOG_IMAGE_RESERVATION_TOKENS", value)
        assert "generate" not in provider.available_actions()
    monkeypatch.setenv("AI_CATALOG_IMAGE_RESERVATION_TOKENS", "100000000")
    monkeypatch.setenv("AI_CATALOG_IMAGE_MODEL", "unbounded")
    monkeypatch.delenv("AI_CATALOG_VISION_MODEL")
    assert provider.available_actions() == ["content"]
    for url in ("http://example.test/api/v1", "https://key@example.test/api/v1", "https://test/api/v1?key=x"):
        monkeypatch.setenv("AI_ASSISTANT_PROVIDER_URL", url)
        assert provider.available_actions() == []
    monkeypatch.delenv("AI_ASSISTANT_PROVIDER_URL")
    monkeypatch.delenv("AI_CATALOG_ENABLED")
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**kwargs)
    assert (error.value.code, error.value.tokens, error.value.credits) == ("catalog_ai_disabled", 0, 0)
    assert not calls


async def test_content_only_screened_bounded_context_and_accounting(proxy, caplog):
    calls, replies, kwargs = proxy
    kwargs["context"].update(description="Большое описание" * 1000, specifications=[
        {"name": f"Размер {i}", "value": "ш" * 120} for i in range(20)])
    proposed = {"description": "Синий рюкзак", "specifications": [{"name": "Цвет", "value": "Синий"}]}
    replies.append(response(proposed))
    draft = await provider.request_draft(**kwargs)
    assert draft.description == proposed["description"] and draft.specifications == proposed["specifications"]
    assert draft.image is draft.alt is None
    assert (draft.tokens, draft.credits) == (480, 17)
    assert len(calls) == 2 and calls[1].url.path == "/api/v1/responses"
    assert calls[1].headers["X-Request-ID"] == str(kwargs["event_id"])
    body = json.loads(calls[1].content)
    assert body["store"] is False and body["text"]["format"]["strict"]
    assert body["text"]["format"]["schema"]["required"] == ["description", "specifications"]
    assert len(calls[1].content) + body["max_output_tokens"] + 192 <= 3000
    assert "filtered" in calls[1].content.decode() and "hidden" not in calls[1].content.decode()
    assert "hidden" not in caplog.text and "synthetic-only" not in caplog.text


@pytest.mark.parametrize("change", [
    {"context": {"name": "Товар", "price": "324"}}, {"fields": ["alt"]}, {"fields": ["price"]},
    {"fields": ["description", "description"]}, {"instruction": "!" * 501},
    {"action": "analyze"}, {"action": "analyze", "photo": b"not an image"},
    {"action": "analyze", "photo": "https://example.test/p.png"},
    {"action": "edit", "photo": b"x" * (900 * 1024 + 1)}, {"action": "generate", "photo": b"x"},
    {"action": "generate", "instruction": " "}, {"photo": b"not selected"},
])
async def test_invalid_input_never_sent(proxy, change):
    calls, _, kwargs = proxy
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**{**kwargs, **change})
    assert (error.value.code, error.value.tokens, error.value.credits) == ("catalog_ai_invalid_input", 0, 0)
    assert not calls


async def test_privacy_rejection_before_model(proxy):
    calls, _, kwargs = proxy
    kwargs["instruction"] = "forbidden"
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**kwargs)
    assert (error.value.tokens, error.value.credits) == (0, 0)
    assert len(calls) == 1


async def test_vision_only_selected_field_and_normalized_inline_copy(proxy):
    calls, replies, kwargs = proxy
    raw = photo((1400, 1050), fmt="JPEG")
    kwargs.update(action="analyze", fields=["alt"], photo=raw)
    replies.append(response({"alt": "Городской рюкзак"}, credits="missing"))
    draft = await provider.request_draft(**kwargs)
    assert draft.alt == "Городской рюкзак" and draft.credits is None
    assert draft.description is draft.image is None and not draft.specifications
    body = json.loads(calls[-1].content)
    text, image = body["input"][0]["content"]
    assert text["type"] == "input_text" and image["detail"] == "low"
    prefix, data = image["image_url"].split(",")
    assert prefix == "data:image/webp;base64"
    out = Image.open(BytesIO(base64.b64decode(data)))
    assert out.size == (512, 384) and not out.getexif()
    assert body["model"] == "test-vision"


async def test_edit_crop_brightness_contrast_downsize_preserve_original(proxy):
    _, replies, kwargs = proxy
    source = Image.new("RGB", (240, 160), "white")
    source.paste((50, 50, 50), (120, 0, 180, 160))
    source.paste((150, 150, 150), (180, 0, 240, 160))
    raw = BytesIO()
    source.save(raw, "PNG")
    kwargs.update(action="edit", photo=raw.getvalue())
    replies.append(response({"alt": "Рюкзак", "crop": [50, 0, 100, 100], "brightness": 120, "contrast": 150, "max_side": 80}))
    draft = await provider.request_draft(**kwargs)
    assert kwargs["photo"] == raw.getvalue()
    out = Image.open(BytesIO(draft.image))
    assert out.format == "WEBP" and out.size == (60, 80) and not out.getexif()
    assert out.getpixel((10, 40))[0] == pytest.approx(30, abs=4)
    assert out.getpixel((50, 40))[0] == pytest.approx(210, abs=4)
    assert ImageStat.Stat(out).mean[0] == pytest.approx(120, abs=3)
    assert draft.alt == "Рюкзак"


@pytest.mark.parametrize("change", [
    {"crop": [80, 0, 50, 100]}, {"crop": [-1, 0, 30, 50]}, {"brightness": True},
    {"contrast": 1000}, {"max_side": 40000}, {"url": "https://example.test/file"},
])
async def test_bad_edit_preserves_usage(proxy, change):
    _, replies, kwargs = proxy
    kwargs.update(action="edit", photo=photo())
    plan = {"alt": "Рюкзак", "crop": [0, 0, 100, 100], "brightness": 120, "contrast": 150, "max_side": 80}
    replies.append(response({**plan, **change}))
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**kwargs)
    assert (error.value.code, error.value.tokens, error.value.credits) == ("catalog_ai_invalid_output", 480, 17)


@pytest.mark.parametrize("content", [
    {"description": "Товар", "price": "100"}, {"description": "<script>private-output</script>"},
    {"description": "https://example.test/private-output"}, {"description": " "},
])
async def test_malformed_model_content_does_not_hide_paid_usage(proxy, content, caplog):
    _, replies, kwargs = proxy
    kwargs.update(fields=["description"])
    replies.append(response(content))
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**kwargs)
    assert (error.value.tokens, error.value.credits) == (480, 17)
    assert "private-output" not in caplog.text + str(error.value)


@pytest.mark.parametrize("tokens", [None, -1, True, 2**53])
async def test_invalid_usage_remains_unknown(proxy, tokens):
    _, replies, kwargs = proxy
    replies.append(response({}, tokens=tokens))
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**kwargs)
    assert error.value.tokens is None and error.value.credits == 17


@pytest.mark.parametrize("lost", [False, True])
async def test_image_receipt_max_units_no_repeat_post(proxy, lost):
    calls, replies, kwargs = proxy
    kwargs["action"] = "generate"
    key = str(kwargs["event_id"])
    if lost:
        replies.append(httpx.ReadTimeout("unknown"))
    replies.append(httpx.Response(200, json=receipt(key)))
    draft = await provider.request_draft(**kwargs)
    assert calls[1].url.path == "/api/v1/bounded/images/generations"
    assert calls[1].headers["X-Correlation-Id"] == key
    prompt = json.loads(calls[1].content)["prompt"]
    rules, data = prompt.split("\n", 1)
    assert "Never invent emblems, logos, text, brands or watermarks" in rules
    assert json.loads(data) == {"instruction": "filtered", "name": "Товар"}
    assert json.loads(calls[1].content) == {
        "model": "gemini-2.5-flash-image", "prompt": prompt,
        "n": 1, "response_format": "b64_json", "max_units": 6000,
    }
    assert len(calls) == (3 if lost else 2)
    if lost:
        assert calls[2].method == "GET" and calls[2].url.path == "/api/v1/images/generations/by-request/" + key
    assert draft.tokens == draft.credits == 320 and len(draft.image) <= 900 * 1024
    out = Image.open(BytesIO(draft.image))
    assert out.format == "WEBP" and not out.getexif()


async def test_unknown_or_corrupted_generation(proxy):
    calls, replies, kwargs = proxy
    kwargs["action"] = "generate"
    key = str(kwargs["event_id"])
    for status, reply, expected in [
        (404, {}, None), (200, receipt("wrong"), None),
        (200, receipt(key, b"not-image"), 320), (200, {**receipt(key), "usage_tokens_charged": 90}, None),
        (410, {**receipt(key), "data": []}, 320),
        (402, {"request_key": key, "status": "terminal_rejected", "billed_gt": 0, "usage_tokens_charged": 0}, 0),
    ]:
        replies.append(httpx.Response(status, json=reply))
        with pytest.raises(provider.ProviderError) as error:
            await provider.request_draft(**kwargs)
        assert error.value.tokens == expected and error.value.credits == expected
    assert len(calls) == 12


async def test_network_failure_unknown_no_duplicate_or_external_redirect(proxy):
    calls, replies, kwargs = proxy
    for result in (httpx.ReadTimeout("test"), httpx.Response(307, headers={"Location": "https://example.test"})):
        replies.append(result)
        with pytest.raises(provider.ProviderError) as error:
            await provider.request_draft(**kwargs)
        assert error.value.tokens is error.value.credits is None
    assert len(calls) == 4


async def test_long_cyrillic_instruction_and_context_stay_within_request_bound(proxy):
    calls, replies, kwargs = proxy
    kwargs.update(instruction="П" * 500, context={
        "name": "Пальто", "description": "Импортированное описание " * 400,
        "specifications": [{"name": "Цвет", "value": "Синий"}, {"name": "Размер", "value": "42"}]
        + [{"name": f"Размер {i}", "value": "В" * 500} for i in range(18)],
    })
    replies.append(response({"description": "Пальто", "specifications": []}))
    await provider.request_draft(**kwargs)
    body = json.loads(calls[1].content)
    sent = json.loads(body["input"][0]["content"][0]["text"])
    assert sent["instruction"] == kwargs["instruction"]
    assert sent["specifications"] == kwargs["context"]["specifications"][:2]
    assert len(calls[1].content) + 500 + 192 <= 3000


async def test_image_prompt_keeps_instructions_and_specs_within_3000_bytes(proxy):
    calls, replies, kwargs = proxy
    kwargs.update(action="generate", instruction="П" * 500, context={
        "name": "Сумка", "description": "Текст карточки " * 100,
        "specifications": [{"name": f"Размер {i}", "value": "В" * 500} for i in range(20)],
    })
    replies.append(httpx.Response(200, json=receipt(str(kwargs["event_id"]))))
    await provider.request_draft(**kwargs)
    prompt = json.loads(calls[-1].content)["prompt"]
    assert len(prompt.encode()) <= 3000
    rules, data = prompt.split("\n", 1)
    assert "emblems, logos, text, brands or watermarks" in rules
    data = json.loads(data)
    assert data["instruction"] == kwargs["instruction"] and data["name"] == kwargs["context"]["name"]
    assert data["specifications"] == kwargs["context"]["specifications"][:1]
    assert data["description"]


async def test_moving_images_never_sent(proxy):
    calls, _, kwargs = proxy
    raw = BytesIO()
    image = Image.new("RGB", (20, 20), "red")
    image.save(raw, "PNG", save_all=True, append_images=[Image.new("RGB", image.size, "blue")], duration=100)
    kwargs.update(action="analyze", photo=raw.getvalue())
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**kwargs)
    assert error.value.tokens == 0 and not calls


async def test_image_uncertain_post_get_pending_never_reposts(proxy):
    calls, replies, kwargs = proxy
    kwargs.update(action="generate")
    pending = {"request_key": str(kwargs["event_id"]), "status": "in_progress", "billed_gt": None}
    replies.extend([httpx.Response(202, json=pending), httpx.Response(200, json=pending)])
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**kwargs)
    assert error.value.tokens is error.value.credits is None
    assert [r.method for r in calls] == ["POST", "POST", "GET"]


@pytest.mark.parametrize("mode", [None, "provider"])
@pytest.mark.parametrize("change,expected", [
    ({}, 0), ({"upstream_called": True}, None), ({"upstream_called": 0}, None),
    ({"request_id": "unmatched"}, None), ({"code": "invalid_request_error"}, None),
    ({"stage": "egress"}, None),
])
async def test_confirmed_privacy_media_refusal_releases_only_unused_reservation(proxy, monkeypatch, mode, change, expected):
    calls, replies, kwargs = proxy
    if mode is not None:
        monkeypatch.setenv("AI_ASSISTANT_TEXT_SCREENING", mode)
    kwargs.update(action="analyze", photo=photo())
    receipt = {"request_id": uuid4().hex, "code": "provider_privacy_blocked",
               "stage": "media_policy", "upstream_called": False}
    replies.append(httpx.Response(422, headers={"X-Request-ID": receipt["request_id"]},
                                  json={"error": {**receipt, **change}}))
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**kwargs)
    assert error.value.tokens == expected and error.value.credits == expected
    assert len(calls) == (1 if mode == "provider" else 2)


def local_vision(monkeypatch):
    monkeypatch.setenv("AI_CATALOG_VISION_BACKEND", "local")
    monkeypatch.setenv("AI_CATALOG_LOCAL_VISION_PORT", "39080")


def chat_reply(content, *, tokens=380, finish="stop"):
    return httpx.Response(200, json={
        "usage": {"total_tokens": tokens},
        "choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": json.dumps(content)}}],
    }, headers={"X-Gitsell-Tokens-Spent": "999"})


@pytest.mark.parametrize("action,local,bad", [
    ("content", False, {"description": "Bag\nDescription: []\nSpecifications: []", "specifications": []}),
    ("content", False, {"description": "Сумка", "specifications": [{"name": "Цвет", "value": "[ ]"}]}),
    ("analyze", False, {"alt": "Alt: Blauva laukku, jossa on kantokahva ja etutasku."}),
    ("analyze", True, {"alt": "```text\nСиняя сумка\n```"}),
    ("edit", False, {"alt": "[ ]"}),
    ("edit", True, {"alt": "**Подпись:** Сумка"}),
])
async def test_rejects_text_artifacts_with_paid_usage(proxy, monkeypatch, action, local, bad):
    calls, replies, kwargs = proxy
    if local:
        local_vision(monkeypatch)
    kwargs.update(action=action, instruction="Brief", context={"name": "Bag"})
    if action in ("analyze", "edit"):
        kwargs["photo"] = photo()
    if action == "analyze":
        kwargs["fields"] = ["alt"]
    if action == "edit":
        bad = {**bad, "crop": [0, 0, 100, 100], "brightness": 100, "contrast": 100, "max_side": 128}
    replies.append(chat_reply(bad) if local else response(bad))
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**kwargs)
    assert error.value.code == "catalog_ai_invalid_output"
    assert (error.value.tokens, error.value.credits, error.value.local_inference) == (
        (380, 0, True) if local else (480, 17, False)
    )
    body = json.loads(calls[-1].content)
    rules = body["messages"][0]["content"] if local else body["instructions"]
    assert "language of the seller's instruction if clear, else the card's if clear, else Russian" in rules
    assert "Invent no facts" in rules and "natural prose" in rules


async def test_keeps_natural_text_and_real_specifications(proxy):
    _, replies, kwargs = proxy
    kwargs.update(instruction="Write the description in English.", context={"name": "Bag"})
    proposed = {"description": "Blue **bag** (size [M]).", "specifications": [{"name": "Colour", "value": "Blue"}]}
    replies.append(response(proposed))
    draft = await provider.request_draft(**kwargs)
    assert draft.description == proposed["description"] and draft.specifications == proposed["specifications"]


@pytest.mark.parametrize("backend,port", [
    ("local", ""), ("local", "22"), ("local", "65536"), ("local", "8000/path"),
    ("local", "39124"), ("local", "http://example.test"), ("local", "03000"),
    ("unknown", "39080"), ("gitsell", "39080"), ("", "39080"),
])
async def test_invalid_vision_profile_does_not_fall_back(proxy, monkeypatch, backend, port):
    calls, _, kwargs = proxy
    monkeypatch.setenv("AI_CATALOG_VISION_BACKEND", backend)
    monkeypatch.setenv("AI_CATALOG_LOCAL_VISION_PORT", port)
    assert provider.available_actions() == ["content", "generate"]
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**{**kwargs, "action": "analyze", "photo": photo()})
    assert error.value.tokens == 0 and not calls


@pytest.mark.parametrize("action", ["analyze", "edit"])
@pytest.mark.parametrize("has_key", [False, True])
async def test_local_vision_keeps_photo_and_proxy_credentials_separate(proxy, monkeypatch, action, has_key):
    calls, replies, kwargs = proxy
    local_vision(monkeypatch)
    if not has_key:
        monkeypatch.delenv("AI_ASSISTANT_PROVIDER_KEY")
        assert provider.available_actions() == ["analyze", "edit"]
    kwargs.update(action=action, photo=photo((1024, 512)), fields=["alt"] if action == "analyze" else [])
    result = {"alt": "Городской рюкзак"}
    if action == "edit":
        result.update(crop=[50, 0, 100, 100], brightness=105, contrast=100, max_side=128)
    replies.append(chat_reply(result))
    draft = await provider.request_draft(**kwargs)
    assert draft.local_inference and draft.tokens == 380 and draft.credits == 0
    assert draft.alt == result["alt"] and bool(draft.image) == (action == "edit")
    if draft.image:
        assert Image.open(BytesIO(draft.image)).size == (128, 128)
    privacy, local = calls
    assert privacy.url.path == "/api/ai-proxy/privacy/check-text" and b"base64" not in privacy.content
    assert str(local.url) == "http://127.0.0.1:39080/v1/chat/completions"
    assert local.headers["X-Request-ID"] == str(kwargs["event_id"])
    body = json.loads(local.content)
    assert body["stream"] is body["store"] is False and body["max_tokens"] == 500
    assert body["response_format"]["json_schema"]["name"] == "catalog_" + action
    text, image = body["messages"][1]["content"]
    assert "filtered" in text["text"] and "hidden" not in text["text"]
    prefix, data = image["image_url"]["url"].split(",")
    assert prefix == "data:image/webp;base64"
    frame = Image.open(BytesIO(base64.b64decode(data)))
    assert frame.size == (512, 256) and not frame.getexif()


@pytest.mark.parametrize("failure,tokens", [
    (httpx.ConnectError("refused"), 0), (httpx.ReadTimeout("unknown"), None),
    (httpx.Response(307, headers={"Location": "https://example.test"}), None),
    (httpx.Response(503, json={"error": "unavailable"}), None),
    (chat_reply({"alt": "Рюкзак"}, tokens=True), None),
    (chat_reply({"alt": "Рюкзак"}, finish="length"), 380),
    (chat_reply({"unexpected": "value"}), 380),
])
async def test_local_vision_error_never_replays_or_sends_photo_to_proxy(proxy, monkeypatch, failure, tokens):
    calls, replies, kwargs = proxy
    local_vision(monkeypatch)
    replies.append(failure)
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**{**kwargs, "action": "analyze", "fields": ["alt"], "photo": photo()})
    assert error.value.local_inference and error.value.credits == 0 and error.value.tokens == tokens
    assert [r.url.path for r in calls] == ["/api/ai-proxy/privacy/check-text", "/v1/chat/completions"]


async def test_local_vision_needs_privacy_and_does_not_change_text_or_image_generation(proxy, monkeypatch):
    calls, replies, kwargs = proxy
    local_vision(monkeypatch)
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**{**kwargs, "action": "analyze", "instruction": "forbidden", "photo": photo()})
    assert not error.value.local_inference and error.value.tokens == 0 and len(calls) == 1
    replies.extend([response({"description": "Синий рюкзак"}), httpx.Response(200, json=receipt(str(kwargs["event_id"])))])
    content = await provider.request_draft(**{**kwargs, "fields": ["description"]})
    image = await provider.request_draft(**{**kwargs, "action": "generate"})
    assert not content.local_inference and not image.local_inference
    assert content.credits == 17 and image.credits == 320
    assert calls[2].url.path == "/api/v1/responses" and calls[4].url.path == "/api/v1/bounded/images/generations"


async def test_local_vision_requires_explicit_privacy_endpoint(proxy, monkeypatch):
    calls, _, kwargs = proxy
    local_vision(monkeypatch)
    monkeypatch.delenv("AI_ASSISTANT_PROVIDER_URL")
    monkeypatch.delenv("AI_ASSISTANT_PROVIDER_KEY")
    assert provider.available_actions() == []
    with pytest.raises(provider.ProviderError) as error:
        await provider.request_draft(**{**kwargs, "action": "analyze", "photo": photo()})
    assert error.value.code == "catalog_ai_disabled" and not calls


@pytest.mark.parametrize("mode", [None, "provider"])
@pytest.mark.parametrize("action,local", [
    ("content", False), ("analyze", False), ("edit", False), ("generate", False),
    ("analyze", True), ("edit", True),
])
async def test_catalog_text_screening_mode_for_every_action(proxy, monkeypatch, caplog, mode, action, local):
    calls, replies, kwargs = proxy
    if mode is not None:
        monkeypatch.setenv("AI_ASSISTANT_TEXT_SCREENING", mode)
    if local:
        local_vision(monkeypatch)
        monkeypatch.delenv("AI_ASSISTANT_PROVIDER_KEY")
    kwargs.update(action=action, instruction="hidden-synthetic-marker")
    if action in {"analyze", "edit"}:
        kwargs["photo"] = photo()
    if action == "content":
        data = {"description": "Описание", "specifications": []}
    elif action == "analyze":
        kwargs["fields"] = ["alt"]
        data = {"alt": "Подпись"}
    elif action == "edit":
        data = {"alt": "Подпись", "crop": [0, 0, 100, 100], "brightness": 100, "contrast": 100, "max_side": 128}
    else:
        data = receipt(str(kwargs["event_id"]))
    replies.append(httpx.Response(200, json=data) if action == "generate" else (
        chat_reply(data) if local else response(data)
    ))

    result = await provider.request_draft(**kwargs)
    expected_paths = [] if mode == "provider" else ["/api/ai-proxy/privacy/check-text"]
    model_path = {"generate": "/api/v1/bounded/images/generations"}.get(action, "/api/v1/responses")
    if local:
        model_path = "/v1/chat/completions"
    assert [str(call.url.path) for call in calls] == [*expected_paths, model_path]
    assert all(call.method == "POST" for call in calls)
    model_payload = calls[-1].content.decode()
    sent, skipped = ("hidden", "filtered") if mode == "provider" else ("filtered", "hidden")
    assert f"{sent}-synthetic-marker" in model_payload and f"{skipped}-synthetic-marker" not in model_payload
    assert "private-metadata" not in model_payload
    assert "-synthetic-marker" not in caplog.text
    assert (result.tokens, result.credits) == ((380, 0) if local else (320, 320) if action == "generate" else (480, 17))
    assert result.local_inference is local
