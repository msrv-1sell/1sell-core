import asyncio
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest


PROBE_PATH = "/api/v1/agent-checkout/logging-probe"
ADDRESS_PATH = "/api/v1/utils/address/suggest"
TOKEN = "fixture-query-token+@1"
ADDRESS = "fixture-query-address+@2"
ORDER_REF = "fixture-concrete-order-id"
COOKIE_KEY = "fixture_cookie_name"
COOKIE_VALUE = "fixture-cookie-value"
AUTH_VALUE = "fixture-auth-value"


# The subprocess exercises the real Core factory and middleware. The probe
# and the local address stub make query parsing observable without a database.
def create_logging_probe_app():
    from src.core.app import create_app
    from src.core.services import dadata_client

    class AddressStub:
        async def suggest_address(self, query, country, limit):
            return [dadata_client.AddressSuggestion(display=query, country=country)]

    dadata_client._dadata_client = AddressStub()
    app = create_app()

    @app.get(PROBE_PATH + "/{order_ref}")
    async def probe(order_ref: str, token: str):
        await asyncio.sleep(0.06)
        return {"order_ref": order_ref, "token": token}

    return app


@pytest.fixture(scope="session", autouse=True)
def setup_test_database():
    yield


@pytest.fixture(autouse=True)
def clean_database():
    yield


@pytest.fixture
def live_core(tmp_path, slow_request_ms, caplog):
    caplog.set_level(logging.WARNING, logger="httpx")
    env = {
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PATH": os.defpath,
        "PYTHONPATH": os.pathsep.join(str(Path(path).resolve()) for path in sys.path),
        "PYTHONDONTWRITEBYTECODE": "1",
        "ENV": "test",
        "INTEGRATION_ACCESS_MODE": "on-prem",
        "API_KEYS": "fixture-integration-key:read",
        "DB_HOST": str(tmp_path / "no-database"),
        "MEDIA_BACKEND": "local",
        "MEDIA_LOCAL_PATH": str(tmp_path / "media"),
        "JSON_LOGGING": "1",
        "SLOW_REQUEST_MS": str(slow_request_ms),
    }
    log_path = tmp_path / "uvicorn.log"
    with socket.socket() as listener, log_path.open("w") as log:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        process = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", f"{Path(__file__).stem}:create_logging_probe_app",
                "--factory", "--fd", str(listener.fileno()), "--access-log",
                "--log-level", "info", "--lifespan", "off",
            ],
            env=env, pass_fds=(listener.fileno(),), stdout=log, stderr=subprocess.STDOUT,
        )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:
            deadline = time.monotonic() + 15
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    if client.get("/healthz", timeout=0.25).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.05)
            else:
                pytest.fail(f"Core did not start. See {log_path}")
            yield client, log_path
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("slow_request_ms", [0, 25])
def test_json_logging_over_uvicorn_keeps_query_and_credentials_out_of_observability(
    live_core, slow_request_ms,
):
    client, log_path = live_core
    headers = {
        "Cookie": f"guest_token={COOKIE_VALUE}; {COOKIE_KEY}={COOKIE_VALUE}",
        "Authorization": f"Basic {AUTH_VALUE}",
    }
    query = {"token": TOKEN, "q": ADDRESS}
    response = client.get(
        f"{PROBE_PATH}/{ORDER_REF}", params=query, headers={**headers, "X-Request-Id": "fixture-probe"},
    )
    assert response.status_code == 200
    assert response.json() == {"order_ref": ORDER_REF, "token": TOKEN}
    address = client.get(ADDRESS_PATH, params=query, headers={**headers, "X-Request-Id": "fixture-address"})
    assert address.status_code == 200
    assert address.json()[0]["display"] == ADDRESS
    missing = client.get(
        f"/api/v1/agent-checkout/unknown/{ORDER_REF}", params=query,
        headers={**headers, "X-Request-Id": "fixture-missing"},
    )
    assert missing.status_code == 404
    denied = client.get(
        "/api/v1/orders", params=query,
        headers={**headers, "X-Request-Id": "fixture-denied", "Authorization": f"Bearer {AUTH_VALUE}"},
    )
    assert denied.status_code == 401
    assert denied.json()["error"]["message"] == "invalid_token"
    metrics = client.get("/metrics")
    assert metrics.status_code == 200

    output = log_path.read_text()
    for marker in (TOKEN, ADDRESS, ORDER_REF, COOKIE_KEY, COOKIE_VALUE, AUTH_VALUE, "guest_token"):
        assert marker.split("+")[0] not in output
        assert marker.split("+")[0] not in metrics.text
    assert 'uvicorn.access' not in output
    assert '?token=' not in output and '?q=' not in output

    records = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    requests = {row["trace_id"]: row for row in records if row["message"] == "request"}
    for trace, path, status in (
        ("fixture-probe", PROBE_PATH + "/{order_ref}", 200),
        ("fixture-address", ADDRESS_PATH, 200),
        ("fixture-missing", "unmatched", 404),
        ("fixture-denied", "unmatched", 401),
    ):
        entry = requests[trace]
        assert (entry["logger"], entry["path"], entry["status"], entry["method"]) == (
            "app.http", path, status, "GET",
        )
        assert entry["time"].endswith("Z")
        assert isinstance(entry["duration_ms"], int) and entry["duration_ms"] >= 0
        assert {"authorization", "cookie", "set-cookie"}.isdisjoint(key.lower() for key in entry)
        assert f'http_requests_total{{method="GET",path="{path}",status="{status}"}} 1.0' in metrics.text
        assert f'http_request_latency_seconds_count{{method="GET",path="{path}"}}' in metrics.text

    slow = [row for row in records if row["message"] == "slow_request" and row["trace_id"] == "fixture-probe"]
    if slow_request_ms:
        [entry] = slow
        assert (entry["logger"], entry["path"], entry["status"], entry["method"]) == (
            "app.slow", PROBE_PATH + "/{order_ref}", 200, "GET",
        )
        assert entry["duration_ms"] >= slow_request_ms
    else:
        assert not slow
