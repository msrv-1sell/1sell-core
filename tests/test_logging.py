import json
import logging

from fastapi.testclient import TestClient

from src.core.app import create_app


def test_json_logging_with_trace_id(monkeypatch, capsys, caplog, preserve_logging):
    monkeypatch.setenv("JSON_LOGGING", "1")
    # TestClient shares stdout with Core and can use httpx2 as its client transport.
    caplog.set_level(logging.WARNING, logger="httpx2")
    app = create_app()

    @app.post("/logging-test/{order_ref}")
    def echo_status(order_ref: str, order: dict):
        return {"ok": True}

    client = TestClient(app)
    response = client.post(
        "/logging-test/private-order?token=private-query",
        json={"buyer": "private-buyer", "items": ["private-item"]},
        headers={"X-Request-Id": "abc-123", "X-API-Key": "private-key"},
    )
    assert response.status_code == 200
    assert response.headers["X-Request-Id"] == "abc-123"

    output = capsys.readouterr().out
    entries = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    [entry] = [entry for entry in entries if entry["logger"] == "app.http"]
    assert entry["path"] == "/logging-test/{order_ref}"
    assert entry["trace_id"] == "abc-123"
    assert entry["status"] == 200
    assert entry["duration_ms"] >= 0
    assert "client_ip" in entry
    assert "user_agent" in entry
    assert "private-" not in output
