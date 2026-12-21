"""Server-approved admission and immutable evidence for SaaS self-service."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from hmac import compare_digest
import json
import os
import re
import secrets
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, StrictBool, StringConstraints, TypeAdapter, field_validator, model_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from ..mw.tenant import integration_access_mode
from ..repositories.email_outbox import EMAIL_LINK_TTLS
from .seller_memberships import seller_error

Version = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")]
Reference = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")]
DocumentKind = Literal["offer", "processing", "tariffs", "privacy", "ai"]
Mode = Literal["pilot", "required", "invalid"]


class StrictObject(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Acceptance(StrictObject):
    version: Version
    sha256: Digest
    accept_offer: StrictBool
    accept_processing: StrictBool

    @field_validator("accept_offer", "accept_processing")
    @classmethod
    def confirmed(cls, value):
        if not value:
            raise ValueError("An explicit confirmation is required")
        return value


class PublishedDocument(StrictObject):
    url: HttpUrl
    sha256: Digest

    @field_validator("url")
    @classmethod
    def public_url(cls, value):
        if (value.scheme != "https" or value.username is not None or value.password is not None
                or value.query is not None or value.fragment is not None or value.port != 443
                or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", value.host or "")):
            raise ValueError("An HTTPS document URL on a named host is required")
        return value


class Appendix(StrictObject):
    reference: Reference
    sha256: Digest


class Admission(StrictObject):
    user_id: Annotated[int, Field(gt=0, le=2**63 - 1)]
    slug: Slug
    hostname: Annotated[str, StringConstraints(min_length=3, max_length=253)]
    party: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
    authority_ref: Reference
    store_policy_ref: Reference
    data_route_ref: Reference
    allowed_features: Annotated[list[Literal["self_service_free"]], Field(min_length=1, max_length=1)]
    appendices: Annotated[list[Appendix], Field(min_length=1, max_length=20)]

    @field_validator("hostname", mode="before")
    @classmethod
    def normalized_hostname(cls, value):
        if isinstance(value, str):
            value = value.strip().lower().removesuffix(".")
            label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
            if re.fullmatch(rf"{label}(?:\.{label})+", value):
                return value
        raise ValueError("A store hostname is required")

    @field_validator("party")
    @classmethod
    def printable(cls, value):
        if not value.isprintable():
            raise ValueError("A printable organization name is required")
        return value

    @field_validator("appendices")
    @classmethod
    def distinct_appendices(cls, value):
        if len({item.reference for item in value}) != len(value):
            raise ValueError("Appendix references must be distinct")
        return sorted(value, key=lambda item: item.reference)


class Manifest(StrictObject):
    approved: StrictBool
    version: Version
    approval_ref: Reference
    documents: dict[DocumentKind, PublishedDocument]
    admissions: Annotated[list[Admission], Field(max_length=1000)]

    @field_validator("documents")
    @classmethod
    def complete(cls, documents):
        if set(documents) != {"offer", "processing", "tariffs", "privacy", "ai"}:
            raise ValueError("All five documents are required")
        return documents

    @field_validator("admissions")
    @classmethod
    def distinct_admissions(cls, admissions):
        if (len({item.user_id for item in admissions}) != len(admissions)
                or len({item.slug for item in admissions}) != len(admissions)):
            raise ValueError("Account IDs and slugs must be distinct")
        return admissions


class DocumentLinks(BaseModel):
    offer: str
    processing: str
    tariffs: str
    privacy: str
    ai: str


class Receipt(BaseModel):
    tenant_id: str
    version: Version
    sha256: Digest
    accepted_at: datetime
    slug: Slug
    hostname: str
    party: str
    documents: DocumentLinks


class Status(BaseModel):
    required: bool
    eligible: bool = False
    version: Version | None = None
    sha256: Digest | None = None
    slug: Slug | None = None
    hostname: str | None = None
    party: str | None = None
    documents: DocumentLinks | None = None
    receipt: Receipt | None = None


class StorePolicy(StrictObject):
    approved: StrictBool
    version: Version
    reference: Reference
    document: PublishedDocument


RestrictionReason = Literal["operator_review", "policy_review", "content_review"]
Timestamp = Annotated[AwareDatetime, Field(strict=False)]


class Restriction(StrictObject):
    reason: RestrictionReason
    decision_ref: Reference
    decided_at: Timestamp
    review_at: Timestamp
    release_ref: Reference | None = None
    released_at: Timestamp | None = None

    @model_validator(mode="after")
    def chronological(self):
        if (self.review_at < self.decided_at or (self.release_ref is None) != (self.released_at is None)
                or (self.released_at is not None and self.released_at < self.decided_at)):
            raise ValueError("Invalid restriction dates or release evidence")
        return self

    def active(self):
        return self.released_at is None or self.released_at > datetime.now(timezone.utc)


class StoreDecision(StrictObject):
    policy: StorePolicy | None
    restriction: Restriction | None


class RestrictionStatus(BaseModel):
    restricted: bool = False
    scope: Literal["store"] | None = None
    reason: RestrictionReason | None = None
    decided_at: datetime | None = None
    review_at: datetime | None = None


STORE_DECISIONS = TypeAdapter(dict[str, StoreDecision])
DRAFT_VERSIONS = {"ru-2026-12-15.1", "ru-2026-12-15.2"}


def mode() -> Mode:
    if integration_access_mode() != "saas":
        return "pilot"
    configured = os.getenv("SAAS_LEGAL_MODE", "pilot")
    return configured if configured in {"pilot", "required"} else "invalid"


def model_calls_allowed() -> bool:
    return mode() == "pilot"


def store_decision(tenant_id: str) -> StoreDecision | None:
    if mode() != "required":
        return None
    raw = os.getenv("SAAS_LEGAL_STORES", "")
    try:
        if not raw or len(raw.encode("utf-8")) > 262144:
            return None
        return STORE_DECISIONS.validate_python(json.loads(raw, object_pairs_hook=distinct_object)).get(tenant_id)
    except (ValueError, RecursionError):
        return None


def restriction_status(tenant_id: str) -> RestrictionStatus:
    decision = store_decision(tenant_id)
    restriction = decision.restriction if decision is not None else None
    if restriction is None or not restriction.active():
        return RestrictionStatus()
    return RestrictionStatus(restricted=True, scope="store", reason=restriction.reason,
                             decided_at=restriction.decided_at.astimezone(timezone.utc),
                             review_at=restriction.review_at.astimezone(timezone.utc))


def store_access_error(tenant_id: str) -> str | None:
    if mode() == "pilot":
        return None
    decision = store_decision(tenant_id)
    if decision is not None and decision.restriction is not None and decision.restriction.active():
        return "seller_store_restricted"
    policy = decision.policy if decision is not None else None
    if policy is None or not policy.approved or policy.version.casefold() in DRAFT_VERSIONS:
        return "store_legal_unavailable"
    return None


def require_store_policy(tenant_id: str):
    error = store_access_error(tenant_id)
    if error is not None:
        raise seller_error(403, error)


def registration_code_purpose(tenant_id: str) -> str | None:
    if mode() == "pilot":
        return None
    require_store_policy(tenant_id)
    decision = store_decision(tenant_id)
    content = canonical([tenant_id, decision.policy.model_dump(mode="json")])
    return "buyer-registration:" + sha256(content.encode()).hexdigest()


def require_sale_configuration(terms):
    from ..api.sale_terms import configured_sale_settings

    if mode() != "pilot" and configured_sale_settings(terms) is None:
        raise seller_error(403, "store_legal_unavailable")


def require_unrestricted_store(tenant_id: str):
    if restriction_status(tenant_id).restricted:
        raise seller_error(403, "seller_store_restricted")


def paid_authority_available() -> bool:
    return mode() == "pilot"


def require_paid_authority():
    if not paid_authority_available():
        raise seller_error(403, "seller_paid_legal_unavailable")


def canonical(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def distinct_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Repeated manifest key")
    return result


def approved_snapshot(user_id: int) -> dict | None:
    raw = os.getenv("SAAS_LEGAL_MANIFEST", "")
    try:
        if not raw or len(raw.encode("utf-8")) > 262144:
            return None
        manifest = Manifest.model_validate(json.loads(raw, object_pairs_hook=distinct_object))
    except (ValueError, RecursionError):
        return None
    if not manifest.approved or manifest.version.casefold() in DRAFT_VERSIONS:
        return None
    for entry in manifest.admissions:
        if entry.user_id == user_id:
            return {**manifest.model_dump(mode="json", exclude={"admissions"}), "admission": entry.model_dump(mode="json")}
    return None


def display_fields(snapshot: dict, digest: str | None = None) -> dict:
    admission = snapshot["admission"]
    return {"version": snapshot["version"], "sha256": digest or sha256(canonical(snapshot).encode()).hexdigest(),
            "slug": admission["slug"], "hostname": admission["hostname"], "party": admission["party"],
            "documents": {kind: document["url"] for kind, document in snapshot["documents"].items()}}


def require_acceptance(acceptance: Acceptance | None, version: str, digest: str):
    if acceptance is None:
        raise seller_error(422, "seller_legal_confirmation_required")
    if (acceptance.version, acceptance.sha256) != (version, digest):
        raise seller_error(409, "seller_legal_changed")


def reject_draft_acceptance(acceptance: Acceptance | None):
    if acceptance is not None and acceptance.version.casefold() in DRAFT_VERSIONS:
        raise seller_error(409, "seller_legal_changed")


def set_actor(session, user_id):
    session.execute(text("SELECT set_config('app.seller_legal_user_id', :user, true)"), {"user": str(user_id)})


def read_receipt(session, tenant_id, user_id):
    set_actor(session, user_id)
    row = session.execute(text("""
        SELECT r.tenant_id, r.accepted_at, r.snapshot, r.sha256
        FROM seller_legal_receipts r
        JOIN seller_memberships m ON (m.tenant_id, m.user_id) = (r.tenant_id, r.user_id)
        JOIN tenants t ON t.id = r.tenant_id AND t.self_service_owner_id = r.user_id
        JOIN users u ON u.id = r.user_id
        WHERE r.tenant_id=:tenant AND r.user_id=:user AND m.role='owner'
          AND m.revoked_at IS NULL AND t.enabled AND u.is_confirmed
    """), {"tenant": tenant_id, "user": user_id}).mappings().one_or_none()
    if row is not None:
        return Receipt(tenant_id=row["tenant_id"], accepted_at=row["accepted_at"].astimezone(timezone.utc),
                       **display_fields(row["snapshot"], row["sha256"]))
    return None


def record_receipt(session, tenant_id, user_id, snapshot, digest):
    set_actor(session, user_id)
    try:
        session.execute(text("""
            INSERT INTO seller_legal_receipts (tenant_id, user_id, sha256, snapshot, accept_offer, accept_processing)
            VALUES (:tenant, :user, :digest, CAST(:snapshot AS jsonb), true, true)
        """), {"tenant": tenant_id, "user": user_id, "digest": digest, "snapshot": canonical(snapshot)})
    except SQLAlchemyError:
        raise seller_error(503, "seller_legal_unavailable") from None


OTP_PURPOSE = "seller_legal_verification"
OTP_TTL = EMAIL_LINK_TTLS[OTP_PURPOSE]


def challenge_binding(user_id, email, acceptance: Acceptance) -> str:
    value = {"operation": OTP_PURPOSE, "user_id": user_id, "email": email, "legal": acceptance.model_dump()}
    return sha256(canonical(value).encode()).hexdigest()


def _code_digest(salt, binding, code):
    return sha256(f"{salt}:{binding}:{code}".encode()).hexdigest()


def _matches(challenge, code):
    salt, _, expected = challenge["code_hash"].partition(":")
    return compare_digest(_code_digest(salt, challenge["binding"], code), expected)


def _challenge(session, user_id):
    set_actor(session, user_id)
    return session.execute(text("""
        SELECT binding, code_hash, created_at, expires_at, attempts_left
        FROM seller_legal_challenges WHERE user_id=:user FOR UPDATE
    """), {"user": user_id}).mappings().one_or_none()


def issue_challenge(session, user_id, binding, now):
    previous = _challenge(session, user_id)
    if previous is not None and now - previous["created_at"] < timedelta(minutes=1):
        raise seller_error(429, "seller_verification_rate_limited")
    number = secrets.randbelow(1_000_000)
    code = f"{number:06d}"
    if previous is not None and _matches(previous, code):
        code = f"{(number + 1) % 1_000_000:06d}"
    salt = secrets.token_hex(16)
    session.execute(text("""
        INSERT INTO seller_legal_challenges (user_id, binding, code_hash, created_at, expires_at, attempts_left)
        VALUES (:user, :binding, :code, :now, :expires, 3)
        ON CONFLICT (user_id) DO UPDATE SET binding=excluded.binding, code_hash=excluded.code_hash,
            created_at=excluded.created_at, expires_at=excluded.expires_at, attempts_left=excluded.attempts_left
    """), {"user": user_id, "binding": binding, "code": f"{salt}:{_code_digest(salt, binding, code)}",
             "now": now, "expires": now + OTP_TTL})
    return code


def verify_challenge(session, user_id, binding, code, now):
    row = _challenge(session, user_id)
    if row is None or row["binding"] != binding or row["expires_at"] <= now or row["attempts_left"] == 0:
        return False
    if _matches(row, code):
        return True
    session.execute(text("UPDATE seller_legal_challenges SET attempts_left=attempts_left - 1 WHERE user_id=:user"),
                    {"user": user_id})
    return False


def consume_challenge(session, user_id):
    session.execute(text("DELETE FROM seller_legal_challenges WHERE user_id=:user"), {"user": user_id})
