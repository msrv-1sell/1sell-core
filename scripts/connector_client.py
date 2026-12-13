"""HTTP client for a tenant's 1sell integration APIs."""

import hmac
import json
from hashlib import sha256
from time import sleep
from urllib.parse import quote

import httpx


JOBS = "/internal/v1/jobs"


class ConnectorClient:
    def __init__(self, base_url: str, api_key: str, *, store_host: str | None = None):
        self.store_headers = {"Host": store_host} if store_host else {}
        self.authorization = {"Authorization": f"Bearer {api_key}"}
        self.http = httpx.Client(base_url=base_url, timeout=10, follow_redirects=False)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

    def _request(self, method, path, *, headers=None, key=None, replayable=False, **options):
        headers = dict(headers or {})
        if key is not None:
            if not key.strip() or len(key) > 128:
                raise ValueError("An idempotency key must contain 1–128 characters")
            headers["Idempotency-Key"] = key
        attempts = 3 if key is not None or method == "GET" or replayable else 1
        for attempt in range(attempts):
            last_attempt = attempt + 1 == attempts
            try:
                response = self.http.request(method, path, headers=headers, **options)
            except httpx.TransportError:
                if last_attempt:
                    raise
            else:
                if last_attempt or response.status_code not in {429, 502, 503, 504}:
                    return response.raise_for_status()
                retry_after = response.headers.get("Retry-After")
                if retry_after is not None:
                    if not retry_after.isascii() or not retry_after.isdigit() or len(retry_after) > 2:
                        response.raise_for_status()
                    delay = int(retry_after)
                    if delay > 10:
                        response.raise_for_status()
                    sleep(delay)
                    continue
            sleep(0.25 * 2**attempt)

    def publish(self, batch, items, *, key):
        if batch not in {"products", "offers", "prices", "stocks"}:
            raise ValueError("Unknown catalog batch")
        result = self._request("POST", f"/api/v1/{batch}:batch", headers=self.authorization, key=key, json=items).json()
        if result["failed"] or result["succeeded"] != len(items):
            raise ValueError(f"Core rejected part of the {batch} batch")
        return result

    def import_order(self, order, *, key):
        if not order.get("id"):
            raise ValueError("An imported order requires a stable, tenant-scoped ID")
        return self._request("POST", "/api/v1/orders", headers=self.authorization, key=key, json=order).json()

    def export_orders(self, *, cursor=None, order_id=None):
        params = {name: value for name, value in (("cursor", cursor), ("order_id", order_id)) if value is not None}
        response = self._request("GET", "/api/v1/orders/export", headers=self.authorization, params=params)
        return response.json(), response.headers.get("X-Next-Cursor")

    def require_tenant(self, tenant):
        response = self._request("GET", "/api/v1/orders/export", headers=self.authorization, params={"limit": 1})
        if response.headers.get("X-Tenant-Id") != tenant:
            raise ValueError("The Core API key belongs to a different tenant")

    def update_statuses(self, updates):
        result = self._request("PATCH", "/api/v1/orders/statuses:batch", headers=self.authorization, json=updates).json()
        if result["failed"] or result["succeeded"] != len(updates):
            raise ValueError("Core rejected part of the order status batch")
        return result

    def apply_marketplace_statuses(self, channel, updates):
        return self._request("PATCH", "/api/v1/orders/marketplace-statuses:batch", headers=self.authorization,
                             json={"channel": channel, "items": updates}, replayable=True).json()

    def product_offers(self, product_id):
        return self._request("GET", "/api/v1/catalog/offers", headers=self.store_headers,
                             params={"product_id": product_id}).json()

    def pending_jobs(self, job_type, *, tenant, channel, limit=20):
        response = self._request("GET", JOBS, headers=self.authorization, params={"type": job_type, "limit": limit})
        if response.headers.get("X-Tenant-Id") != tenant or response.headers.get("X-Connector-Channel") != channel:
            raise ValueError("The job key belongs to a different tenant or channel")
        return response.json()

    def claim_job(self, job, *, claim_id, lease_seconds=300):
        body = {"claim_id": str(claim_id), "expected_attempt": job["attempt"], "lease_seconds": lease_seconds}
        return self._request("POST", f"{JOBS}/{job['id']}/ack", headers=self.authorization, json=body,
                             replayable=True).json()

    def finish_job(self, lease, outcome, *, data=None):
        body = {"claim_id": lease["claim_id"], "attempt": lease["attempt"], "outcome": outcome, "data": data or {}}
        return self._request("POST", f"{JOBS}/{lease['id']}/result", headers=self.authorization, json=body,
                             replayable=True).json()

    def send_webhook(self, channel, payload, *, secret, key):
        body = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        headers = {
            **self.store_headers,
            "Content-Type": "application/json",
            "X-Signature": hmac.new(secret.encode(), body, sha256).hexdigest(),
        }
        path = "/internal/webhooks/" + quote(channel, safe="")
        return self._request("POST", path, headers=headers, key=key, content=body).json()
