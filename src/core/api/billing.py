"""Operator API for hosting plans, monthly order usage and invoices."""

from datetime import datetime, timezone
from hmac import compare_digest
import os
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Path, Request, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from pydantic_core import PydanticCustomError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..db import session_scope
from ..mw.auth import BILLING_PREFIX
from ..mw.tenant import integration_access_mode
from ..services import ai_packs, paid_legal, saas_legal
from ..services.hosting import (
    AiUsageTotals, HostingPeriodStatus, HostingPlan, ai_usage, hosting_period_status, hosting_plan,
    lock_hosting, order_usage, resource_limits, sku_usage, utc_month,
)
from ..services.seller_memberships import lock_active_shop, seller_error

router = APIRouter(
    prefix=BILLING_PREFIX,
    tags=["internal billing"],
    responses={401: {"description": "A configured billing operator token is required"}},
)
operator_bearer = HTTPBearer(
    scheme_name="BillingAdminToken",
    description="Bearer token configured separately in BILLING_ADMIN_TOKEN.",
    auto_error=False,
)
BillingCredentials = Annotated[HTTPAuthorizationCredentials | None, Security(operator_bearer)]
TenantId = Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")]


class PlanUpdate(BaseModel):
    plan: HostingPlan


class TenantPlan(PlanUpdate):
    tenant_id: str


class UsagePeriod(BaseModel):
    start: datetime = Field(description="Inclusive start of the current UTC calendar month")
    end: datetime = Field(description="Exclusive start of the next UTC calendar month")


class OrderUsage(BaseModel):
    orders_created: int
    agent_orders_created: int = Field(description="Subset of created orders with channel=agent")


class TenantBilling(TenantPlan):
    period: UsagePeriod
    usage: OrderUsage
    orders_per_month_limit: int | None = Field(description="SaaS monthly order limit. Null for Enterprise.")


class AiUsageEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    occurred_at: AwareDatetime
    tokens: int = Field(strict=True, ge=0, le=2**53 - 1)
    cost_microrubles: int = Field(strict=True, ge=0, le=2**53 - 1)


@router.post("/tenants/{tenant_id}/ai-usage", status_code=202)
def record_ai_usage(tenant_id: TenantId, event: AiUsageEvent, credentials: BillingCredentials):
    require_operator(credentials)
    params = {"tenant_id": tenant_id, **event.model_dump()}
    with session_scope(tenant_id=tenant_id) as session:
        lock_hosting(session, tenant_id)
        if not session.scalar(text("SELECT id FROM tenants WHERE id = :tenant_id FOR KEY SHARE"), params):
            raise HTTPException(404, detail={"code": "tenant_not_found"})
        event_id = session.scalar(text("""
            INSERT INTO ai_usage_events (tenant_id, event_id, occurred_at, tokens, cost_microrubles)
            VALUES (:tenant_id, :event_id, :occurred_at, :tokens, :cost_microrubles)
            ON CONFLICT (tenant_id, event_id) DO NOTHING RETURNING event_id
        """), params)
        if event_id is None:
            prior = session.execute(text("""
                SELECT occurred_at, tokens, cost_microrubles, reserved_tokens FROM ai_usage_events
                WHERE tenant_id = :tenant_id AND event_id = :event_id
            """), params).mappings().one()
            if prior["reserved_tokens"] is not None or any(
                prior[key] != params[key] for key in ("occurred_at", "tokens", "cost_microrubles")
            ):
                raise HTTPException(409, detail={"code": "ai_usage_event_conflict"})
    return {"event_id": event.event_id}


class OperatorAiUsage(AiUsageTotals):
    period: UsagePeriod


@router.get("/tenants/{tenant_id}/ai-usage", responses={200: {"model": OperatorAiUsage}})
def get_ai_usage(tenant_id: TenantId, credentials: BillingCredentials):
    require_operator(credentials)
    start, end = utc_month(datetime.now(timezone.utc))
    with session_scope(tenant_id=tenant_id) as session:
        return {"period": {"start": start, "end": end}, **ai_usage(session, tenant_id, start, end)}


