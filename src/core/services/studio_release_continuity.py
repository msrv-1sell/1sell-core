"""Verify an explicit, separately signed final permit for a self-hosted Studio release."""

import argparse
import base64
import fcntl
import hashlib
import os
import stat
import sys
from contextlib import contextmanager
from hmac import compare_digest
from pathlib import Path
from secrets import token_hex
from tempfile import NamedTemporaryFile
from typing import Literal

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from ..db import session_scope
from ..mw.tenant import integration_access_mode
from . import studio_release as licenses
from . import studio_release_onprem as delivery
from . import studio_release_peer as peer
from . import studio_release_secrets as credentials
from .seller_memberships import lock_active_shop
from .studio_release_witness import owner_witness

PREFIX = b"1sell-studio-continuity-v1"
PROOF_PREFIX = b"1sell-studio-continuity-proof-v1"
PROOF_SCHEMA = "onesell.studio-continuity-proof.v1"
Identifier = licenses.legacy.Identifier
PositiveInteger = licenses.legacy.PositiveInteger
wire = licenses.wire


class Anchor(wire.StrictModel):
    sequence: PositiveInteger
    sha256: wire.Digest


class Seller(wire.StrictModel):
    seller_id: PositiveInteger
    repo_id: PositiveInteger
    github_repository_id: PositiveInteger


class Permit(Seller):
    schema_: Literal["onesell.studio-continuity.v1"] = Field(alias="schema")
    scope: licenses.Scope
    publisher_id: Identifier
    purchase_id: PositiveInteger
    purchase_kind: Literal["perpetual"]
    invoice_sha256: wire.Digest
    sequence: PositiveInteger
    release_id: PositiveInteger
    asset_id: PositiveInteger
    version: licenses.ReleaseVersion
    asset_sha256: wire.Digest
    owner_ref: wire.Digest
    publication_version: licenses.ScopeId
    issued_at: wire.Timestamp
    anchor: Anchor

    def allows(self, operation: Literal["display", "publish"], *, now) -> bool:
        return operation in {"display", "publish"} and wire.timestamp(self.issued_at) <= now

    def status_view(self) -> dict:
        return {"status": "confirmed", "kind": "perpetual", "source": "continuity",
                "display_allowed": True, "publish_allowed": True,
                "access_ends_at": None, "display_until": None, "updates_until": None,
                "confirmation_expires_at": None, "version": self.version.removeprefix("v")}


class State(wire.StrictModel):
    sequence: PositiveInteger
    document: str


def enabled() -> bool:
    return (integration_access_mode() == "on-prem" and os.getenv("STUDIO_DESIGN_ENABLED") == "1"
            and os.getenv("STUDIO_RELEASE_CONTINUITY_ENABLED") == "1")


def _file(setting: str, limit: int) -> bytes:
    return _read(Path(os.environ[setting]), limit)


def _read(path: Path, limit: int) -> bytes:
    if not path.is_absolute():
        raise ValueError("Invalid Studio continuity path")
    return licenses.legacy._read_file(path, limit)


def _permit(document: str, trust: licenses.Trust) -> Permit:
    config = Seller.model_validate_json(_file("STUDIO_RELEASE_CONTINUITY_TRUST_FILE", 4096))
    key = serialization.load_pem_public_key(_file("STUDIO_RELEASE_CONTINUITY_PUBLIC_KEY_FILE", licenses.legacy.MAX_KEY))
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 2048 or key.public_numbers() == trust.key.public_numbers():
        raise ValueError("Invalid Studio continuity issuer")
    prefix, body, signature = document.encode("ascii").split(b".")
    if prefix != PREFIX:
        raise ValueError("Invalid Studio continuity format")
    key.verify(licenses.legacy._decode(signature), prefix + b"." + body, padding.PKCS1v15(), hashes.SHA256())
    raw = licenses.legacy._decode(body)
    permit = Permit.model_validate_json(raw)
    if wire.canonical_json(permit.model_dump(mode="json", by_alias=True)) != raw or permit.sequence <= permit.anchor.sequence:
        raise ValueError("Noncanonical or stale Studio continuity permit")
    if (permit.seller_id, permit.repo_id, permit.github_repository_id) != (config.seller_id, config.repo_id, config.github_repository_id):
        raise ValueError("Studio continuity issuer differs from configuration")
    return permit


def _state_path(tenant_id: str) -> Path:
    directory = Path(os.environ["STUDIO_RELEASE_CONTINUITY_STATE_DIR"])
    if not directory.is_absolute():
        raise ValueError("Invalid Studio continuity path")
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Unsafe Studio continuity directory")
    name = hashlib.sha256(tenant_id.encode()).hexdigest()
    return directory / name


def _stored(path: Path) -> State | None:
    try:
        raw = licenses.legacy._read_file(path, licenses.legacy.MAX_DOCUMENT + 256, owner=os.geteuid())
    except FileNotFoundError:
        return None
    state = State.model_validate_json(raw)
    if wire.canonical_json(state.model_dump()) != raw or len(state.document) > licenses.legacy.MAX_DOCUMENT:
        raise ValueError("Invalid Studio continuity state")
    return state


