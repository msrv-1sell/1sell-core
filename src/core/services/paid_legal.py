"""Verify operator CMS attestations without changing tariffs or moving money."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from uuid import UUID

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from sqlalchemy import text

from . import saas_legal
from .seller_memberships import seller_error


MAX_EVIDENCE_BYTES = 32 * 1024
Positive = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
Reference = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$")]
Plan = Literal["pro", "enterprise"]


class StrictObject(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Revision(StrictObject):
    version: Identifier
    sha256: Digest

    @field_validator("version")
    @classmethod
    def reject_draft(cls, value):
        if value.casefold() in saas_legal.DRAFT_VERSIONS:
            raise ValueError("An approved revision is required")
        return value


class Trust(StrictObject):
    audience: Identifier
    contracts_certificate: str | None = None
    settlement_certificate: str | None = None
    revoked_certificates: list[Digest] = Field(default_factory=list, max_length=100)
    revoked_authorities: list[Digest] = Field(default_factory=list, max_length=100)
    pro_revision: Revision | None = None
    enterprise_revision: Revision | None = None


class Attestation(StrictObject):
    audience: Identifier
    evidence_id: UUID
    tenant_id: Identifier
    issued_at: AwareDatetime
    valid_until: AwareDatetime

    @field_validator("issued_at", "valid_until", mode="before")
    @classmethod
    def utc_boundary(cls, value):
        if not isinstance(value, str):
            raise ValueError("A UTC date and time is required")
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.utcoffset() != timedelta(0) or "T" not in value:
            raise ValueError("A UTC date and time is required")
        return date


class EnterpriseBasis(StrictObject):
    agreement_sha256: Digest
    limits_sha256: Digest
    sla_sha256: Digest
    settlement_sha256: Digest
    processing_sha256: Digest


class Offer(Attestation):
    kind: Literal["hosting-contract-verification-v1"]
    plan: Plan
    sequence: Positive
    owner_user_id: Positive
    authority_sha256: Digest
    authority_valid_until: AwareDatetime
    store_policy_sha256: Digest
    document_sha256: Digest
    revision: Revision
    amount_kopecks: Positive
    currency: Literal["RUB"]
    period_start: AwareDatetime
    period_end: AwareDatetime
    term: Literal["monthly", "annual", "individual"]
    enterprise: EnterpriseBasis | None = None

    @field_validator("period_start", "period_end", "authority_valid_until", mode="before")
    @classmethod
    def period_utc(cls, value):
        return cls.utc_boundary(value)

    @model_validator(mode="after")
    def shape(self):
        if (not self.issued_at < min(self.valid_until, self.authority_valid_until)
                or self.period_start >= self.period_end):
            raise ValueError("Invalid offer dates")
        if self.plan == "enterprise":
            if self.term != "individual" or self.enterprise is None:
                raise ValueError("An individual Enterprise basis is required")
        elif self.term == "individual" or self.enterprise is not None:
            raise ValueError("Invalid Pro basis")
        return self


class Settlement(Attestation):
    kind: Literal["hosting-settlement-verification-v1"]
    invoice_id: UUID
    invoice_number: Reference
    operation: Literal["receipt", "refund"]
    bank_operation_id: Reference
    original_operation_id: Reference | None = None
    amount_kopecks: Positive
    currency: Literal["RUB"]
    booked_at: AwareDatetime

    @field_validator("booked_at", mode="before")
    @classmethod
    def booked_utc(cls, value):
        return cls.utc_boundary(value)

    @model_validator(mode="after")
    def shape(self):
        if (self.operation == "refund") != (self.original_operation_id is not None):
            raise ValueError("Refund evidence requires its original operation")
        if self.original_operation_id == self.bank_operation_id or self.booked_at > self.issued_at:
            raise ValueError("Invalid settlement evidence")
        if not self.issued_at < self.valid_until <= self.issued_at + timedelta(days=1):
            raise ValueError("Invalid settlement validity window")
        if any(value != value.strip() for value in (self.invoice_number, self.bank_operation_id,
                                                     self.original_operation_id or "")):
            raise ValueError("Invalid reference")
        return self


class OfferStatus(BaseModel):
    status: Literal["not_available", "missing", "verified", "stale", "expired"]
    reason: str | None
    version: str | None = None
    amount_kopecks: str | None = None
    currency: Literal["RUB"] | None = None
    period_start: AwareDatetime | None = None
    period_end: AwareDatetime | None = None
    valid_until: AwareDatetime | None = None


class SellerLegalStatus(BaseModel):
    pro: OfferStatus
    enterprise: OfferStatus


class SettlementResult(BaseModel):
    id: UUID
    invoice_id: UUID
    operation: Literal["receipt", "refund"]
    amount_kopecks: str
    currency: Literal["RUB"] = "RUB"
    booked_at: AwareDatetime


@dataclass(frozen=True)
class Certificate:
    pem: bytes
    sha256: str
    valid_until: datetime


def configuration():
    if saas_legal.mode() != "required":
        return None
    raw = os.getenv("SAAS_PAID_LEGAL_CONFIG", "")
    try:
        if raw and len(raw) <= 16384:
            return Trust.model_validate(json.loads(raw, object_pairs_hook=saas_legal.distinct_object))
    except (ValueError, RecursionError):
        pass
    return None


def certificate(path, denied, now):
    try:
        if not path or not Path(path).is_absolute():
            return None
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
                return None
            data = stream.read(16385)
        if len(data) > 16384:
            return None
        cert, = x509.load_pem_x509_certificates(data)
        digest = cert.fingerprint(hashes.SHA256()).hex()
        if digest not in denied and cert.not_valid_before_utc <= now < cert.not_valid_after_utc:
            return Certificate(cert.public_bytes(serialization.Encoding.PEM), digest, cert.not_valid_after_utc)
    except (OSError, ValueError, UnsupportedAlgorithm):
        pass
    return None


def verify_cms(document, signer, model):
    # Pin the operator signer and ignore any certificate embedded by the sender.
    try:
        with TemporaryDirectory(prefix="1sell-cms-") as directory:
            path = Path(directory) / "signer.pem"
            path.write_bytes(signer.pem)
            result = subprocess.run(
                ["openssl", "cms", "-verify", "-binary", "-inform", "DER", "-nointern", "-certfile", str(path),
                 "-CAfile", str(path), "-no-CApath", "-no-CAstore", "-purpose", "smimesign", "-auth_level", "2"],
                input=document, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=False,
            )
        if result.returncode == 0 and result.stdout and len(result.stdout) <= MAX_EVIDENCE_BYTES:
            return model.model_validate(json.loads(result.stdout, object_pairs_hook=saas_legal.distinct_object))
    except FileNotFoundError:
        raise seller_error(503, "seller_paid_legal_unavailable") from None
    except (OSError, subprocess.TimeoutExpired):
        raise seller_error(503, "seller_paid_verifier_unavailable") from None
    except (ValueError, RecursionError, OverflowError):
        pass
    raise seller_error(422, "seller_paid_evidence_invalid")


def validate_binding(claims, config, tenant_id, now):
    if claims.audience != config.audience or claims.tenant_id != tenant_id:
        raise seller_error(422, "seller_paid_evidence_invalid")
    if not claims.issued_at <= now < claims.valid_until:
        raise seller_error(409, "seller_paid_evidence_expired")


def current_revision(config, plan):
    return config.pro_revision if plan == "pro" else config.enterprise_revision


def offer_signer(config, now):
    return certificate(config.contracts_certificate, config.revoked_certificates, now) if config else None


def settlement_signer(config, now):
    if config is None:
        return None
    signer = certificate(config.settlement_certificate, config.revoked_certificates, now)
    contracts = offer_signer(config, now)
    return signer if signer is None or contracts is None or signer.sha256 != contracts.sha256 else None


def _pro_terms_match(offer):
    setting = "SAAS_PRO_ANNUAL_KOPECKS" if offer.term == "annual" else "SAAS_PRO_MONTHLY_KOPECKS"
    price = os.getenv(setting, "")
    if str(offer.amount_kopecks) != price or len(price) > 12:
        return False
    start = offer.period_start
    year, month = divmod(start.month - 1 + (12 if offer.term == "annual" else 1), 12)
    if start.year + year > datetime.max.year:
        return False
    return offer.period_end == start.replace(year=start.year + year, month=month + 1,
                                               day=min(start.day, monthrange(start.year + year, month + 1)[1]))


def _owner_active(session, offer):
    return session.scalar(text("""
        SELECT EXISTS (SELECT 1 FROM seller_memberships m JOIN users u ON u.id = m.user_id
                       JOIN tenants t ON t.id = m.tenant_id
                       WHERE m.tenant_id = :tenant AND m.user_id = :owner AND m.role = 'owner'
                         AND m.revoked_at IS NULL AND u.is_confirmed AND t.enabled)
    """), {"tenant": offer.tenant_id, "owner": offer.owner_user_id})


def offer_status(session, offer, config, signer, now, recorded_signer):
    if (offer.audience != config.audience or recorded_signer != signer.sha256
            or offer.revision != current_revision(config, offer.plan)
            or (offer.plan == "pro" and not _pro_terms_match(offer))):
        return "stale", "seller_paid_offer_changed"
    if now >= offer_deadline(offer, signer):
        return "expired", "seller_paid_evidence_expired"
    decision = saas_legal.store_decision(offer.tenant_id)
    if (now < offer.issued_at or offer.authority_sha256 in config.revoked_authorities
            or decision is None or decision.policy is None
            or saas_legal.store_access_error(offer.tenant_id)
            or not _owner_active(session, offer)):
        return "stale", "seller_paid_authority_changed"
    if store_policy_digest(decision.policy) != offer.store_policy_sha256:
        return "stale", "seller_paid_offer_changed"
    return "verified", None


def offer_deadline(offer, signer):
    return min(offer.valid_until, offer.authority_valid_until, offer.period_end, signer.valid_until)


def store_policy_digest(policy):
    return sha256(saas_legal.canonical(policy.model_dump(mode="json")).encode()).hexdigest()


def latest_offer(session, tenant_id, plan):
    return session.execute(text("""
        SELECT claims, signer_sha256, evidence_sha256 FROM hosting_legal_verifications
        WHERE tenant_id = :tenant AND plan = :plan ORDER BY sequence DESC LIMIT 1
    """), {"tenant": tenant_id, "plan": plan}).mappings().one_or_none()


def seller_status(session, tenant_id, plan, config, signer, now):
    if not signer or not current_revision(config, plan):
        return OfferStatus(status="not_available", reason="seller_paid_legal_unavailable")
    row = latest_offer(session, tenant_id, plan)
    if not row:
        return OfferStatus(status="missing", reason="seller_paid_offer_missing")
    offer = Offer.model_validate(row["claims"])
    status, reason = offer_status(session, offer, config, signer, now, row["signer_sha256"])
    return OfferStatus(status=status, reason=reason, version=offer.revision.version, amount_kopecks=str(offer.amount_kopecks),
                       currency=offer.currency, period_start=offer.period_start, period_end=offer.period_end,
                       valid_until=offer_deadline(offer, signer) if status == "verified" else None)


def record_offer(session, offer, config, signer, document, now):
    status, reason = offer_status(session, offer, config, signer, now, signer.sha256)
    if status != "verified":
        raise seller_error(409, reason)
    digest = sha256(document).hexdigest()
    row = latest_offer(session, offer.tenant_id, offer.plan)
    if row:
        previous = Offer.model_validate(row["claims"])
        if previous.evidence_id == offer.evidence_id and row["evidence_sha256"] == digest:
            return
        if offer.sequence <= previous.sequence or offer.issued_at < previous.issued_at:
            raise seller_error(409, "seller_paid_evidence_conflict")
    result = session.scalar(text("""
        INSERT INTO hosting_legal_verifications (id, tenant_id, plan, sequence, evidence_sha256, signer_sha256, claims)
        VALUES (:id, :tenant, :plan, :sequence, :digest, :signer, CAST(:claims AS jsonb))
        ON CONFLICT (id) DO NOTHING RETURNING id
    """), {"id": offer.evidence_id, "tenant": offer.tenant_id, "plan": offer.plan, "sequence": offer.sequence,
           "digest": digest, "signer": signer.sha256, "claims": offer.model_dump_json()})
    if result is None:
        raise seller_error(409, "seller_paid_evidence_conflict")


def settlement_result(row):
    return SettlementResult(id=row["id"], invoice_id=row["invoice_id"], operation=row["operation"],
                            amount_kopecks=str(row["amount_kopecks"]), booked_at=row["booked_at"])


def record_settlement(session, invoice, evidence, signer, document):
    if (evidence.invoice_number != invoice["external_number"] or evidence.currency != invoice["currency"]
            or evidence.amount_kopecks != invoice["amount_kopecks"]):
        raise seller_error(409, "seller_paid_settlement_mismatch")
    params = {"id": evidence.evidence_id, "tenant": evidence.tenant_id, "invoice": evidence.invoice_id,
              "operation": evidence.operation, "bank": evidence.bank_operation_id, "original": evidence.original_operation_id,
              "amount": evidence.amount_kopecks, "booked_at": evidence.booked_at,
              "digest": sha256(document).hexdigest(), "signer": signer.sha256}
    rows = {row["operation"]: row for row in session.execute(text("""
        SELECT * FROM hosting_invoice_settlements WHERE tenant_id = :tenant AND invoice_id = :invoice
    """), params).mappings()}
    previous = rows.get(evidence.operation)
    if previous is not None:
        if previous["id"] == evidence.evidence_id and previous["evidence_sha256"] == params["digest"]:
            return settlement_result(previous)
        raise seller_error(409, "seller_paid_evidence_conflict")
    receipt = rows.get("receipt")
    paid_operation = invoice["bank_operation_id"]
    if evidence.operation == "refund":
        original = receipt["bank_operation_id"] if receipt else paid_operation
        if (not original or original != evidence.original_operation_id
                or (receipt is not None and evidence.booked_at < receipt["booked_at"])):
            raise seller_error(409, "seller_paid_settlement_mismatch")
    elif paid_operation and evidence.bank_operation_id != paid_operation:
        raise seller_error(409, "seller_paid_settlement_mismatch")
    elif "refund" in rows and evidence.booked_at > rows["refund"]["booked_at"]:
        raise seller_error(409, "seller_paid_settlement_mismatch")
    if evidence.bank_operation_id != paid_operation:
        claimed = session.scalar(text("""
            INSERT INTO hosting_bank_receipts (bank_operation_id, tenant_id, invoice_id, invoice_kind)
            VALUES (:bank, :tenant, :invoice, 'hosting') ON CONFLICT (bank_operation_id) DO NOTHING
            RETURNING bank_operation_id
        """), params)
        if claimed is None:
            raise seller_error(409, "bank_operation_already_recorded")
    row = session.execute(text("""
        INSERT INTO hosting_invoice_settlements
            (id, tenant_id, invoice_id, operation, bank_operation_id, original_operation_id,
             amount_kopecks, booked_at, evidence_sha256, signer_sha256)
        VALUES (:id, :tenant, :invoice, :operation, :bank, :original, :amount, :booked_at, :digest, :signer)
        ON CONFLICT (id) DO NOTHING RETURNING *
    """), params).mappings().one_or_none()
    if row is None:
        raise seller_error(409, "seller_paid_evidence_conflict")
    return settlement_result(row)
