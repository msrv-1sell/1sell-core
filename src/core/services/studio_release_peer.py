"""Private HTTPS transport for the Studio release profile."""

import os
import re
import ssl
from collections import OrderedDict
from datetime import timedelta
from hmac import digest
from threading import Lock
from dataclasses import dataclass
from time import monotonic
from typing import Annotated, Literal

import httpx
from pydantic import Field, model_validator
from sqlalchemy import text

from ..db import session_scope
from . import saas_extension_verifier as wire
from . import studio_release as licenses
from .storefront_entitlements import MAX_DOCUMENT, PositiveInteger
from .seller_memberships import lock_active_shop

ENROLL = "/v1/saas/releases/enroll"
CHECK = "/v1/saas/releases/check"
CREDENTIAL = r"[A-Za-z0-9._~-]{32,512}"
_REFRESH_INTERVAL = timedelta(seconds=20)
_OUTAGE_COOLDOWN = 5
_REFRESH_LOCK = Lock()
_IN_FLIGHT = set()
_RECENT_FAILURES = OrderedDict()


class PeerUnavailable(licenses.StudioReleaseError):
    """Retryable transport or service failure."""


class PeerRefused(licenses.StudioReleaseError):
    """The peer refused the request or did not return verifiable evidence."""


class SignedReply(wire.StrictModel):
    document: Annotated[str, Field(min_length=1, max_length=MAX_DOCUMENT)]


class WitnessRequest(wire.StrictModel):
    scope: licenses.Scope
    purpose: Literal["enrollment", "runtime", "publication"]
    release_id: PositiveInteger
    asset_sha256: wire.Digest
    request_sha256: wire.Digest | None
    publication_version: licenses.ScopeId | None

    @model_validator(mode="after")
    def exact_purpose(self):
        if ((self.purpose == "enrollment") != (self.request_sha256 is not None)
                or (self.purpose == "publication") != (self.publication_version is not None)):
            raise ValueError("Invalid Studio witness request")
        return self


def enabled() -> bool:
    return os.getenv("STUDIO_RELEASE_HTTPS_ENABLED") == "1"


@dataclass(frozen=True, repr=False)
class Peer:
    origin: str
    trust: ssl.SSLContext
    token: str
    callback_token: str
    owner_ref_key: bytes

    def owner_ref(self, scope: licenses.Scope, user_id: int) -> str:
        message = wire.canonical_json(["onesell.studio-owner-ref.v1", scope.profile, scope.service_id, user_id])
        return digest(self.owner_ref_key, message, "sha256").hex()

    def request(self, path: str, data: dict) -> str:
        deadline = monotonic() + 3
        try:
            with httpx.Client(timeout=2, verify=self.trust, follow_redirects=False, trust_env=False) as client:
                with client.stream("POST", self.origin + path, json=data, headers={
                    "Authorization": "Bearer " + self.token, "Accept": "application/json",
                    "Accept-Encoding": "identity", "Cache-Control": "no-store",
                }) as response:
                    if response.status_code in {429, 500, 502, 503, 504}:
                        raise PeerUnavailable("studio_release_verifier_unavailable")
                    if response.status_code != 200:
                        raise PeerRefused("studio_release_verifier_refused")
                    contents = bytearray()
                    for chunk in response.iter_raw():
                        contents.extend(chunk)
                        if len(contents) > MAX_DOCUMENT + 256 or monotonic() >= deadline:
                            raise PeerRefused("studio_release_verifier_refused")
        except (httpx.TransportError, OSError):
            raise PeerUnavailable("studio_release_verifier_unavailable") from None
        try:
            return SignedReply.model_validate_json(contents).document
        except ValueError:
            raise PeerRefused("studio_release_verifier_refused") from None

    def enroll(self, request: licenses.EnrollmentRequest, pin: licenses.Pin) -> str:
        return self.request(ENROLL, {"request": request.model_dump(mode="json", by_alias=True),
                                    "release_id": pin.release_id, "asset_sha256": pin.sha256})

    def check(self, scope: licenses.Scope, pin: licenses.Pin, *, publication_version=None) -> str:
        data = {"scope": scope.model_dump(mode="json"), "release_id": pin.release_id, "asset_sha256": pin.sha256}
        if publication_version is not None:
            data["publication_version"] = str(publication_version)
        return self.request(CHECK, data)