@contextmanager
def _state_lock(path: Path):
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path.with_suffix(".lock"), flags, 0o600), "rb+") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise ValueError("Unsafe Studio continuity lock")
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _store(path: Path, permit: Permit, document: str) -> None:
    with _state_lock(path):
        old = _stored(path)
        if old is not None:
            if old.document == document and old.sequence == permit.sequence:
                return
            if old.sequence >= permit.sequence:
                raise ValueError("Older Studio continuity permit")
        state = State(sequence=permit.sequence, document=document)
        with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
            temporary = Path(staged.name)
            try:
                staged.write(wire.canonical_json(state.model_dump()))
                staged.flush()
                os.fsync(staged.fileno())
                os.replace(temporary, path)
                descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            finally:
                temporary.unlink(missing_ok=True)


def _anchor_matches(row, online: licenses.Decision, permit: Permit) -> bool:
    return (
        row.sequence == online.sequence == permit.anchor.sequence
        and hashlib.sha256(row.document.encode("ascii")).hexdigest() == permit.anchor.sha256
        and _eligible_observation(row, online, wire.timestamp(permit.issued_at))
        and online.allows("publish", now=wire.timestamp(permit.issued_at))
    )


def _eligible_observation(row, online: licenses.Decision, at) -> bool:
    checked = wire.timestamp(online.checked_at)
    return (
        row.peer_denied_at is None and row.published_at <= checked <= at < checked + licenses.FRESH
        and online.status == "confirmed" and online.access_ends_at is None and online.display_until is None
        and online.allows("display", now=at)
    )


def _observation(session, scope: licenses.Scope, pin: licenses.Pin, publication_version):
    tenant_id = scope.store_id
    return session.execute(text("""
        SELECT d.sequence, d.document, d.peer_denied_at, p.published_at
        FROM storefront_studio_decisions AS d
        JOIN storefront_studio_designs AS s
          ON s.tenant_id=d.tenant_id AND s.assignment_id=d.assignment_id AND s.release_id=d.release_id
        JOIN storefront_appearance_publications AS p ON p.tenant_id=s.tenant_id AND p.version=s.version
        JOIN storefront_appearance_templates AS t ON t.tenant_id=p.tenant_id AND t.version=p.version AND NOT t.is_draft
        WHERE d.tenant_id=:tenant AND d.assignment_id=:assignment AND d.release_id=:release
          AND p.version=:publication AND s.release_sha256=:digest
          AND t.storefront_id='studio-pro' AND t.storefront_version=:version
    """), {"tenant": tenant_id, "assignment": scope.assignment_id, "release": pin.release_id,
           "publication": publication_version, "digest": pin.sha256,
           "version": pin.storefront_version}).one_or_none()


def _accepted(session, tenant_id: str, trust: licenses.Trust, pin: licenses.Pin, permit: Permit) -> bool:
    shop, assignment, configured_pin = delivery.slot(trust, tenant_id)
    scope = permit.scope
    if (
        scope.store_id != tenant_id or shop != tenant_id or (assignment is not None and assignment != scope.assignment_id)
        or (scope.profile, scope.service_id, scope.installation_id) != (trust.profile, trust.service_id, trust.installation_id)
        or configured_pin != pin
        or (permit.publisher_id, permit.release_id, permit.asset_id, permit.version, permit.asset_sha256)
        != (trust.pins.publisher_id, pin.release_id, pin.asset_id, pin.version, pin.sha256)
        or wire.timestamp(permit.issued_at) > wire.now()
    ):
        return False
    owner = licenses.current_owner(session, tenant_id)
    key = credentials.owner_key("STUDIO_RELEASE_MTLS_OWNER_REF_KEY")
    if (owner is None or owner.revision != scope.owner_revision
            or not compare_digest(delivery.owner_reference(scope, owner.user_id, bytes.fromhex(key)), permit.owner_ref)):
        return False
    target = peer.target_for(session, tenant_id, trust, version=pin.storefront_version, assignment_id=assignment)
    if target is None or target.scope != scope:
        return False
    row = _observation(session, scope, pin, permit.publication_version)
    if row is None:
        return False
    observed = trust.verify(row.document, scope, pin, now=wire.now())
    return _anchor_matches(row, observed, permit)



def grant(session, tenant_id: str, trust: licenses.Trust | None, pin: licenses.Pin | None) -> Permit | None:
    if not enabled() or trust is None or pin is None or trust.profile != "onprem-release-v1":
        return None
    try:
        state = _stored(_state_path(tenant_id))
        if state is not None:
            permit = _permit(state.document, trust)
            if state.sequence == permit.sequence and _accepted(session, tenant_id, trust, pin, permit):
                return permit
    except (*licenses._BAD_INPUT, KeyError):
        return None
    return None


