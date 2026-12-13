import json
import logging
import time

from fastapi.testclient import TestClient

from src.core.app import create_app


def test_slow_requests_logged(monkeypatch, capsys, caplog, preserve_logging):
    monkeypatch.setenv("JSON_LOGGING", "1")
    monkeypatch.setenv("SLOW_REQUEST_MS", "10")
    caplog.set_level(logging.WARNING, logger="httpx2")
    app = create_app()

    @app.get("/slow-test/{order_ref}")
    def slow(order_ref: str):
        time.sleep(0.02)
        return {"ok": True}

    client = TestClient(app)
    response = client.get("/slow-test/private-order?token=private-query")
    assert response.status_code == 200

    output = capsys.readouterr().out
    entries = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    [entry] = [entry for entry in entries if entry["logger"] == "app.slow"]
    assert entry["message"] == "slow_request"
    assert entry["path"] == "/slow-test/{order_ref}"
    assert entry["trace_id"] == response.headers["X-Request-Id"]
    assert entry["duration_ms"] >= 10
    assert "private-" not in output