def require_operator(credentials: HTTPAuthorizationCredentials | None) -> None:
    expected = os.getenv("BILLING_ADMIN_TOKEN", "")
    if not expected.strip() or credentials is None or not compare_digest(
        credentials.credentials.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(401, detail={"code": "unauthorized", "message": "billing_operator_required"})


@router.get(
    "/tenants/{tenant_id}",
    response_model=TenantBilling,
    description="Read hosting plan and created order counts for the current UTC month. Missing assignments use Free.",
)
def get_tenant_billing(tenant_id: TenantId, credentials: BillingCredentials) -> TenantBilling:
    require_operator(credentials)
    now = datetime.now(timezone.utc)
    start, end = utc_month(now)
    period = UsagePeriod(start=start, end=end)
    with session_scope(tenant_id=tenant_id) as session:
        plan, _ = hosting_plan(session, tenant_id, now)
        orders, agent_orders = order_usage(session, tenant_id, start, end)
        order_limit, _ = resource_limits(session, tenant_id, plan)
    return TenantBilling(
        tenant_id=tenant_id,
        plan=plan,
        period=period,
        usage=OrderUsage(orders_created=orders, agent_orders_created=agent_orders),
        orders_per_month_limit=order_limit,
    )


@router.put(
    "/tenants/{tenant_id}/plan",
    response_model=TenantPlan,
    description="Assign a hosting plan to a registered tenant.",
    responses={404: {"description": "Tenant is not registered"}},
)
def set_tenant_plan(tenant_id: TenantId, update: PlanUpdate, credentials: BillingCredentials) -> TenantPlan:
    require_operator(credentials)
    try:
        with session_scope(tenant_id=tenant_id) as session:
            lock_hosting(session, tenant_id)
            previous = session.scalar(
                text("SELECT plan FROM tenant_hosting_plans WHERE tenant_id = :tenant"),
                {"tenant": tenant_id},
            )
            if update.plan != HostingPlan.FREE and update.plan.value != previous:
                saas_legal.require_paid_authority()
            assigned = session.scalar(text("""
                INSERT INTO tenant_hosting_plans (tenant_id, plan)
                SELECT id, :plan FROM tenants WHERE id = :tenant_id
                ON CONFLICT (tenant_id) DO UPDATE SET plan = excluded.plan
                RETURNING plan
            """), {"tenant_id": tenant_id, "plan": update.plan.value})
            if assigned is not None and assigned != previous:
                session.execute(text("""
                    INSERT INTO hosting_plan_history (id, tenant_id, previous_plan, plan)
                    VALUES (:id, :tenant, :previous, :plan)
                """), {"id": uuid4(), "tenant": tenant_id, "previous": previous, "plan": assigned})
    except IntegrityError as exc:
        # A concurrent tenant deletion can race the SELECT and the FK check.
        if getattr(exc.orig, "pgcode", None) != "23503":
            raise
        assigned = None
    if assigned is None:
        raise HTTPException(404, detail={"code": "tenant_not_found", "message": "tenant_not_found"})
    return TenantPlan(tenant_id=tenant_id, plan=update.plan)


BillingReference = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[^\x00]+$")
]
Kopecks = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class InvoiceIssue(BaseModel):
    external_number: BillingReference
    plan: HostingPlan
    amount_kopecks: Kopecks
    currency: Literal["RUB"] = "RUB"
    period_start: AwareDatetime
    period_end: AwareDatetime

    @field_validator("period_start", "period_end", mode="before")
    @classmethod
    def parse_period_boundary(cls, value: str) -> datetime:
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                pass
            else:
                if parsed.utcoffset() is not None:
                    return parsed
        raise PydanticCustomError("invoice_datetime", "Send an ISO 8601 date and time with a timezone")

    @model_validator(mode="after")
    def validate_invoice_terms(self):
        if self.plan == HostingPlan.FREE:
            raise PydanticCustomError("invoice_plan", "A hosting invoice requires a paid plan")
        if self.period_start >= self.period_end:
            raise PydanticCustomError("invoice_period", "period_start must precede period_end")
        return self


class ReceiptConfirmation(BaseModel):
    bank_operation_id: BillingReference
    amount_kopecks: Kopecks
    currency: Literal["RUB"] = "RUB"


class PackReceiptConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bank_operation_id: BillingReference
    amount_kopecks: ai_packs.PackKopecks
    currency: Literal["RUB"] = "RUB"


