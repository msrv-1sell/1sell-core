import hashlib
import json
import logging
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, field_validator
import pytest

from src.core.app import create_app
from src.core.api.errors import register_error_handlers
from src.core.db import session_scope
from src.core.logging import TraceLoggingMiddleware
from src.core.repositories.batch import BatchRepository
from test_saas_self_service import account, saas, shop


def build_app():
    app = FastAPI()

    @app.get("/boom")
    def boom():  # noqa: ANN201 - FastAPI infers
        raise HTTPException(status_code=404, detail="not_found")

    @app.get("/crash")
    def crash():  # noqa: ANN201 - FastAPI infers
        raise RuntimeError("fail")

    register_error_handlers(app)
    app.add_middleware(TraceLoggingMiddleware)
    return app


def test_http_error_payload(caplog):
    app = build_app()
    client = TestClient(app)
    r = client.get("/boom")
    assert r.status_code == 404
    data = r.json()
    assert set(data.keys()) == {"error"}
    err = data["error"]
    assert err["code"] == "http_error"
    assert err["message"] == "not_found"
    assert "trace_id" in err
    assert ("app.http", logging.WARNING, "http_error") in caplog.record_tuples


def test_internal_error_payload():
    app = build_app()
    client = TestClient(app, raise_server_exceptions=False)
    r = client.get("/crash", headers={"X-Request-Id": "crash-test"})
    assert r.status_code == 500
    err = r.json()["error"]
    assert err["code"] == "internal_error"
    assert err["trace_id"] == "crash-test"


def test_nested_validation_keeps_only_declared_paths_and_safe_messages(caplog):
    class Item(BaseModel):
        qty: int
        email: str

        @field_validator("email")
        @classmethod
        def check_email(cls, value):
            raise ValueError(f"Invalid email: {value}")

    class Payload(BaseModel):
        model_config = ConfigDict(extra="forbid")

        items: list[Item]
        contacts: dict[str, Item]

    app = build_app()

    @app.post("/validation/{number}")
    def validate(payload: Payload, number: int, limit: int = 1):
        raise AssertionError("Invalid request reached the handler")

    caplog.set_level(logging.INFO)
    client = TestClient(app)
    request = client.post("/validation/secret-path", params={"limit": "secret-query"}, json={
        "items": [{"qty": "secret-quantity", "email": "secret-email@example.test"}],
        "contacts": {"secret-map-key": {"qty": 1, "email": "secret-contact@example.test"}},
        "secret-extra-key": "secret-extra-value",
    })
    assert request.status_code == 422
    payload = request.json()
    errors = payload["detail"]
    assert payload["error"]["code"] == "validation_error"
    assert errors == payload["error"]["details"]["errors"]
    assert {(tuple(item["loc"]), item["type"]) for item in errors} == {
        (("path", "number"), "int_parsing"),
        (("query", "limit"), "int_parsing"),
        (("body", "items", 0, "qty"), "int_parsing"),
        (("body", "items", 0, "email"), "value_error"),
        (("body", "contacts", "*", "email"), "value_error"),
        (("body", "*"), "extra_forbidden"),
    }
    assert all(set(error) == {"loc", "msg", "type"} for error in errors)
    malformed = client.post("/validation/1", content='{"auth":"secret-json"',
                            headers={"Content-Type": "application/json"})
    assert malformed.status_code == 422
    error, = malformed.json()["detail"]
    assert error["type"] == "json_invalid" and error["loc"][0] == "body"
    assert isinstance(error["loc"][1], int)
    logged = repr([record.__dict__ for record in caplog.records if record.name == "app.http"])
    assert "secret-" not in request.text + malformed.text + logged


def test_seller_and_buyer_receive_safe_field_errors(saas):
    client, *_ = saas
    owner = account(saas, "owner")
    store = shop(saas, "shop", owner)
    seller = client.patch(f"/api/v1/seller/shops/{store['tenant_id']}/catalog/gallery", headers=owner,
                          params={"external_id": "record"}, json={
                              "expected_version": "private-version-marker", "media_ids": ["private-photo-marker"],
                          })
    assert seller.status_code == 422
    assert {tuple(row["loc"]) for row in seller.json()["detail"]} == {
        ("body", "expected_version"), ("body", "media_ids", 0),
    }
    buyer = client.post("/api/v1/orders", headers={"Host": store["hostname"]}, json={
        "items": [{"offer_id": "offer", "qty": "private-qty-marker"}], "guest_email": "private-mail@example.test",
    })
    assert buyer.status_code == 422
    error, = buyer.json()["detail"]
    assert error["loc"] == ["body", "items", 0, "qty"] and error["type"] == "float_parsing"
    assert "private-" not in buyer.text + seller.text


@pytest.mark.parametrize("operation,item,field", [
    ("products:batch", {"external_id": "external", "title": True, "description": "private-description"}, "title"),
    ("offers:batch", {"product_id": "product", "sku": True, "barcode": "private-barcode"}, "sku"),
])
def test_batch_validation_scrubs_fresh_errors_and_old_cached_replies(monkeypatch, operation, item, field):
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
    monkeypatch.setenv("API_KEYS", "")
    monkeypatch.delenv("TEST_TENANT_ID", raising=False)
    client = TestClient(create_app())
    tenant = "default"
    path = f"/api/v1/{operation}"
    fresh_key, old_key = uuid4().hex, uuid4().hex
    old_error = {"type": "string_type", "loc": [field], "msg": "private-message",
                 "input": {"token": "private-value"}, "ctx": {"error": "private-context"}}
    old_body = {"succeeded": 0, "failed": 1, "errors": [{
        "index": 0, "code": "validation_error", "message": "Invalid " + operation.split("s:", 1)[0],
        "details": {"errors": [old_error]},
    }]}
    body_hash = hashlib.sha256(json.dumps([item], sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":")).encode()).hexdigest()
    with session_scope(tenant_id=tenant) as session:
        BatchRepository(session, tenant, operation).save_replay(old_key, body_hash, json.dumps(old_body).encode())

    first = client.post(path, headers={"Idempotency-Key": fresh_key}, json=[item])
    second = client.post(path, headers={"Idempotency-Key": fresh_key}, json=[item])
    old = client.post(path, headers={"Idempotency-Key": old_key}, json=[item])
    assert first.status_code == second.status_code == old.status_code == 200
    assert first.json() == second.json() == old.json()
    row, = old.json()["errors"]
    assert row["index"] == 0 and row["code"] == "validation_error"
    assert row["details"]["errors"] == [{"loc": [field], "type": "string_type", "msg": "Input should be a valid string"}]
    assert "private-" not in first.text + second.text + old.text
