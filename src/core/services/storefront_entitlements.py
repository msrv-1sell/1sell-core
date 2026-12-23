"""Verify and install offline rights for the bundled Studio Pro preset."""

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import stat
import sys
import time
from contextlib import contextmanager
from fcntl import LOCK_EX, flock
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal

from cryptography import exceptions
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ..mw.tenant import integration_access_mode
from ..versions import APPEARANCE_COMPATIBILITY


PREFIX = b"1sell-storefront-v1"
STOREFRONT_ID = "studio-pro"
PREVIEW_1_0_0_CARD = "1aa20b54fb17a206bfaee74a09d958b84923803198dbecf26b3c3288af92342a"
LEGACY_1_0_0_CARD = "a3693a3b2dd95902e4b89c83abf283b5c2eaf118ee9b466b7c2717fd6cf75ec6"
LEGACY_CARD_PUBLISHER = "Studio Demo"
VERSION_PATTERN = r"^(0|[1-9][0-9]{0,8})[.](0|[1-9][0-9]{0,8})[.](0|[1-9][0-9]{0,8})$"
MAX_DOCUMENT = 16 * 1024
MAX_STATE = 1024 * 1024
MAX_KEY = 16 * 1024
MAX_VALIDITY = 86_400
STATE_FILE = "state.json"
INITIALIZED_FILE = ".initialized"
_B64U = re.compile(rb"[A-Za-z0-9_-]+")
UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
DIGEST_PATTERN = r"^[a-f0-9]{64}$"
CanonicalUUID = Annotated[str, StringConstraints(pattern=UUID_PATTERN)]
Identifier = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
Digest = Annotated[str, StringConstraints(pattern=DIGEST_PATTERN)]
PositiveInteger = Annotated[int, Field(ge=1, le=2**63 - 1)]
Timestamp = Annotated[int, Field(ge=0, le=2**63 - 1)]
_INVALID = (OSError, ValueError, TypeError, RecursionError, exceptions.InvalidSignature, exceptions.UnsupportedAlgorithm)


class EntitlementError(ValueError):
    """Report a safe error while importing an untrusted document."""


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Claims(StrictModel):
    license_id: CanonicalUUID
    publisher_id: Identifier
    installation_id: CanonicalUUID
    tenant_id: Identifier
    purchase_id: PositiveInteger
    storefront_id: Literal["studio-pro"]
    storefront_version: Annotated[str, StringConstraints(pattern=VERSION_PATTERN)]
    storefront_sha256: Digest
    status: Literal["active", "revoked"]
    sequence: PositiveInteger
    issued_at: Timestamp
    valid_until: Timestamp
    expires_at: Timestamp

    @model_validator(mode="after")
    def check_deadline(self):
        if self.valid_until > self.expires_at or (
            self.status == "active" and not 0 < self.valid_until - self.issued_at <= MAX_VALIDITY
        ):
            raise ValueError("Invalid entitlement window")
        return self


class Record(StrictModel):
    license_id: CanonicalUUID
    purchase_id: PositiveInteger
    sequence: PositiveInteger
    revoked: bool
    document_sha256: Digest
    document: Annotated[str, StringConstraints(min_length=1, max_length=MAX_DOCUMENT)]


class Trust(StrictModel):
    installation_id: CanonicalUUID
    publisher_id: Identifier
    key_sha256: Digest


class State(Trust):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    records: dict[Identifier, Record]


