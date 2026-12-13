from __future__ import annotations

import os
import time
from typing import Dict

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .auth import BILLING_PREFIX, JOBS_PREFIX, SELLER_PREFIX, is_buyer_order_request
from .tenant import STOREFRONT_MCP_PATH, get_tenant_id, integration_access_mode


class TokenBucket:
    def __init__(self, rps: float, burst: int) -> None:
        self.rps = rps
        self.capacity = burst
        self.tokens = burst
        self.updated_at = time.monotonic()

    def allow(self) -> bool:
        now = time.monotonic()
        delta = now - self.updated_at
        self.updated_at = now
        self.tokens = min(self.capacity, self.tokens + delta * self.rps)
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app) -> None:
        super().__init__(app)
        self.default_rps = float(os.getenv("RATE_LIMIT_RPS", "50"))
        self.default_burst = int(os.getenv("RATE_LIMIT_BURST", "100"))
        self.rps = self.default_rps
        self.burst = self.default_burst
        self.buckets: Dict[str, TokenBucket] = {}

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        # поддержка динамической настройки в тестах/dev
        env_rps = float(os.getenv("RATE_LIMIT_RPS") or self.default_rps)
        env_burst = int(os.getenv("RATE_LIMIT_BURST") or self.default_burst)
        if env_rps != self.rps or env_burst != self.burst:
            self.rps = env_rps
            self.burst = env_burst
            self.buckets.clear()
        # Пропускаем health/metrics и публичный каталог
        path = request.url.path
        if path in ("/healthz", "/readyz", "/metrics", "/internal/v1/storefront", "/internal/v1/storefront/lookup") or path.startswith("/api/v1/catalog/"):
            return await call_next(request)

        # per-tenant/ключ лимиты приоритетнее дефолтных
        tenant_id = get_tenant_id()
        # определяем api-key из Authorization Bearer
        api_key = None
        auth = request.headers.get("Authorization", "")
        private_bearer = (
            path in (JOBS_PREFIX, "/mcp", STOREFRONT_MCP_PATH)
            or path.startswith(("/api/v1/agent-checkout/", BILLING_PREFIX + "/", JOBS_PREFIX + "/", SELLER_PREFIX + "/"))
            or is_buyer_order_request(request)
        )
        if not private_bearer and auth.startswith("Bearer ") and (
            integration_access_mode() == "on-prem" or getattr(request.state, "integration_tenant_id", None)
        ):
            api_key = auth[7:]

        # парсим карту лимитов: TENANT_LIMITS='{"A":{"rps":10,"burst":20}}'
        limits_env = os.getenv("TENANT_LIMITS")
        key_limits_env = os.getenv("KEY_LIMITS")  # KEY_LIMITS='{"k1":{"rps":5,"burst":10}}'
        if limits_env and tenant_id:
            try:
                import json

                limits = json.loads(limits_env)
                cfg = limits.get(tenant_id)
                if cfg:
                    rps = float(cfg.get("rps", self.rps))
                    burst = int(cfg.get("burst", self.burst))
                else:
                    rps, burst = self.rps, self.burst
            except Exception:
                rps, burst = self.rps, self.burst
        else:
            rps, burst = self.rps, self.burst

        # Лимит по ключу имеет самый высокий приоритет
        if key_limits_env and api_key:
            try:
                import json

                kl = json.loads(key_limits_env)
                kcfg = kl.get(api_key)
                if kcfg:
                    rps = float(kcfg.get("rps", rps))
                    burst = int(kcfg.get("burst", burst))
            except Exception:
                pass

        # ужесточаем ключ бакета: per-key/tenant без path
        key = f'{api_key or tenant_id or "global"}'
        bucket = self.buckets.get(key)
        if not bucket or bucket.rps != rps or bucket.capacity != burst:
            # пересоздаём бакет при смене конфигурации
            bucket = TokenBucket(rps, burst)
            self.buckets[key] = bucket
        if not bucket.allow():
            try:
                from ..api.health import inc_rate_limit_rejection  # type: ignore

                scope = "api_key" if api_key else "tenant" if tenant_id else "global"
                inc_rate_limit_rejection(scope)
            except Exception:
                pass
            return JSONResponse(status_code=429, content={"error": {"code": "rate_limited", "message": "too_many_requests"}})
        return await call_next(request)


