"""Budget of the hosted SaaS assistant before and after each model call."""

from datetime import datetime, timezone
from hmac import compare_digest
import os
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import text

from ..db import session_scope
from ..mw.auth import BILLING_PREFIX
from ..mw.tenant import integration_access_mode
from ..services import ai_packs, saas_legal
from ..services.hosting import MAX_AI_TOKENS, ai_budget_usage, ai_token_limit, hosting_plan, lock_hosting, utc_month
from .billing import TenantId

runtime_bearer = HTTPBearer(scheme_name="AiAssistantRuntimeToken", auto_error=False)
RuntimeCredentials = Annotated[HTTPAuthorizationCredentials | None, Security(runtime_bearer)]
MAX_GITSELL_AMOUNT = 2**63 - 1


def require_runtime(credentials: RuntimeCredentials) -> None:
    expected = os.getenv("AI_ASSISTANT_RUNTIME_TOKEN", "")
    if not expected.strip() or credentials is None or not compare_digest(
        expected.encode("utf-8"), credentials.credentials.encode("utf-8")
    ):
        raise HTTPException(401, detail={"code": "ai_runtime_required"})
    if integration_access_mode() != "saas":
        raise HTTPException(404, detail={"code": "ai_budget_unavailable"})


router = APIRouter(
    prefix=BILLING_PREFIX + "/tenants/{tenant_id}/ai-usage/reservations",
    tags=["internal assistant budget"], dependencies=[Depends(require_runtime)],
)


class ReservationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    max_tokens: int = Field(strict=True, gt=0, le=MAX_AI_TOKENS)


class SettlementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tokens: int = Field(strict=True, ge=0, le=MAX_AI_TOKENS)
    cost_microrubles: int = Field(strict=True, ge=0, le=2**53 - 1)


class ReservationState(BaseModel):
    event_id: UUID
    reserved_at: AwareDatetime
    max_tokens: int
    status: Literal["reserved", "settled"]
    may_call_model: bool


def read_event(session, tenant_id: str, event_id: UUID):
    return session.execute(text("""
        SELECT event_id, occurred_at, reserved_tokens, settled_at, tokens, cost_microrubles,
               gitsell_credits, gitsell_microrubles_per_credit, cost_known, included_limit_at_reservation
        FROM ai_usage_events WHERE tenant_id = :tenant AND event_id = :event
    """), {"tenant": tenant_id, "event": event_id}).mappings().one_or_none()


@router.post("", response_model=ReservationState, status_code=201, responses={200: {"model": ReservationState}})
def reserve(tenant_id: TenantId, data: ReservationRequest, response: Response):
    reservation = reserve_budget(tenant_id, data)
    if not reservation.may_call_model:
        response.status_code = 200
    return reservation


def reserve_budget(
    tenant_id: str, data: ReservationRequest, *, gitsell_microrubles_per_credit: int | None = None,
) -> ReservationState:
    with session_scope(tenant_id=tenant_id) as session:
        return reserve_budget_in_session(session, tenant_id, data, gitsell_microrubles_per_credit=gitsell_microrubles_per_credit)


def reserve_budget_in_session(session, tenant_id: str, data: ReservationRequest,
                              *, gitsell_microrubles_per_credit: int | None = None) -> ReservationState:
    if not saas_legal.model_calls_allowed():
        raise HTTPException(403, detail={"code": "ai_budget_unavailable"})
    params = {"tenant": tenant_id, "event": data.event_id, "max_tokens": data.max_tokens,
              "credit_price": gitsell_microrubles_per_credit}
    lock_hosting(session, tenant_id)
    if not session.scalar(text("SELECT enabled FROM tenants WHERE id = :tenant FOR SHARE"), params):
        raise HTTPException(404, detail={"code": "active_shop_required"})
    existing = read_event(session, tenant_id, data.event_id)
    if existing is not None:
        if (existing["reserved_tokens"], existing["gitsell_microrubles_per_credit"]) != (
            data.max_tokens, gitsell_microrubles_per_credit,
        ):
            raise HTTPException(409, detail={"code": "ai_reservation_conflict"})
        return ReservationState(event_id=data.event_id, reserved_at=existing["occurred_at"],
                                max_tokens=data.max_tokens, may_call_model=False,
                                status="reserved" if existing["settled_at"] is None else "settled")

    now = datetime.now(timezone.utc)
    plan, _ = hosting_plan(session, tenant_id, now)
    limit = ai_token_limit(plan, tenant_id)
    if limit == 0:
        raise HTTPException(403, detail={"code": "ai_budget_unavailable"})
    budget = ai_budget_usage(session, tenant_id, *utc_month(now), included_limit=limit)
    remaining = budget.remaining(limit, tenant_id)
    if data.max_tokens > remaining:
        raise HTTPException(429, detail={"code": "ai_token_limit_reached", "remaining_tokens": str(remaining)})
    session.execute(text("""
        INSERT INTO ai_usage_events (
            tenant_id, event_id, occurred_at, reserved_tokens, tokens,
            cost_microrubles, gitsell_microrubles_per_credit, included_limit_at_reservation, pack_reserved_tokens
        )
        VALUES (:tenant, :event, :now, :max_tokens, 0, 0, :credit_price, :limit, :pack_reserved)
    """), {**params, "now": now, "limit": limit,
             "pack_reserved": max(data.max_tokens - budget.included_remaining(limit), 0)})
    return ReservationState(event_id=data.event_id, reserved_at=now, max_tokens=data.max_tokens,
                            may_call_model=True, status="reserved")


