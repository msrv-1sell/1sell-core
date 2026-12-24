"""Refresh a fixed on-prem Studio assignment over an outbound mTLS connection."""

import asyncio
import base64
import json
import os
import re
import ssl
from dataclasses import dataclass
from hmac import digest
from pathlib import Path
from secrets import token_hex

import httpx
from sqlalchemy import text

from ..db import session_scope
from ..mw.tenant import integration_access_mode
from . import studio_release as licenses
from . import studio_release_peer as peer
from . import studio_release_secrets as credentials
from .seller_memberships import lock_active_shop
from .studio_release_witness import WitnessError, owner_witness

DECISION_PATH = "/v1/studio-release/decision.signed"
ENROLLMENT_PATH = "/v1/studio-release/enroll"
WITNESS_HEADER = "X-1sell-Studio-Witness"
HTTP_DEADLINE = 4
STORE_DOCUMENT_BYTES = 64 * 1024
STORES_KEY = "STUDIO_RELEASE_MTLS_REGISTERED_STORES"


def enabled() -> bool:
    return integration_access_mode() == "on-prem" and os.getenv("STUDIO_RELEASE_MTLS_ENABLED") == "1"


def registered_mode() -> bool:
    return enabled() and os.getenv("STUDIO_RELEASE_MTLS_REGISTERED_STORES_ENABLED") == "1"


def registered_stores() -> tuple[str, ...]:
    raw, filename = os.getenv(STORES_KEY), os.getenv(STORES_KEY + "_FILE")
    if (raw is None) == (filename is None) or any(
        os.getenv("STUDIO_RELEASE_MTLS_" + name) for name in ("SHOP_ID", "ASSIGNMENT_ID")
    ):
        raise ValueError("Invalid Studio registered stores")
    if filename is not None:
        path = Path(filename)
        if not path.is_absolute():
            raise ValueError("Invalid Studio registered stores file")
        try:
            raw = licenses.legacy._read_file(path, STORE_DOCUMENT_BYTES).decode("utf-8")
        except OSError:
            raise ValueError("Invalid Studio registered stores file") from None
    if raw is None or len(raw.encode("utf-8")) > STORE_DOCUMENT_BYTES:
        raise ValueError("Invalid Studio registered stores")
    try:
        stores = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("Invalid Studio registered stores") from None
    if (not isinstance(stores, list) or not stores
            or any(not isinstance(shop, str) or not re.fullmatch(licenses.legacy.ID_PATTERN, shop) for shop in stores)
            or len(stores) != len(set(stores))):
        raise ValueError("Invalid Studio registered stores")
    return tuple(stores)


def slot(trust: licenses.Trust, tenant_id: str | None = None) -> tuple[str, licenses.UUID | None, licenses.Pin]:
    assignment = None
    if registered_mode():
        if tenant_id is None or tenant_id not in registered_stores():
            raise ValueError("Studio delivery shop is not registered")
        shop = tenant_id
    else:
        shop = os.environ["STUDIO_RELEASE_MTLS_SHOP_ID"]
        assignment = licenses.wire.canonical_uuid(os.environ["STUDIO_RELEASE_MTLS_ASSIGNMENT_ID"])
    pin = trust.pin(os.environ["STUDIO_RELEASE_MTLS_VERSION"])
    if pin is None:
        raise ValueError("Invalid Studio delivery version")
    if assignment is not None:
        licenses.Scope(profile=trust.profile, service_id=trust.service_id, installation_id=trust.installation_id,
                       assignment_id=assignment, store_id=shop, owner_revision=1)
    return shop, assignment, pin