class HostingInvoice(BaseModel):
    id: UUID
    tenant_id: str
    external_number: str
    plan: HostingPlan
    currency: Literal["RUB"]
    amount_kopecks: int
    period_start: AwareDatetime
    period_end: AwareDatetime
    bank_operation_id: str | None
    paid_at: AwareDatetime | None
    status: Literal["issued", "paid"]


def invoice_response(row) -> HostingInvoice:
    return HostingInvoice(**row, status="paid" if row["paid_at"] is not None else "issued")


def read_invoice(session: Session, tenant_id: str, invoice_id: UUID, *, lock: bool = False):
    query = """
        SELECT * FROM hosting_invoices WHERE tenant_id = :tenant_id AND id = :invoice_id
    """
    if lock:
        query += " FOR UPDATE"
    row = session.execute(text(query), {"tenant_id": tenant_id, "invoice_id": invoice_id}).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, detail={"code": "invoice_not_found"})
    return row


@router.post("/tenants/{tenant_id}/invoices", response_model=HostingInvoice)
def issue_hosting_invoice(
    tenant_id: TenantId, issue: InvoiceIssue, credentials: BillingCredentials
) -> HostingInvoice:
    """Register a RUB invoice, using the external number as the tenant-scoped retry key."""
    require_operator(credentials)
    terms = issue.model_dump(mode="python")
    terms["plan"] = issue.plan.value
    try:
        with session_scope(tenant_id=tenant_id) as session:
            lock_hosting(session, tenant_id)
            row = None
            if saas_legal.paid_authority_available():
                row = session.execute(text("""
                INSERT INTO hosting_invoices
                    (id, tenant_id, external_number, plan, currency, amount_kopecks, period_start, period_end)
                SELECT :id, id, :external_number, :plan, :currency, :amount_kopecks, :period_start, :period_end
                FROM tenants WHERE id = :tenant_id
                ON CONFLICT (tenant_id, external_number) DO NOTHING
                RETURNING *
                """), {**terms, "id": uuid4(), "tenant_id": tenant_id}).mappings().one_or_none()
            if row is None:
                row = session.execute(text("""
                    SELECT * FROM hosting_invoices WHERE tenant_id = :tenant_id AND external_number = :external_number
                """), {"tenant_id": tenant_id, "external_number": issue.external_number}).mappings().one_or_none()
                if row is None:
                    saas_legal.require_paid_authority()
                    raise HTTPException(404, detail={"code": "tenant_not_found"})
                if any(row[key] != value for key, value in terms.items()):
                    raise HTTPException(409, detail={"code": "invoice_terms_conflict"})
            return invoice_response(row)
    except IntegrityError as exc:
        if getattr(exc.orig, "pgcode", None) == "23503":
            raise HTTPException(404, detail={"code": "tenant_not_found"}) from exc
        raise


@router.get("/tenants/{tenant_id}/invoices/{invoice_id}", response_model=HostingInvoice)
def get_hosting_invoice(tenant_id: TenantId, invoice_id: UUID, credentials: BillingCredentials) -> HostingInvoice:
    require_operator(credentials)
    with session_scope(tenant_id=tenant_id) as session:
        return invoice_response(read_invoice(session, tenant_id, invoice_id))


async def _signed_body(request: Request) -> bytes:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/pkcs7-mime":
        raise seller_error(415, "seller_paid_evidence_media_type")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > paid_legal.MAX_EVIDENCE_BYTES:
            raise seller_error(413, "seller_paid_evidence_too_large")
        body.extend(chunk)
    return bytes(body)


def _record_signed_offer(tenant_id, plan, config, signer, claims, document):
    with session_scope(tenant_id=tenant_id) as session:
        lock_hosting(session, tenant_id)
        lock_active_shop(session, tenant_id)
        now = datetime.now(timezone.utc)
        latest_config = paid_legal.configuration()
        if config != latest_config or signer != paid_legal.offer_signer(latest_config, now):
            raise seller_error(403, "seller_paid_legal_unavailable")
        paid_legal.validate_binding(claims, config, tenant_id, now)
        paid_legal.record_offer(session, claims, config, signer, document, now)
        return paid_legal.seller_status(session, tenant_id, plan, config, signer, now)


