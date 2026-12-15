"""Manually paid token packages and allocation of their outstanding reservations."""

import os
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints
from sqlalchemy import text

from ..mw.tenant import integration_access_mode
from .hosting import is_demo_assistant, utc_month
from .saas_legal import paid_authority_available, require_paid_authority

PackCode = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
PackTokens = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,15}$")]
PackKopecks = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,11}$")]

TEST_PACKS = (("ai-500k", 500_000, 29_000), ("ai-2m", 2_000_000, 99_000), ("ai-10m", 10_000_000, 399_000))


class PackOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: PackCode
    tokens: PackTokens
    amount_kopecks: PackKopecks


class CreatePackInvoice(PackOffer):
    request_id: UUID


class PackInvoice(PackOffer):
    id: UUID
    external_number: str
    status: Literal["issued", "paid"]
    paid_at: AwareDatetime | None


def pack_offers(tenant_id: str) -> list[PackOffer]:
    if not paid_authority_available():
        return []
    if integration_access_mode() != "saas" or os.getenv("SAAS_AI_PACKS_ENABLED") != "1" or is_demo_assistant(tenant_id):
        return []
    return [PackOffer(code=code, tokens=str(tokens), amount_kopecks=str(amount)) for code, tokens, amount in TEST_PACKS]


def invoice_response(row) -> PackInvoice:
    return PackInvoice(id=row["id"], external_number=row["external_number"], code=row["code"],
                       tokens=str(row["tokens"]), amount_kopecks=str(row["amount_kopecks"]), paid_at=row["paid_at"],
                       status="issued" if row["paid_at"] is None else "paid")


def invoice_history(session, tenant_id: str) -> list[PackInvoice]:
    rows = session.execute(text("""
        SELECT id, external_number, code, tokens, amount_kopecks, paid_at
        FROM ai_pack_invoices WHERE tenant_id = :tenant
        ORDER BY created_at DESC, id DESC LIMIT 20
    """), {"tenant": tenant_id}).mappings()
    return [invoice_response(row) for row in rows]


def issue_invoice(session, tenant_id: str, request: CreatePackInvoice) -> PackInvoice:
    params = {"tenant": tenant_id, "request": request.request_id, "code": request.code,
              "tokens": int(request.tokens), "amount": int(request.amount_kopecks)}
    existing = session.execute(text("""
        SELECT * FROM ai_pack_invoices WHERE tenant_id = :tenant AND request_id = :request
    """), params).mappings().one_or_none()
    if existing is not None:
        if (existing["code"], existing["tokens"], existing["amount_kopecks"]) != (
            request.code, params["tokens"], params["amount"],
        ):
            raise HTTPException(409, detail={"code": "seller_ai_pack_request_conflict"})
        return invoice_response(existing)
    require_paid_authority()
    offers = pack_offers(tenant_id)
    if not offers:
        raise HTTPException(409, detail={"code": "seller_ai_pack_unavailable"})
    if PackOffer(code=request.code, tokens=request.tokens, amount_kopecks=request.amount_kopecks) not in offers:
        raise HTTPException(409, detail={"code": "seller_ai_pack_offer_changed"})
    invoice_id = uuid4()
    row = session.execute(text("""
        INSERT INTO ai_pack_invoices (tenant_id, id, request_id, external_number, code, tokens, amount_kopecks)
        VALUES (:tenant, :id, :request, :number, :code, :tokens, :amount)
        RETURNING *
    """), {**params, "id": invoice_id, "number": f"AI-{invoice_id.hex.upper()}"}).mappings().one()
    return invoice_response(row)


def confirm_receipt(session, tenant_id: str, invoice_id: UUID, amount: int, operation: str) -> PackInvoice:
    params = {"tenant": tenant_id, "id": invoice_id, "operation": operation}
    row = session.execute(text("""
        SELECT * FROM ai_pack_invoices WHERE tenant_id = :tenant AND id = :id FOR UPDATE
    """), params).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, detail={"code": "invoice_not_found"})
    if row["amount_kopecks"] != amount:
        raise HTTPException(409, detail={"code": "invoice_amount_mismatch"})
    if row["bank_operation_id"] == operation:
        return invoice_response(row)
    if row["bank_operation_id"] is not None:
        raise HTTPException(409, detail={"code": "invoice_already_paid"})
    require_paid_authority()
    paid = session.execute(text("""
        UPDATE ai_pack_invoices SET bank_operation_id = :operation, paid_at = clock_timestamp()
        WHERE tenant_id = :tenant AND id = :id RETURNING *
    """), params).mappings().one()
    return invoice_response(paid)


def settlement_allocation(session, tenant_id, event, tokens):
    """Settle against the original month and adjust open holds with the same included limit."""
    limit = event["included_limit_at_reservation"]
    if limit is None:
        return None
    start, end = utc_month(event["occurred_at"])
    params = {"tenant": tenant_id, "limit": limit, "start": start, "end": end}
    spent, own_holds, other_holds = session.execute(text("""
        SELECT coalesce(sum(tokens - coalesce(pack_consumed_tokens, 0))
                        FILTER (WHERE settled_at IS NOT NULL), 0),
               coalesce(sum(reserved_tokens - pack_reserved_tokens)
                        FILTER (WHERE settled_at IS NULL AND included_limit_at_reservation = :limit), 0),
               coalesce(sum(reserved_tokens - pack_reserved_tokens)
                        FILTER (WHERE settled_at IS NULL AND included_limit_at_reservation IS DISTINCT FROM :limit), 0)
        FROM ai_usage_events
        WHERE tenant_id = :tenant AND occurred_at >= :start AND occurred_at < :end
          AND reserved_tokens IS NOT NULL
    """), params).one()
    # Holds under a different plan protect commitments already granted at that limit.
    # Within one limit, actual usage gets first claim on unused included capacity.
    included = max(int(own_holds), limit - int(spent) - int(other_holds))
    covered = min(tokens, event["reserved_tokens"])
    consumed_included = min(covered, included)
    return covered - consumed_included, included - consumed_included, params


def rebalance_open_holds(session, scope, included_available):
    session.execute(text("""
        WITH ordered AS (
            SELECT event_id, reserved_tokens,
                   coalesce(sum(reserved_tokens) OVER (
                        ORDER BY occurred_at, event_id ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                   ), 0) AS prior
            FROM ai_usage_events
            WHERE tenant_id = :tenant AND settled_at IS NULL AND included_limit_at_reservation = :limit
              AND occurred_at >= :start AND occurred_at < :end
        ), holds AS (
            SELECT event_id, reserved_tokens - least(reserved_tokens, greatest(:included - prior, 0)) AS pack_part
            FROM ordered
        )
        UPDATE ai_usage_events AS event SET pack_reserved_tokens = holds.pack_part
        FROM holds WHERE event.tenant_id = :tenant AND event.event_id = holds.event_id
          AND event.pack_reserved_tokens <> holds.pack_part
    """), {**scope, "included": included_available})