def canonical_json(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def card_digest(card: dict) -> str:
    return _digest(canonical_json({key: value for key, value in card.items() if key != "selectable"}))


def _decode(value: bytes) -> bytes:
    if _B64U.fullmatch(value) is None:
        raise EntitlementError("Invalid entitlement encoding.")
    try:
        decoded = base64.b64decode(value + b"=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except binascii.Error:
        raise EntitlementError("Invalid entitlement encoding.") from None
    if base64.urlsafe_b64encode(decoded).rstrip(b"=") != value:
        raise EntitlementError("Noncanonical entitlement encoding.")
    return decoded


def _verify(document: bytes, public_key: rsa.RSAPublicKey, trust: Trust) -> Claims:
    if len(document) > MAX_DOCUMENT:
        raise EntitlementError("Entitlement document exceeds the size limit.")
    prefix, body, signature = document.split(b".")
    if prefix != PREFIX:
        raise EntitlementError("Unrecognized entitlement document.")
    public_key.verify(_decode(signature), prefix + b"." + body, padding.PKCS1v15(), hashes.SHA256())
    payload = _decode(body)
    claims = Claims.model_validate_json(payload)
    if canonical_json(claims.model_dump()) != payload:
        raise EntitlementError("Entitlement JSON must be canonical.")
    if claims.publisher_id != trust.publisher_id or claims.installation_id != trust.installation_id:
        raise EntitlementError("Entitlement has a different publisher or installation.")
    return claims


def configured() -> bool:
    return integration_access_mode() == "on-prem" and bool(os.getenv("STOREFRONT_ENTITLEMENTS_STATE_DIR"))


def configured_card() -> bytes | None:
    value = os.getenv("STOREFRONT_ENTITLEMENTS_CARD_FILE")
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        raise EntitlementError("Configure an absolute storefront card path.")
    return _read_file(path, MAX_DOCUMENT)


def _read_file(path: Path, limit: int, *, owner: int | None = None) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        forbidden = 0o022 if owner is None else 0o037
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_mode & forbidden or (owner is not None and info.st_uid != owner)):
            raise EntitlementError("Unsafe entitlement file.")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise EntitlementError("Entitlement file exceeds the size limit.")
    return data


def _configuration() -> tuple[Path, int, rsa.RSAPublicKey, Trust]:
    if not configured():
        raise EntitlementError("Offline storefront entitlements are disabled.")
    directory = Path(os.environ["STOREFRONT_ENTITLEMENTS_STATE_DIR"])
    key_file = Path(os.getenv("STOREFRONT_ENTITLEMENTS_PUBLIC_KEY_FILE", ""))
    if not directory.is_absolute() or not key_file.is_absolute():
        raise EntitlementError("Configure absolute entitlement paths.")
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o027:
        raise EntitlementError("Unsafe entitlement state directory.")
    key = serialization.load_pem_public_key(_read_file(key_file, MAX_KEY))
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 2048:
        raise EntitlementError("An RSA public key of at least 2048 bits is required.")
    trust = Trust(
        installation_id=os.getenv("STOREFRONT_ENTITLEMENTS_INSTALLATION_ID", ""),
        publisher_id=os.getenv("STOREFRONT_ENTITLEMENTS_PUBLISHER_ID", ""),
        key_sha256=_digest(key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)),
    )
    return directory, info.st_uid, key, trust


def _state(directory: Path, owner: int, trust: Trust) -> State:
    marker = _read_file(directory / INITIALIZED_FILE, MAX_KEY, owner=owner)
    if marker != canonical_json(trust.model_dump()):
        raise EntitlementError("Entitlement state has a different trust configuration.")
    data = _read_file(directory / STATE_FILE, MAX_STATE, owner=owner)
    state = State.model_validate_json(data)
    if data != canonical_json(state.model_dump()):
        raise EntitlementError("Entitlement state is not canonical.")
    if any(getattr(state, name) != value for name, value in trust.model_dump().items()):
        raise EntitlementError("Entitlement state has a different trust configuration.")
    return state


def _record(claims: Claims, document: bytes) -> Record:
    return Record(license_id=claims.license_id, purchase_id=claims.purchase_id, sequence=claims.sequence,
                  revoked=claims.status == "revoked", document_sha256=_digest(document), document=document.decode("ascii"))


def _checked_record(record: Record, tenant_id: str, key: rsa.RSAPublicKey, trust: Trust) -> Claims:
    document = record.document.encode("ascii")
    claims = _verify(document, key, trust)
    if claims.tenant_id != tenant_id or _record(claims, document) != record:
        raise EntitlementError("Entitlement state does not match the stored document.")
    return claims


def _matches_card(claims: Claims, card: dict) -> bool:
    digest = card_digest(card)
    # Keep already signed 1.0.0 rights after the bundled preview's publisher label changed.
    hashes_match = digest == claims.storefront_sha256 or (
        card["version"] == "1.0.0" and digest == PREVIEW_1_0_0_CARD and claims.storefront_sha256 == LEGACY_1_0_0_CARD
    )
    return (
        card["id"] == claims.storefront_id
        and card["version"] == claims.storefront_version
        and card["kind"] == "template"
        and card["distribution"] == "commercial"
        and card["compatibility"] == APPEARANCE_COMPATIBILITY
        and hashes_match
    )


def allows(tenant_id: str, card: dict) -> bool:
    if not configured() or card["id"] != STOREFRONT_ID:
        return False
    try:
        directory, owner, key, trust = _configuration()
        record = _state(directory, owner, trust).records.get(tenant_id)
        if record is None or record.revoked:
            return False
        claims = _checked_record(record, tenant_id, key, trust)
        return claims.issued_at <= int(time.time()) < claims.valid_until and _matches_card(claims, card)
    except _INVALID:
        return False


