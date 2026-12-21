"""Private HTTPS client for the opt-in hosted extension verifier."""

import os
import hashlib
import json
import re
import ssl
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints

from ..mw.tenant import integration_access_mode


NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
DIGEST = r"^[0-9a-f]{64}$"
RFC3339 = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$"
Product = Literal["connector.ozon", "connector.wildberries", "connector.yandex-market", "storefront.studio-pro"]
Status = Literal["pending", "confirmed", "expired", "revoked", "unavailable"]
Timestamp = Annotated[str, StringConstraints(pattern=RFC3339)]
Digest = Annotated[str, StringConstraints(pattern=DIGEST)]
REGISTER = "/v1/saas/enrollments/register"
CHECK = "/v1/saas/enrollments/check"


class EnrollmentError(ValueError):
    def __init__(self, code: str, status: int = 503):
        super().__init__(code)
        self.status = status


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def canonical_uuid(value) -> UUID:
    if isinstance(value, str):
        parsed = UUID(value)
        if str(parsed) != value:
            raise ValueError("Invalid canonical UUID")
        value = parsed
    if not isinstance(value, UUID) or value.version != 4:
        raise ValueError("Invalid assignment UUID")
    return value


class Scope(StrictModel):
    profile: Literal["saas-v1"]
    service_id: Annotated[str, StringConstraints(pattern=NAME)]
    assignment_id: Annotated[UUID, BeforeValidator(canonical_uuid)]
    tenant_id: Annotated[str, StringConstraints(pattern=NAME)]
    owner_revision: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,18}$")]
    product_id: Product
    version: Literal["0.2.3", "1.0.0"]
    template_sha256: Digest | None
    expires_at: Timestamp
    nonce: Digest


class Decision(StrictModel):
    scope: Scope
    status: Status
    checked_at: Timestamp
    enrollment_expires_at: Timestamp | None
    purchase_expires_at: Timestamp | None
    grant_expires_at: Timestamp | None
    purchase_ref: str | None = Field(max_length=128)
    runtime_allowed: bool


def canonical_json(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def enrollment_suffix(scope: Scope) -> str:
    return hashlib.sha256(canonical_json(scope.model_dump(mode="json"))).hexdigest()


def now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def timestamp(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise EnrollmentError("extension_verifier_unavailable") from None


def enabled() -> bool:
    return integration_access_mode() == "saas" and all(os.getenv(flag) == "1" for flag in (
        "SAAS_EXTENSION_ENROLLMENT_ENABLED", "SAAS_CONNECTOR_ASSIGNMENTS_ENABLED", "SAAS_CONNECTOR_OWNER_CHECK_ENABLED",
    ))


@dataclass(frozen=True, repr=False)
class Verifier:
    service_id: str
    origin: str
    credential: str
    trust: ssl.SSLContext | bool

    def register(self, scope: Scope) -> None:
        self._request(REGISTER, {"scope": scope.model_dump(mode="json"), "request_sha256": enrollment_suffix(scope)}, 204)

    def check(self, scope: Scope, purpose: Literal["enrollment", "runtime"], purchase_ref: str | None = None) -> Decision:
        body = self._request(CHECK, {
            "scope": scope.model_dump(mode="json"), "purpose": purpose, "purchase_ref": purchase_ref,
        }, 200)
        try:
            decision = Decision.model_validate_json(body)
        except ValueError:
            raise EnrollmentError("extension_verifier_unavailable") from None
        instant = now()
        checked = timestamp(decision.checked_at)
        if decision.scope != scope or not instant - timedelta(seconds=30) <= checked <= instant + timedelta(seconds=5):
            raise EnrollmentError("extension_verifier_unavailable")
        for value in (decision.enrollment_expires_at, decision.purchase_expires_at, decision.grant_expires_at):
            if value is not None:
                timestamp(value)
        if decision.status == "confirmed" and (
            decision.purchase_ref is None or decision.enrollment_expires_at is None or decision.purchase_expires_at is None
        ):
            raise EnrollmentError("extension_verifier_unavailable")
        if purchase_ref is not None and decision.status in {"confirmed", "revoked", "expired"} and decision.purchase_ref != purchase_ref:
            raise EnrollmentError("extension_verifier_unavailable")
        if purchase_ref is None and decision.status != "confirmed" and decision.purchase_ref is not None:
            raise EnrollmentError("extension_verifier_unavailable")
        return decision

    def _request(self, path: str, data: dict, expected: int) -> bytes:
        deadline = monotonic() + 3
        try:
            with httpx.Client(timeout=2, verify=self.trust, follow_redirects=False, trust_env=False) as client:
                with client.stream("POST", self.origin + path, json=data, headers={
                    "Authorization": "Bearer " + self.credential, "Accept": "application/json",
                    "Accept-Encoding": "identity", "Cache-Control": "no-store",
                }) as response:
                    if response.status_code != expected:
                        raise EnrollmentError("extension_verifier_unavailable")
                    content = bytearray()
                    for chunk in response.iter_raw():
                        content.extend(chunk)
                        if len(content) > 16384 or monotonic() >= deadline:
                            raise EnrollmentError("extension_verifier_unavailable")
                    return bytes(content)
        except (httpx.HTTPError, ValueError, OSError):
            raise EnrollmentError("extension_verifier_unavailable") from None


def verifier() -> Verifier:
    if not enabled():
        raise EnrollmentError("extension_enrollment_disabled", 404)
    service_id = os.getenv("SAAS_EXTENSION_SERVICE_ID", "")
    credential = os.getenv("SAAS_EXTENSION_VERIFIER_TOKEN", "")
    try:
        url = httpx.URL(os.getenv("SAAS_EXTENSION_VERIFIER_ORIGIN", ""))
        if (
            not re.fullmatch(NAME, service_id)
            or not re.fullmatch(r"[A-Za-z0-9._~-]{32,512}", credential)
            or url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment or url.path != "/"
        ):
            raise ValueError("Invalid verifier configuration")
        cafile = os.getenv("SAAS_EXTENSION_VERIFIER_CA_FILE")
        trust = ssl.create_default_context(cafile=cafile) if cafile else True
        return Verifier(service_id, str(url).rstrip("/"), credential, trust)
    except (ValueError, httpx.InvalidURL, OSError):
        raise EnrollmentError("extension_verifier_unavailable") from None
