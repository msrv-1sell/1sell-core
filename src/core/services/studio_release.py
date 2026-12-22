"""Verify release-specific Studio rights independently of legacy Studio and connector grants."""

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from secrets import token_hex
from typing import Annotated, Literal
from uuid import UUID, uuid4

from cryptography import exceptions
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from pydantic import BeforeValidator, Field, StringConstraints, model_validator
from sqlalchemy import text

from ..db import session_scope
from ..mw.tenant import integration_access_mode
from . import saas_extension_verifier as wire
from . import saas_legal, storefront_entitlements as legacy

PRODUCT = "storefront.studio-pro"
REQUEST_SCHEMA = "onesell.release-enrollment-request.v1"
PREFIX = b"1sell-release-decision-v1"
FRESH = timedelta(seconds=60)
DISPLAY_LIMIT = timedelta(days=1)
ENROLLMENT_TTL = timedelta(minutes=15)
_BAD_INPUT = (OSError, ValueError, exceptions.InvalidSignature, exceptions.UnsupportedAlgorithm, RecursionError)
Version = Annotated[str, StringConstraints(pattern=legacy.VERSION_PATTERN)]
ScopeId = Annotated[UUID, BeforeValidator(wire.canonical_uuid)]


class StudioReleaseError(ValueError):
    """The verifier or a trusted prerequisite could not authorize this release."""


class Scope(wire.StrictModel):
    profile: Literal["saas-release-v1", "onprem-release-v1"]
    service_id: legacy.Identifier
    assignment_id: ScopeId
    store_id: legacy.Identifier
    installation_id: ScopeId | None
    owner_revision: legacy.PositiveInteger
    product_id: Literal["storefront.studio-pro"] = PRODUCT

    @model_validator(mode="after")
    def check_installation(self):
        if (self.profile == "onprem-release-v1") != (self.installation_id is not None):
            raise ValueError("Invalid Studio installation scope")
        return self


class EnrollmentRequest(wire.StrictModel):
    schema_: Literal["onesell.release-enrollment-request.v1"] = Field(alias="schema")
    scope: Scope
    created_at: wire.Timestamp
    expires_at: wire.Timestamp
    nonce: wire.Digest


ReleaseVersion = Annotated[str, StringConstraints(pattern="^v?" + legacy.VERSION_PATTERN[1:])]


class Pin(wire.StrictModel):
    release_id: legacy.PositiveInteger
    asset_id: legacy.PositiveInteger
    version: ReleaseVersion
    name: legacy.Identifier
    size: legacy.PositiveInteger
    published_at: wire.Timestamp
    asset_created_at: wire.Timestamp
    available_at: wire.Timestamp
    commit_sha: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{40}$")]
    sha256: wire.Digest
    verified_at: wire.Timestamp

    @property
    def storefront_version(self) -> str:
        return self.version.removeprefix("v")

    @model_validator(mode="after")
    def check_dates(self):
        published, uploaded, verified, available = map(wire.timestamp, (
            self.published_at, self.asset_created_at, self.verified_at, self.available_at,
        ))
        if published > verified or uploaded > verified or available != max(published, uploaded, verified):
            raise ValueError("Invalid Studio release pin dates")
        return self