@dataclass(frozen=True, repr=False)
class Delivery:
    origin: str
    tls: ssl.SSLContext
    store_id: str
    assignment_id: licenses.UUID | None
    pin: licenses.Pin
    owner_ref_key: bytes

    def owner_ref(self, scope: licenses.Scope, user_id: int) -> str:
        return owner_reference(scope, user_id, self.owner_ref_key)

    def fetch(self, body: peer.WitnessRequest, witness: dict, *, enrollment: licenses.EnrollmentRequest | None = None) -> str:
        return asyncio.run(self._fetch(body, witness, enrollment=enrollment))

    async def _fetch(self, body: peer.WitnessRequest, witness: dict, *,
                     enrollment: licenses.EnrollmentRequest | None) -> str:
        value = {"schema": "onesell.studio-owner-witness.v1", "nonce": token_hex(32),
                 "request": body.model_dump(mode="json"), "witness": witness}
        header = base64.urlsafe_b64encode(licenses.wire.canonical_json(value)).rstrip(b"=").decode("ascii")
        method, path, headers, content = "GET", DECISION_PATH, {}, None
        if enrollment is not None:
            method, path = "POST", ENROLLMENT_PATH
            content = licenses.wire.canonical_json(enrollment.model_dump(mode="json", by_alias=True))
            headers["Content-Type"] = "application/json"
        try:
            async with asyncio.timeout(HTTP_DEADLINE), httpx.AsyncClient(
                timeout=3, verify=self.tls, follow_redirects=False, trust_env=False,
            ) as client:
                async with client.stream(method, self.origin + path, content=content, headers={
                    WITNESS_HEADER: header, "Accept": "application/json",
                    "Accept-Encoding": "identity", "Cache-Control": "no-store", **headers,
                }) as response:
                    if response.status_code in {429, 500, 502, 503, 504}:
                        raise peer.PeerUnavailable("studio_release_verifier_unavailable")
                    cache = {item.strip().lower() for item in response.headers.get("cache-control", "").split(",")}
                    if (response.status_code != 200 or not {"private", "no-store"} <= cache
                            or response.headers.get("content-type", "").split(";")[0] != "application/json"
                            or response.headers.get("content-encoding", "identity") != "identity"):
                        raise peer.PeerRefused("studio_release_verifier_refused")
                    contents = bytearray()
                    async for chunk in response.aiter_raw(chunk_size=4096):
                        contents.extend(chunk)
                        if len(contents) > peer.MAX_DOCUMENT + 256:
                            raise peer.PeerRefused("studio_release_verifier_refused")
        except (httpx.TransportError, OSError):
            raise peer.PeerUnavailable("studio_release_verifier_unavailable") from None
        try:
            return peer.SignedReply.model_validate_json(contents).document
        except ValueError:
            raise peer.PeerRefused("studio_release_verifier_refused") from None


def owner_reference(scope: licenses.Scope, user_id: int, key: bytes) -> str:
    value = licenses.wire.canonical_json([
        "onesell.studio-owner-ref.v1", scope.profile, scope.service_id, str(scope.installation_id), user_id,
    ])
    return digest(key, value, "sha256").hex()


def configured(trust: licenses.Trust | None, tenant_id: str | None = None) -> Delivery | None:
    if not enabled() or trust is None or trust.profile != "onprem-release-v1":
        return None
    try:
        origin = httpx.URL(os.environ["STUDIO_RELEASE_MTLS_ORIGIN"])
        shop, assignment, pin = slot(trust, tenant_id)
        key = credentials.owner_key("STUDIO_RELEASE_MTLS_OWNER_REF_KEY")
        if (origin.scheme != "https" or not origin.host or origin.userinfo or origin.query or origin.fragment
                or origin.path != "/"):
            return None
        ca, cert, private = (Path(os.environ["STUDIO_RELEASE_MTLS_" + name + "_FILE"])
                             for name in ("CA", "CERT", "KEY"))
        if any(not path.is_absolute() for path in (ca, cert, private)) or "STUDIO_RELEASE_MTLS_KEY" in os.environ:
            return None
        for path in (ca, cert):
            licenses.legacy._read_file(path, 128 * 1024)
        credentials.private_file(private, licenses.legacy.MAX_KEY)
        tls = ssl.create_default_context(cafile=str(ca))
        tls.load_cert_chain(str(cert), str(private))
        return Delivery(str(origin).rstrip("/"), tls, shop, assignment, pin, bytes.fromhex(key))
    except (ValueError, KeyError, httpx.InvalidURL, OSError):
        return None


def _target(session, trust: licenses.Trust, delivery: Delivery) -> peer.Target | None:
    if not licenses.schema_ready(session):
        return None
    version = delivery.pin.storefront_version
    active = peer.target_for(session, delivery.store_id, trust, version=version, assignment_id=delivery.assignment_id)
    if active is None:
        return None
    published = peer.target_for(session, delivery.store_id, trust, published=True, assignment_id=active.scope.assignment_id)
    return published if published is not None and published.pin == delivery.pin else active