def active(session, tenant_id: str, trust: licenses.Trust | None) -> Permit | None:
    if not enabled() or trust is None or trust.profile != "onprem-release-v1":
        return None
    try:
        _, _, pin = delivery.slot(trust, tenant_id)
    except (*licenses._BAD_INPUT, KeyError):
        return None
    return grant(session, tenant_id, trust, pin)


def _signed_proof(payload: dict, trust: licenses.Trust, now) -> str:
    certificate = x509.load_pem_x509_certificate(_file("STUDIO_RELEASE_MTLS_CERT_FILE", 128 * 1024))
    key_path = Path(os.environ["STUDIO_RELEASE_MTLS_KEY_FILE"])
    key = serialization.load_pem_private_key(credentials.private_file(key_path, licenses.legacy.MAX_KEY), password=None)
    public = certificate.public_key()
    if (not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048
            or not isinstance(public, rsa.RSAPublicKey)
            or public.public_numbers() != key.public_key().public_numbers()
            or public.public_numbers() == trust.key.public_numbers()
            or not certificate.not_valid_before_utc <= now < certificate.not_valid_after_utc):
        raise ValueError("Invalid Studio installation certificate")
    body = base64.urlsafe_b64encode(wire.canonical_json(payload)).rstrip(b"=")
    unsigned = PROOF_PREFIX + b"." + body
    signature = key.sign(unsigned, padding.PKCS1v15(), hashes.SHA256())
    return (unsigned + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode("ascii")


def export_proof(tenant_id: str, version: str) -> dict:
    trust = licenses.trust_configuration() if enabled() else None
    remote = delivery.configured(trust, tenant_id)
    if remote is None or remote.store_id != tenant_id or remote.pin.storefront_version != version:
        raise ValueError("Studio continuity is unavailable")
    # Take the last live confirmation after the operator has drained periodic refreshes.
    delivery.refresh(tenant_id, version=version)
    with session_scope(tenant_id=tenant_id) as session:
        lock_active_shop(session, tenant_id)
        target = delivery._target(session, trust, remote)
        if target is None or target.publication_version is None:
            raise ValueError("Studio continuity publication is unavailable")
        scope, pin = target.scope, target.pin
        request = peer.WitnessRequest(
            scope=scope, purpose="publication", release_id=pin.release_id, asset_sha256=pin.sha256,
            request_sha256=None, publication_version=str(target.publication_version),
        )
        witness = owner_witness(session, trust, request, remote.owner_ref)
        row = _observation(session, scope, pin, target.publication_version)
        if row is None:
            raise ValueError("Studio continuity observation is unavailable")
        checked_at = wire.timestamp(witness["checked_at"])
        online = trust.verify(row.document, scope, pin, now=checked_at)
        if row.sequence != online.sequence or not _eligible_observation(row, online, checked_at):
            raise ValueError("Studio continuity observation is unavailable")
        proof = _signed_proof({
            "schema": PROOF_SCHEMA, "scope": witness["scope"], "publication_version": witness["publication_version"],
            "publisher_id": trust.pins.publisher_id, "owner_ref": witness["owner_ref"],
            "checked_at": witness["checked_at"], "nonce": token_hex(32), "online_sequence": online.sequence,
            "online_sha256": hashlib.sha256(row.document.encode("ascii")).hexdigest(),
            "release_id": pin.release_id, "asset_id": pin.asset_id, "version": pin.version, "asset_sha256": pin.sha256,
        }, trust, checked_at)
        return {"proof": proof, "online_decision": row.document}


def install(tenant_id: str, version: str, document: str) -> None:
    trust = licenses.trust_configuration() if enabled() else None
    pin = trust.pin(version) if trust and trust.profile == "onprem-release-v1" else None
    if pin is None or not 0 < len(document) <= licenses.legacy.MAX_DOCUMENT:
        raise ValueError("Studio continuity is unavailable")
    permit = _permit(document, trust)
    with session_scope(tenant_id=tenant_id) as session:
        lock_active_shop(session, tenant_id)
        if not licenses.schema_ready(session) or not _accepted(session, tenant_id, trust, pin, permit):
            raise ValueError("Studio continuity is unavailable")
        _store(_state_path(tenant_id), permit, document)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Manage a private final Studio continuity permit")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("proof", "install"):
        command = commands.add_parser(name)
        command.add_argument("tenant_id")
        command.add_argument("version")
    args = parser.parse_args(argv)
    try:
        if args.command == "proof":
            sys.stdout.buffer.write(wire.canonical_json(export_proof(args.tenant_id, args.version)) + b"\n")
        else:
            document = sys.stdin.buffer.read(licenses.legacy.MAX_DOCUMENT + 2).removesuffix(b"\n").decode("ascii")
            install(args.tenant_id, args.version, document)
            print("Studio continuity permit installed.")
    except (*licenses._BAD_INPUT, HTTPException, SQLAlchemyError, KeyError):
        print("Studio continuity operation rejected.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