@router.post("/tenants/{tenant_id}/legal/{plan}/verify", response_model=paid_legal.OfferStatus, include_in_schema=False)
async def verify_hosting_offer(tenant_id: TenantId, plan: paid_legal.Plan, request: Request, response: Response,
                               credentials: BillingCredentials):
    require_operator(credentials)
    config = paid_legal.configuration()
    signer = paid_legal.offer_signer(config, datetime.now(timezone.utc))
    if not signer or not paid_legal.current_revision(config, plan):
        raise seller_error(403, "seller_paid_legal_unavailable")
    document = await _signed_body(request)
    claims = await run_in_threadpool(paid_legal.verify_cms, document, signer, paid_legal.Offer)
    if claims.plan != plan:
        raise seller_error(422, "seller_paid_evidence_invalid")
    result = await run_in_threadpool(_record_signed_offer, tenant_id, plan, config, signer, claims, document)
    response.headers["Cache-Control"] = "private, no-store"
    return result


def _record_signed_settlement(tenant_id, invoice_id, config, signer, claims, document):
    with session_scope(tenant_id=tenant_id) as session:
        lock_hosting(session, tenant_id)
        invoice = read_invoice(session, tenant_id, invoice_id, lock=True)
        now = datetime.now(timezone.utc)
        latest_config = paid_legal.configuration()
        if config != latest_config or signer != paid_legal.settlement_signer(latest_config, now):
            raise seller_error(403, "seller_paid_legal_unavailable")
        paid_legal.validate_binding(claims, config, tenant_id, now)
        return paid_legal.record_settlement(session, invoice, claims, signer, document)


@router.post("/tenants/{tenant_id}/invoices/{invoice_id}/settlement", response_model=paid_legal.SettlementResult,
             include_in_schema=False)
async def reconcile_hosting_invoice(tenant_id: TenantId, invoice_id: UUID, request: Request, response: Response,
                                    credentials: BillingCredentials):
    require_operator(credentials)
    config = paid_legal.configuration()
    signer = paid_legal.settlement_signer(config, datetime.now(timezone.utc))
    if not signer:
        raise seller_error(403, "seller_paid_legal_unavailable")
    document = await _signed_body(request)
    claims = await run_in_threadpool(paid_legal.verify_cms, document, signer, paid_legal.Settlement)
    if claims.invoice_id != invoice_id:
        raise seller_error(422, "seller_paid_evidence_invalid")
    result = await run_in_threadpool(_record_signed_settlement, tenant_id, invoice_id, config, signer, claims, document)
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/tenants/{tenant_id}/invoices/{invoice_id}/receipt", response_model=HostingInvoice)
def confirm_hosting_receipt(
    tenant_id: TenantId, invoice_id: UUID, receipt: ReceiptConfirmation, credentials: BillingCredentials
) -> HostingInvoice:
    """Record a full, manually confirmed bank receipt once."""
    require_operator(credentials)
    try:
        with session_scope(tenant_id=tenant_id) as session:
            lock_hosting(session, tenant_id)
            row = read_invoice(session, tenant_id, invoice_id, lock=True)
            if row["amount_kopecks"] != receipt.amount_kopecks or row["currency"] != receipt.currency:
                raise HTTPException(409, detail={"code": "invoice_amount_mismatch"})
            if row["bank_operation_id"] == receipt.bank_operation_id:
                return invoice_response(row)
            if row["bank_operation_id"] is not None:
                raise HTTPException(409, detail={"code": "invoice_already_paid"})
            saas_legal.require_paid_authority()

            overlap = session.scalar(text("""
                SELECT EXISTS (
                    SELECT 1 FROM hosting_invoices
                    WHERE tenant_id = :tenant AND paid_at IS NOT NULL
                      AND period_start < :period_end AND period_end > :period_start
                )
            """), {"tenant": tenant_id, "period_start": row["period_start"],
                   "period_end": row["period_end"]})
            if overlap:
                raise HTTPException(409, detail={"code": "hosting_period_overlap"})

            paid = session.execute(text("""
                UPDATE hosting_invoices
                SET bank_operation_id = :operation, received_kopecks = :received, paid_at = clock_timestamp()
                WHERE tenant_id = :tenant_id AND id = :invoice_id
                RETURNING *
            """), {"operation": receipt.bank_operation_id, "received": receipt.amount_kopecks, "tenant_id": tenant_id,
                   "invoice_id": invoice_id}).mappings().one()
            return invoice_response(paid)
    except IntegrityError as exc:
        _reject_duplicate_bank_operation(exc)
        raise