@router.put("/{event_id}", response_model=ReservationState)
def settle(tenant_id: TenantId, event_id: UUID, data: SettlementRequest):
    return settle_budget(tenant_id, event_id, data)


def settle_budget(tenant_id: str, event_id: UUID, data: SettlementRequest) -> ReservationState:
    return _settle(tenant_id, event_id, data.tokens, cost_microrubles=data.cost_microrubles)


def settle_model_usage(tenant_id: str, event_id: UUID, *, tokens: int, gitsell_credits: int | None) -> ReservationState:
    return _settle(tenant_id, event_id, tokens, gitsell_credits=gitsell_credits)


def _gitsell_cost(credits: int, price: int | None) -> int | None:
    if credits == 0:
        return 0
    if price is None or credits > MAX_GITSELL_AMOUNT // price:
        return None
    return credits * price


def _settle(
    tenant_id: str, event_id: UUID, tokens: int, *, cost_microrubles: int | None = None,
    gitsell_credits: int | None = None,
) -> ReservationState:
    with session_scope(tenant_id=tenant_id) as session:
        return settle_usage_in_session(session, tenant_id, event_id, tokens, cost_microrubles=cost_microrubles,
                                       gitsell_credits=gitsell_credits)


def settle_usage_in_session(
    session, tenant_id: str, event_id: UUID, tokens: int, *, cost_microrubles: int | None = None,
    gitsell_credits: int | None = None, local_inference: bool = False,
) -> ReservationState:
    lock_hosting(session, tenant_id)
    existing = read_event(session, tenant_id, event_id)
    if existing is None or existing["reserved_tokens"] is None:
        raise HTTPException(404, detail={"code": "ai_reservation_not_found"})
    if local_inference and tokens > 0:
        gitsell_credits = 0
        cost_microrubles = None
    elif gitsell_credits is not None:
        cost_microrubles = _gitsell_cost(gitsell_credits, existing["gitsell_microrubles_per_credit"])
    if existing["settled_at"] is None:
        allocation = ai_packs.settlement_allocation(session, tenant_id, existing, tokens)
        session.execute(text("""
            UPDATE ai_usage_events SET tokens = :tokens, cost_microrubles = :cost, cost_known = :known,
                gitsell_credits = :credits, settled_at = now(), pack_consumed_tokens = :pack_consumed
            WHERE tenant_id = :tenant AND event_id = :event
        """), {"tenant": tenant_id, "event": event_id, "tokens": tokens, "cost": cost_microrubles or 0,
               "known": cost_microrubles is not None, "credits": gitsell_credits,
               "pack_consumed": allocation[0] if allocation else None})
        if allocation is not None:
            _, included_available, cohort = allocation
            ai_packs.rebalance_open_holds(session, cohort, included_available)
    elif (existing["tokens"], _reported_cost(existing), existing["gitsell_credits"]) != (
        tokens, cost_microrubles, gitsell_credits,
    ):
        raise HTTPException(409, detail={"code": "ai_settlement_conflict"})
    return ReservationState(event_id=event_id, reserved_at=existing["occurred_at"],
                            max_tokens=existing["reserved_tokens"], may_call_model=False, status="settled")


def _reported_cost(event) -> int | None:
    # A legacy settlement must still accept an exact replay of the original request.
    return None if event["cost_known"] is False else event["cost_microrubles"]