def enroll(request: licenses.EnrollmentRequest, pin: licenses.Pin) -> str:
    trust = licenses.trust_configuration()
    delivery = configured(trust, request.scope.store_id)
    if (delivery is None or delivery.store_id != request.scope.store_id or delivery.pin != pin
            or delivery.assignment_id not in {None, request.scope.assignment_id}):
        raise peer.PeerRefused("studio_release_verifier_refused")
    body = peer.WitnessRequest(scope=request.scope, purpose="enrollment", release_id=pin.release_id,
                               asset_sha256=pin.sha256, request_sha256=licenses.request_digest(request),
                               publication_version=None)
    try:
        with session_scope(tenant_id=delivery.store_id) as session:
            witness = owner_witness(session, trust, body, delivery.owner_ref)
    except WitnessError:
        raise peer.PeerRefused("studio_release_scope_changed") from None
    document = delivery.fetch(body, witness, enrollment=request)
    try:
        decision = trust.verify(document, request.scope, pin, now=licenses.wire.now())
    except licenses._BAD_INPUT:
        raise peer.PeerRefused("studio_release_verifier_refused") from None
    if decision.display_allowed or licenses.wire.timestamp(decision.checked_at) < licenses.wire.timestamp(witness["checked_at"]):
        raise peer.PeerRefused("studio_release_verifier_refused")
    return document


def _publication_version(session, tenant_id: str):
    return session.scalar(text("SELECT published_version FROM storefront_appearance WHERE tenant_id=:tenant"),
                          {"tenant": tenant_id})


def refresh(tenant_id: str | None = None, *, version: str | None = None) -> licenses.Decision:
    trust = licenses.trust_configuration()
    delivery = configured(trust, tenant_id)
    if (
        delivery is None or (tenant_id is not None and delivery.store_id != tenant_id)
        or (version is not None and delivery.pin.storefront_version != version)
    ):
        raise peer.PeerRefused("studio_release_verifier_refused")
    tenant_id = delivery.store_id
    with session_scope(tenant_id=tenant_id) as session:
        target = _target(session, trust, delivery)
        if target is None:
            raise peer.PeerRefused("studio_release_verifier_refused")
        body = peer.WitnessRequest(
            scope=target.scope, release_id=target.pin.release_id, asset_sha256=target.pin.sha256,
            purpose="publication" if target.publication_version else "runtime",
            request_sha256=None, publication_version=str(target.publication_version) if target.publication_version else None,
        )
        witness = owner_witness(session, trust, body, delivery.owner_ref)
        publication_at_start = _publication_version(session, tenant_id)

    began = licenses.wire.timestamp(witness["checked_at"])
    try:
        document = delivery.fetch(body, witness)
        try:
            observed = trust.verify(document, target.scope, target.pin, now=licenses.wire.now())
            if (licenses.wire.timestamp(observed.checked_at) < began
                    or (target.publication_version is None and observed.display_allowed)):
                raise peer.PeerRefused("studio_release_verifier_refused")
        except licenses._BAD_INPUT:
            raise peer.PeerRefused("studio_release_verifier_refused") from None
    except peer.PeerRefused:
        peer._store_denial(tenant_id, trust, target, began)
        raise

    with session_scope(tenant_id=tenant_id) as session:
        lock_active_shop(session, tenant_id)
        if _publication_version(session, tenant_id) != publication_at_start or _target(session, trust, delivery) != target:
            raise peer.PeerRefused("studio_release_scope_changed")
        # A publication or role change during the network call invalidates the response.
        owner_witness(session, trust, body, delivery.owner_ref)
        current = licenses.trust_configuration()
        if current is None or current.pins != trust.pins or current.pin(target.pin.storefront_version) != target.pin:
            raise peer.PeerRefused("studio_release_verifier_refused")
        return licenses.ingest(session, tenant_id, current, target.scope, target.pin, document, terminal_revocation=True)


def can_display(session, tenant_id: str, publication_version: licenses.UUID,
                trust: licenses.Trust, decision: licenses.Decision) -> bool:
    try:
        shop, assignment, pin = slot(trust, tenant_id)
    except (ValueError, KeyError):
        return False
    if shop != tenant_id or assignment not in {None, decision.scope.assignment_id} or pin.release_id != decision.release_id:
        return False
    if assignment is None:
        active = peer.target_for(session, tenant_id, trust, version=pin.storefront_version)
        if active is None or active.scope != decision.scope:
            return False
    published_at = session.scalar(text("""
        SELECT published_at FROM storefront_appearance_publications WHERE tenant_id=:tenant AND version=:version
    """), {"tenant": tenant_id, "version": publication_version})
    return published_at is not None and licenses.wire.timestamp(decision.checked_at) >= published_at