def _reject_duplicate_bank_operation(exc: IntegrityError):
    if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) == "uq_hosting_invoice_bank_operation":
        raise HTTPException(409, detail={"code": "bank_operation_already_recorded"}) from exc


@router.post("/tenants/{tenant_id}/ai-pack-invoices/{invoice_id}/receipt", response_model=ai_packs.PackInvoice,
             operation_id="confirmOperatorAiPackReceipt")
def confirm_ai_pack_receipt(tenant_id: TenantId, invoice_id: UUID, receipt: PackReceiptConfirmation,
                            credentials: BillingCredentials) -> ai_packs.PackInvoice:
    require_operator(credentials)
    if integration_access_mode() != "saas":
        raise HTTPException(404, detail={"code": "invoice_not_found"})
    try:
        with session_scope(tenant_id=tenant_id) as session:
            lock_hosting(session, tenant_id)
            return ai_packs.confirm_receipt(session, tenant_id, invoice_id, int(receipt.amount_kopecks),
                                           receipt.bank_operation_id)
    except IntegrityError as exc:
        _reject_duplicate_bank_operation(exc)
        raise


class HostingPeriodRecord(HostingInvoice):
    received_kopecks: int | None
    period_status: HostingPeriodStatus
    usage: OrderUsage


class PlanChange(PlanUpdate):
    previous_plan: HostingPlan | None
    changed_at: AwareDatetime


class HostingNotice(BaseModel):
    kind: str
    reference: str
    created_at: AwareDatetime


class HostingLifecycle(TenantPlan):
    active_invoice_id: UUID | None
    sku_count: int
    sku_limit: int | None
    periods: list[HostingPeriodRecord]
    plan_assignments: list[PlanChange]
    notifications: list[HostingNotice]


@router.get("/tenants/{tenant_id}/hosting", response_model=HostingLifecycle)
def get_hosting_lifecycle(tenant_id: TenantId, credentials: BillingCredentials) -> HostingLifecycle:
    """Read paid plan history, reconcile invoices and receipts, and inspect scheduled notices."""
    require_operator(credentials)
    with session_scope(tenant_id=tenant_id) as session:
        lock_hosting(session, tenant_id)
        now = datetime.now(timezone.utc)
        plan, active = hosting_plan(session, tenant_id, now)
        _, sku_limit = resource_limits(session, tenant_id, plan)
        params = {"tenant": tenant_id}
        invoices = session.execute(text("""
            SELECT invoice.*, count(orders.id) AS orders_created,
                   count(orders.id) FILTER (WHERE orders.channel = 'agent') AS agent_orders_created
            FROM hosting_invoices AS invoice
            LEFT JOIN orders ON orders.tenant_id = invoice.tenant_id AND invoice.paid_at IS NOT NULL
                AND orders.created_at >= invoice.period_start AND orders.created_at < invoice.period_end
            WHERE invoice.tenant_id = :tenant
            GROUP BY invoice.id
            ORDER BY invoice.period_start, invoice.id
        """), params).mappings()
        periods = []
        for row in invoices:
            periods.append(HostingPeriodRecord(
                **invoice_response(row).model_dump(),
                received_kopecks=row["received_kopecks"], period_status=hosting_period_status(row, now),
                usage=OrderUsage(
                    orders_created=row["orders_created"], agent_orders_created=row["agent_orders_created"],
                ),
            ))
        assignments = session.execute(text("""
            SELECT plan, previous_plan, changed_at FROM hosting_plan_history
            WHERE tenant_id = :tenant ORDER BY changed_at, id
        """), params).mappings()
        notifications = session.execute(text("""
            SELECT kind, reference, created_at FROM hosting_notifications
            WHERE tenant_id = :tenant ORDER BY created_at, kind, reference
        """), params).mappings()
        return HostingLifecycle(
            tenant_id=tenant_id, plan=plan, active_invoice_id=active["id"] if active else None,
            sku_count=sku_usage(session, tenant_id), sku_limit=sku_limit,
            periods=periods, plan_assignments=[PlanChange(**row) for row in assignments],
            notifications=[HostingNotice(**row) for row in notifications],
        )