class Pins(wire.StrictModel):
    publisher_id: legacy.Identifier
    current_version: Version
    releases: Annotated[tuple[Pin, ...], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def distinct_releases(self):
        ids = {pin.release_id for pin in self.releases}
        versions = {pin.storefront_version for pin in self.releases}
        if len(ids) != len(self.releases) or len(versions) != len(ids) or self.current_version not in versions:
            raise ValueError("Ambiguous Studio release pins")
        return self


class Decision(wire.StrictModel):
    schema_: Literal["onesell.release-decision.v1"] = Field(alias="schema")
    scope: Scope
    release_id: legacy.PositiveInteger
    asset_id: legacy.PositiveInteger
    version: ReleaseVersion
    asset_sha256: wire.Digest
    publisher_id: legacy.Identifier
    sequence: legacy.PositiveInteger
    status: Literal["confirmed", "display_grace", "cached_display", "unavailable", "revoked", "expired"]
    checked_at: wire.Timestamp
    display_allowed: bool
    edit_allowed: bool
    publish_allowed: bool
    update_allowed: bool
    access_ends_at: wire.Timestamp | None
    display_until: wire.Timestamp | None
    updates_until: wire.Timestamp | None
    confirmation_expires_at: wire.Timestamp | None
    mutation_expires_at: wire.Timestamp | None

    @model_validator(mode="after")
    def check_intervals(self):
        checked, use_end, display_end, confirmed, mutation_end, _ = [
            wire.timestamp(value) if value is not None else None for value in (
                self.checked_at, self.access_ends_at, self.display_until,
                self.confirmation_expires_at, self.mutation_expires_at, self.updates_until,
            )
        ]
        mutation = self.publish_allowed or self.edit_allowed or self.update_allowed
        if (
            ((use_end is None) != (display_end is None))
            or (use_end is not None and not use_end <= display_end <= use_end + timedelta(days=14))
            or (mutation_end is not None) != mutation
            or (confirmed is not None) != (self.display_allowed or mutation)
            or (self.display_allowed and (not checked < confirmed <= checked + DISPLAY_LIMIT
                                            or display_end is not None and confirmed > display_end))
            or (mutation and (self.status != "confirmed" or not checked < mutation_end <= checked + FRESH
                              or mutation_end > confirmed or use_end is not None and mutation_end > use_end))
            or (self.status in {"unavailable", "revoked", "expired"} and (self.display_allowed or mutation))
            or (self.status == "display_grace" and (not self.display_allowed or use_end is None or checked < use_end))
        ):
            raise ValueError("Invalid Studio rights dates")
        return self

    def allows(self, operation: Literal["display", "publish"], *, now) -> bool:
        deadline = self.confirmation_expires_at if operation == "display" else self.mutation_expires_at
        flag = self.display_allowed if operation == "display" else self.publish_allowed
        return bool(flag and wire.timestamp(self.checked_at) <= now < wire.timestamp(deadline))

    def status_view(self) -> dict:
        now = wire.now()
        display = self.allows("display", now=now)
        publish = self.allows("publish", now=now)
        if self.display_until and now >= wire.timestamp(self.display_until):
            status = "revoked" if self.status == "revoked" else "expired"
        elif not (display or publish) and self.status not in {"revoked", "expired"}:
            status = "unavailable"
        elif display and not publish and self.access_ends_at and now >= wire.timestamp(self.access_ends_at):
            status = "display_grace"
        else:
            status = self.status
        return {"status": status, "kind": "term" if self.access_ends_at else "perpetual",
                "display_allowed": display, "publish_allowed": publish, "access_ends_at": self.access_ends_at,
                "display_until": self.display_until, "updates_until": self.updates_until,
                "confirmation_expires_at": self.confirmation_expires_at,
                "version": self.version.removeprefix("v")}


@dataclass(frozen=True)
class Trust:
    profile: str
    service_id: str
    installation_id: UUID | None
    pins: Pins
    key: rsa.RSAPublicKey

    def pin(self, version: str | None = None) -> Pin | None:
        selected = self.pins.current_version if version is None else version
        return next((pin for pin in self.pins.releases if pin.storefront_version == selected), None)

    def verify(self, document: str, scope: Scope, pin: Pin, *, now) -> Decision:
        if len(document) > legacy.MAX_DOCUMENT:
            raise StudioReleaseError("studio_release_invalid")
        prefix, body, signature = document.encode("ascii").split(b".")
        if prefix != PREFIX:
            raise StudioReleaseError("studio_release_invalid")
        self.key.verify(legacy._decode(signature), prefix + b"." + body, padding.PKCS1v15(), hashes.SHA256())
        raw = legacy._decode(body)
        decision = Decision.model_validate_json(raw)
        if (
            wire.canonical_json(decision.model_dump(mode="json", by_alias=True)) != raw
            or decision.scope != scope
            or (scope.profile, scope.service_id, scope.installation_id) != (self.profile, self.service_id, self.installation_id)
            or (decision.publisher_id, decision.release_id, decision.asset_id, decision.version, decision.asset_sha256)
            != (self.pins.publisher_id, pin.release_id, pin.asset_id, pin.version, pin.sha256)
            or wire.timestamp(decision.checked_at) > now
        ):
            raise StudioReleaseError("studio_release_invalid")
        return decision


def enabled() -> bool:
    return os.getenv("STUDIO_RELEASE_ENABLED") == "1"


def schema_ready(session) -> bool:
    return bool(session.scalar(text("""
        SELECT to_regclass('public.storefront_studio_drafts') IS NOT NULL
           AND to_regclass('public.storefront_studio_designs') IS NOT NULL
           AND to_regclass('public.storefront_studio_assignments') IS NOT NULL
           AND EXISTS (
               SELECT FROM pg_catalog.pg_attribute
               WHERE attrelid=to_regclass('public.storefront_studio_decisions')
                 AND attname='peer_denied_at' AND NOT attisdropped
           )
    """)))


def trust_configuration() -> Trust | None:
    if not enabled():
        return None
    try:
        mode = integration_access_mode()
        if mode not in {"saas", "on-prem"}:
            return None
        name = os.environ["STUDIO_RELEASE_SERVICE_ID"]
        key_path = Path(os.environ["STUDIO_RELEASE_PUBLIC_KEY_FILE"])
        pins_path = Path(os.environ["STUDIO_RELEASE_PINS_FILE"])
        if not key_path.is_absolute() or not pins_path.is_absolute():
            return None
        key = serialization.load_pem_public_key(legacy._read_file(key_path, legacy.MAX_KEY))
        if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 2048:
            return None
        profile = "saas-release-v1" if mode == "saas" else "onprem-release-v1"
        installation = wire.canonical_uuid(os.environ["STUDIO_RELEASE_INSTALLATION_ID"]) if mode == "on-prem" else None
        Scope(profile=profile, service_id=name, installation_id=installation, assignment_id=uuid4(),
              store_id="validation", owner_revision=1)
        pins = Pins.model_validate_json(legacy._read_file(pins_path, 32_768))
        return Trust(profile, name, installation, pins, key)
    except (*_BAD_INPUT, KeyError):
        return None


def current_owner(session, tenant_id: str, *, lock: bool = False):
    if saas_legal.store_access_error(tenant_id) is not None:
        return None
    query = """
        SELECT membership.user_id, revision.revision
        FROM seller_memberships AS membership
        JOIN saas_connector_owner_revisions AS revision USING (tenant_id)
        JOIN tenants AS shop ON shop.id = membership.tenant_id
        JOIN users AS account ON account.id = membership.user_id
        WHERE membership.tenant_id = :tenant AND membership.role = 'owner' AND membership.revoked_at IS NULL
          AND shop.enabled AND account.is_confirmed
    """
    if lock:
        query += " FOR SHARE OF membership, account"
    owner = session.execute(text(query), {"tenant": tenant_id}).one_or_none()
    if owner is None:
        return None
    if lock:
        # Membership-trigger writes allocate a new revision. Read it again after waiting for the lock.
        fresh = current_owner(session, tenant_id)
        if fresh != owner:
            return None
    return owner


def start_request(session, tenant_id: str, session_id: int, revision: int, trust: Trust) -> EnrollmentRequest:
    instant = wire.now()
    # The legacy profile projects this database revision as decimal text. Release-v1 uses the int64 directly.
    scope = Scope(profile=trust.profile, service_id=trust.service_id, assignment_id=uuid4(), store_id=tenant_id,
                  installation_id=trust.installation_id, owner_revision=revision)
    request = EnrollmentRequest(schema=REQUEST_SCHEMA, scope=scope, created_at=wire.stamp(instant),
                                expires_at=wire.stamp(instant + ENROLLMENT_TTL), nonce=token_hex(32))
    session.execute(text("""
        INSERT INTO storefront_studio_assignments (tenant_id, assignment_id, owner_revision, session_id, request)
        VALUES (:tenant, :assignment, :revision, :session_id, CAST(:request AS jsonb))
    """), {"tenant": tenant_id, "assignment": scope.assignment_id, "revision": revision, "session_id": session_id,
           "request": request.model_dump_json(by_alias=True)})
    return request


def request_digest(request: EnrollmentRequest) -> str:
    return hashlib.sha256(wire.canonical_json(request.model_dump(mode="json", by_alias=True))).hexdigest()


def live_onprem_request(session, tenant_id: str, user_id: int, revision: int):
    """Find the still-live attempt while the caller holds the shop lock."""
    row = session.execute(text("""
        SELECT a.session_id, a.request
        FROM storefront_studio_assignments AS a
        JOIN access_tokens AS t ON t.id=a.session_id
        WHERE a.tenant_id=:tenant AND a.owner_revision=:revision AND a.confirmed_at IS NULL
          AND t.user_id=:user AND t.revoked_at IS NULL AND t.expires_at>:now
          AND CAST(a.request->>'expires_at' AS timestamptz)>:now
        ORDER BY a.assignment_id LIMIT 1
    """), {"tenant": tenant_id, "user": user_id, "revision": revision, "now": wire.now()}).one_or_none()
    if row is None:
        return None
    return row.session_id, EnrollmentRequest.model_validate_json(wire.canonical_json(row.request))


def read_assignment(session, tenant_id: str, assignment_id: UUID, *, lock: bool = False):
    query = """
        SELECT request, session_id, registered, confirmed_at
        FROM storefront_studio_assignments WHERE tenant_id=:tenant AND assignment_id=:assignment
    """
    if lock:
        query += " FOR UPDATE"
    return session.execute(text(query), {"tenant": tenant_id, "assignment": assignment_id}).one_or_none()


def decision_for(session, tenant_id: str, trust: Trust, pin: Pin, *, assignment_id: UUID | None = None,
                 confirmed_only: bool = True) -> Decision | None:
    owner = current_owner(session, tenant_id)
    if owner is None:
        return None
    query = """
        SELECT a.assignment_id, a.request, d.document, d.peer_denied_at
        FROM storefront_studio_assignments AS a
        JOIN storefront_studio_decisions AS d USING (tenant_id, assignment_id)
        WHERE a.tenant_id=:tenant AND a.owner_revision=:revision AND d.release_id=:release AND a.registered
          AND (:assignment IS NULL OR a.assignment_id=:assignment)
          AND (NOT :confirmed OR a.confirmed_at IS NOT NULL)
        ORDER BY a.confirmed_at DESC NULLS LAST, d.sequence DESC
        LIMIT 1
    """
    row = session.execute(text(query), {"tenant": tenant_id, "revision": owner.revision, "release": pin.release_id,
                                      "assignment": assignment_id, "confirmed": confirmed_only}).one_or_none()
    if row is None or row.peer_denied_at is not None:
        return None
    try:
        scope = EnrollmentRequest.model_validate_json(json.dumps(row.request)).scope
        if (scope.store_id, scope.assignment_id, scope.owner_revision) != (tenant_id, row.assignment_id, owner.revision):
            return None
        return trust.verify(row.document, scope, pin, now=wire.now())
    except _BAD_INPUT:
        return None


def ingest(session, tenant_id: str, trust: Trust, scope: Scope, pin: Pin, document: str, *,
           terminal_revocation: bool = False) -> Decision:
    assignment = read_assignment(session, tenant_id, scope.assignment_id, lock=True)
    owner = current_owner(session, tenant_id, lock=True)
    if (
        assignment is None or not assignment.registered or owner is None or owner.revision != scope.owner_revision
        or EnrollmentRequest.model_validate_json(json.dumps(assignment.request)).scope != scope
    ):
        raise StudioReleaseError("studio_release_scope_changed")
    decision = trust.verify(document, scope, pin, now=wire.now())
    keys = {"tenant": tenant_id, "assignment": scope.assignment_id, "release": pin.release_id}
    previous = session.execute(text("""
        SELECT sequence, document, peer_denied_at FROM storefront_studio_decisions
        WHERE tenant_id=:tenant AND assignment_id=:assignment AND release_id=:release
    """), keys).one_or_none()
    if previous:
        if previous.peer_denied_at is not None and wire.timestamp(decision.checked_at) <= previous.peer_denied_at:
            raise StudioReleaseError("studio_release_observation_stale")
        if previous.document == document:
            return decision
        previous_decision = trust.verify(previous.document, scope, pin, now=wire.now())
        if terminal_revocation and previous_decision.status == "revoked" and decision.status != "revoked":
            raise StudioReleaseError("studio_release_observation_stale")
        if decision.sequence <= previous.sequence or decision.checked_at < previous_decision.checked_at:
            raise StudioReleaseError("studio_release_observation_stale")
    session.execute(text("""
        INSERT INTO storefront_studio_decisions (tenant_id, assignment_id, release_id, sequence, document)
        VALUES (:tenant, :assignment, :release, :sequence, :document)
        ON CONFLICT (tenant_id, assignment_id, release_id) DO UPDATE
        SET sequence=excluded.sequence, document=excluded.document, peer_denied_at=NULL
    """), {**keys, "sequence": decision.sequence, "document": document})
    return decision


def active_request(session, tenant_id: str, assignment_id: UUID, *, require_session: bool = False):
    assignment = read_assignment(session, tenant_id, assignment_id, lock=True)
    owner = current_owner(session, tenant_id, lock=True)
    if assignment is None or owner is None:
        raise StudioReleaseError("studio_release_scope_changed")
    request = EnrollmentRequest.model_validate_json(json.dumps(assignment.request))
    if (request.scope.store_id, request.scope.assignment_id, request.scope.owner_revision) != (
        tenant_id, assignment_id, owner.revision,
    ):
        raise StudioReleaseError("studio_release_scope_changed")
    instant = wire.now()
    if (require_session or assignment.confirmed_at is None) and (
        wire.timestamp(request.expires_at) <= instant or not session.scalar(text("""
            SELECT true FROM access_tokens
            WHERE id=:session AND user_id=:owner AND revoked_at IS NULL AND expires_at>:now
        """), {"session": assignment.session_id, "owner": owner.user_id, "now": instant})
    ):
        raise StudioReleaseError("studio_release_request_expired")
    return assignment, request


def mark_registered(session, tenant_id: str, assignment_id: UUID) -> None:
    session.execute(text("""
        UPDATE storefront_studio_assignments SET registered=true WHERE tenant_id=:tenant AND assignment_id=:assignment
    """), {"tenant": tenant_id, "assignment": assignment_id})


def mark_confirmed(session, tenant_id: str, assignment_id: UUID) -> None:
    session.execute(text("""
        UPDATE storefront_studio_assignments SET confirmed_at=COALESCE(confirmed_at, :now)
        WHERE tenant_id=:tenant AND assignment_id=:assignment
    """), {"tenant": tenant_id, "assignment": assignment_id, "now": wire.now()})


def request_for_operator(session, tenant_id: str, assignment_id: UUID) -> EnrollmentRequest:
    """Export a pending request to the trusted publisher, never account or session data."""
    assignment, request = active_request(session, tenant_id, assignment_id)
    if assignment.confirmed_at is not None:
        raise StudioReleaseError("studio_release_request_expired")
    mark_registered(session, tenant_id, assignment_id)
    return request


def _operator_command(args, document: str | None):
    from .seller_memberships import lock_active_shop
    from .studio_release_onprem import enabled as delivery_enabled

    trust = trust_configuration()
    if trust is None:
        raise StudioReleaseError("studio_release_unavailable")
    with session_scope(tenant_id=args.shop) as session:
        if not schema_ready(session):
            raise StudioReleaseError("studio_release_unavailable")
        lock_active_shop(session, args.shop)
        if args.command == "request":
            request = request_for_operator(session, args.shop, args.assignment)
            return {"request": request.model_dump(mode="json", by_alias=True), "request_sha256": request_digest(request)}
        pin = trust.pin(args.version)
        if pin is None:
            raise StudioReleaseError("studio_release_unavailable")
        if delivery_enabled():
            raise StudioReleaseError("studio_release_delivery_required")
        _, request = active_request(session, args.shop, args.assignment)
        decision = ingest(session, args.shop, trust, request.scope, pin, document)
        return {"status": decision.status, "sequence": decision.sequence}


def main(argv=None):
    """Exchange files only with a trusted operator over an independent channel."""
    from fastapi import HTTPException
    from sqlalchemy.exc import SQLAlchemyError

    parser = argparse.ArgumentParser(description=main.__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("request", "import-decision"):
        command = commands.add_parser(name)
        command.add_argument("shop")
        command.add_argument("assignment", type=wire.canonical_uuid)
        if name == "import-decision":
            command.add_argument("version")
    args = parser.parse_args(argv)
    try:
        if args.command == "import-decision":
            raw = sys.stdin.buffer.read(legacy.MAX_DOCUMENT + 2).removesuffix(b"\n")
            if not 0 < len(raw) <= legacy.MAX_DOCUMENT:
                raise StudioReleaseError("studio_release_invalid")
            document = raw.decode("ascii")
        else:
            document = None
        result = _operator_command(args, document)
    except (*_BAD_INPUT, HTTPException, SQLAlchemyError):
        print("Studio release operation rejected.", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