def configured(trust: licenses.Trust | None) -> Peer | None:
    if not enabled() or trust is None or trust.profile != "saas-release-v1":
        return None
    try:
        origin = httpx.URL(os.environ["STUDIO_RELEASE_VERIFIER_ORIGIN"])
        token = os.environ["STUDIO_RELEASE_VERIFIER_TOKEN"]
        callback = os.environ["STUDIO_RELEASE_OWNER_CALLBACK_TOKEN"]
        owner_ref_key = os.environ["STUDIO_RELEASE_OWNER_REF_KEY"]
        ca_path = os.environ["STUDIO_RELEASE_VERIFIER_CA_FILE"]
        legacy_tokens = {os.getenv("SAAS_EXTENSION_VERIFIER_TOKEN"), os.getenv("SAAS_EXTENSION_OWNER_CALLBACK_TOKEN")}
        if (
            origin.scheme != "https" or not origin.host or origin.userinfo or origin.query or origin.fragment
            or origin.path != "/" or token == callback or not os.path.isabs(ca_path)
            or token in legacy_tokens or callback in legacy_tokens
            or any(not re.fullmatch(CREDENTIAL, value) for value in (token, callback))
            or not re.fullmatch(wire.DIGEST, owner_ref_key)
            or owner_ref_key in {token, callback, *legacy_tokens}
        ):
            return None
        return Peer(str(origin).rstrip("/"), ssl.create_default_context(cafile=ca_path),
                    token, callback, bytes.fromhex(owner_ref_key))
    except (ValueError, KeyError, httpx.InvalidURL, OSError):
        return None


@dataclass(frozen=True)
class Target:
    scope: licenses.Scope
    pin: licenses.Pin
    publication_version: licenses.UUID | None = None


def target_for(session, tenant_id: str, trust: licenses.Trust, *, version: str | None = None,
               published: bool = False, assignment_id: licenses.UUID | None = None) -> Target | None:
    publication_version = None
    if published:
        row = session.execute(text("""
            SELECT a.published_version, d.assignment_id, d.release_id, d.release_sha256, t.storefront_version
            FROM storefront_appearance AS a
            JOIN storefront_studio_designs AS d ON d.tenant_id=a.tenant_id AND d.version=a.published_version
            JOIN storefront_appearance_templates AS t ON t.tenant_id=a.tenant_id AND t.version=a.published_version
            WHERE a.tenant_id=:tenant AND t.storefront_id='studio-pro' AND NOT t.is_draft
        """), {"tenant": tenant_id}).one_or_none()
        if row is None or (assignment_id is not None and row.assignment_id != assignment_id):
            return None
        version, assignment_id, publication_version = row.storefront_version, row.assignment_id, row.published_version
    pin = trust.pin(version)
    if pin is None or published and (pin.sha256, pin.release_id) != (row.release_sha256, row.release_id):
        return None
    owner = licenses.current_owner(session, tenant_id)
    if owner is None:
        return None
    raw = session.scalar(text("""
        SELECT request FROM storefront_studio_assignments
        WHERE tenant_id=:tenant AND owner_revision=:revision AND confirmed_at IS NOT NULL AND registered
          AND (:assignment IS NULL OR assignment_id=:assignment)
        ORDER BY confirmed_at DESC, assignment_id LIMIT 1
    """), {"tenant": tenant_id, "revision": owner.revision, "assignment": assignment_id})
    if raw is None:
        return None
    request = licenses.EnrollmentRequest.model_validate_json(licenses.wire.canonical_json(raw))
    scope = request.scope
    if (scope.store_id, scope.owner_revision, scope.profile, scope.service_id, scope.installation_id) != (
        tenant_id, owner.revision, trust.profile, trust.service_id, trust.installation_id,
    ):
        return None
    return Target(scope, pin, publication_version)