@contextmanager
def _write_lock(directory: Path, owner: int):
    if owner != os.geteuid():
        raise EntitlementError("The operator must own the entitlement state directory.")
    descriptor = os.open(directory / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1 or info.st_mode & 0o077:
            raise EntitlementError("Unsafe entitlement lock file.")
        flock(stream.fileno(), LOCK_EX)
        yield


def _write_file(path: Path, contents: bytes):
    if len(contents) > MAX_STATE:
        raise EntitlementError("Entitlement state exceeds its size limit.")
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            group = path.parent.stat().st_gid
            if os.fstat(stream.fileno()).st_gid != group:
                os.fchown(stream.fileno(), -1, group)
            os.fchmod(stream.fileno(), 0o640)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            temporary.unlink(missing_ok=True)


def initialize() -> str:
    directory, owner, _, trust = _configuration()
    with _write_lock(directory, owner):
        if os.path.lexists(directory / INITIALIZED_FILE):
            _state(directory, owner, trust)
            return "unchanged"
        empty = canonical_json(State(**trust.model_dump(), schema_version=1, records={}).model_dump())
        if os.path.lexists(directory / STATE_FILE):
            if _read_file(directory / STATE_FILE, MAX_STATE, owner=owner) != empty:
                raise EntitlementError("Restore the prior entitlement state before initializing.")
        else:
            _write_file(directory / STATE_FILE, empty)
        _write_file(directory / INITIALIZED_FILE, canonical_json(trust.model_dump()))
    return "initialized"


def import_document(document: bytes) -> str:
    # The input never supplies a card. Revocation still works if the operator removed it.
    from .storefront_catalog import installed_commercial_card

    directory, owner, key, trust = _configuration()
    claims = _verify(document, key, trust)
    with _write_lock(directory, owner):
        now = int(time.time())
        if claims.issued_at > now or (claims.status == "active" and now >= claims.valid_until):
            raise EntitlementError("Entitlement document is outside its validity window.")
        if claims.status == "active":
            card = installed_commercial_card()
            if card is None or not _matches_card(claims, card):
                raise EntitlementError("Entitlement does not match the installed storefront card.")
        state = _state(directory, owner, trust)
        previous = state.records.get(claims.tenant_id)
        record = _record(claims, document)
        if previous is not None:
            if previous == record:
                return "unchanged"
            prior_claims = _checked_record(previous, claims.tenant_id, key, trust)
            _require_successor(prior_claims, claims)
        elif any(item.license_id == claims.license_id or item.purchase_id == claims.purchase_id
                 for item in state.records.values()):
            raise EntitlementError("Entitlement is already bound to another shop.")
        state.records[claims.tenant_id] = record
        _write_file(directory / STATE_FILE, canonical_json(state.model_dump()))
    return "imported"


def _require_successor(previous: Claims, next_claims: Claims) -> None:
    binding_fields = ("license_id", "purchase_id", "storefront_id", "expires_at")
    if any(getattr(previous, field) != getattr(next_claims, field) for field in binding_fields):
        raise EntitlementError("Entitlement renewal must preserve the purchase, storefront and paid expiry.")
    if previous.status == "revoked":
        raise EntitlementError("The entitlement has been revoked.")
    if next_claims.sequence <= previous.sequence or next_claims.issued_at < previous.issued_at:
        raise EntitlementError("Entitlement document is older than or conflicts with the installed document.")
    prior_version = tuple(map(int, previous.storefront_version.split(".")))
    next_version = tuple(map(int, next_claims.storefront_version.split(".")))
    if next_version < prior_version or (
        next_version == prior_version and next_claims.storefront_sha256 != previous.storefront_sha256
    ):
        raise EntitlementError("Entitlement renewal must preserve the card hash or use a newer release.")


class Parser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "Invalid command. Use --help for usage.\n")


def main(argv=None):
    parser = Parser(description=__doc__)
    parser.add_argument("command", choices=["init", "import"])
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            status = initialize()
        else:
            raw = sys.stdin.buffer.read(MAX_DOCUMENT + 2).removesuffix(b"\n")
            status = import_document(raw)
    except EntitlementError as error:
        print(str(error), file=sys.stderr)
        return 1
    except _INVALID:
        print("Entitlement operation rejected. Check the trusted configuration and document.", file=sys.stderr)
        return 1
    print(json.dumps({"status": status}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