def update_from_peer(tenant_id: str, trust: licenses.Trust, target: Target, peer: Peer, *,
                     record_publication: bool = False) -> licenses.Decision:
    began = wire.now()
    try:
        document = peer.check(target.scope, target.pin,
                              publication_version=target.publication_version if record_publication else None)
        try:
            trust.verify(document, target.scope, target.pin, now=wire.now())
        except licenses._BAD_INPUT:
            raise PeerRefused("studio_release_verifier_refused") from None
    except PeerRefused:
        _store_denial(tenant_id, trust, target, began)
        raise
    # The call above can invoke an ownership callback. No database transaction spans it.
    with session_scope(tenant_id=tenant_id) as session:
        lock_active_shop(session, tenant_id)
        return licenses.ingest(session, tenant_id, trust, target.scope, target.pin, document)


def _store_denial(tenant_id: str, trust: licenses.Trust, target: Target, began) -> None:
    with session_scope(tenant_id=tenant_id) as session:
        lock_active_shop(session, tenant_id)
        keys = {"tenant": tenant_id, "assignment": target.scope.assignment_id, "release": target.pin.release_id}
        document = session.scalar(text("""
            SELECT document FROM storefront_studio_decisions
            WHERE tenant_id=:tenant AND assignment_id=:assignment AND release_id=:release
            FOR UPDATE
        """), keys)
        if document is None:
            return
        try:
            prior = trust.verify(document, target.scope, target.pin, now=wire.now())
        except licenses._BAD_INPUT:
            return  # The invalid stored document is already denied by all readers.
        if wire.timestamp(prior.checked_at) <= began:
            session.execute(text("""
                UPDATE storefront_studio_decisions SET peer_denied_at=GREATEST(peer_denied_at, :began)
                WHERE tenant_id=:tenant AND assignment_id=:assignment AND release_id=:release
            """), {**keys, "began": began})


def refresh(tenant_id: str, *, published: bool, immediate: bool = False, version: str | None = None,
            assignment_id: licenses.UUID | None = None) -> bool:
    if not enabled():
        return True
    trust = licenses.trust_configuration()
    peer = configured(trust)
    if peer is None:
        return False
    with session_scope(tenant_id=tenant_id) as session:
        if not licenses.schema_ready(session):
            return False
        pin = trust.pin(version) if version is not None else None
        if pin is not None and assignment_id is None:
            decision = licenses.decision_for(session, tenant_id, trust, pin)
            assignment_id = decision.scope.assignment_id if decision else None
        target = target_for(session, tenant_id, trust, published=published, version=version,
                            assignment_id=assignment_id)
        if target is None:
            return False
        last = licenses.decision_for(session, tenant_id, trust, target.pin, assignment_id=target.scope.assignment_id)
        if not immediate and last and wire.now() - wire.timestamp(last.checked_at) < _REFRESH_INTERVAL:
            return True
    scope_key = (tenant_id, target.scope.assignment_id, target.pin.release_id)
    with _REFRESH_LOCK:
        retry_at = _RECENT_FAILURES.get(scope_key, 0)
        if scope_key in _IN_FLIGHT or len(_IN_FLIGHT) >= 4 or (not immediate and monotonic() < retry_at):
            return False
        _IN_FLIGHT.add(scope_key)
    try:
        update_from_peer(tenant_id, trust, target, peer, record_publication=published)
    except licenses.StudioReleaseError:
        # A transport outage keeps the last signed display bound. A hard refusal is persisted.
        with _REFRESH_LOCK:
            _RECENT_FAILURES.pop(scope_key, None)
            _RECENT_FAILURES[scope_key] = monotonic() + _OUTAGE_COOLDOWN
            if len(_RECENT_FAILURES) > 256:
                _RECENT_FAILURES.popitem(last=False)
        return False
    else:
        with _REFRESH_LOCK:
            _RECENT_FAILURES.pop(scope_key, None)
        return True
    finally:
        with _REFRESH_LOCK:
            _IN_FLIGHT.remove(scope_key)
