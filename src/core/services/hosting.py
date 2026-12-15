"""SaaS entitlements and resource usage, independent of customer payments."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import os
import re
from typing import Annotated, Literal

from pydantic import BaseModel, StringConstraints
from sqlalchemy import text

from ..mw.tenant import integration_access_mode
from .saas_legal import paid_authority_available


class HostingPlan(str, Enum):
    FREE = "free"
    PRO = "pro"
    ENTERPRISE = "enterprise"


ORDER_LIMITS = {HostingPlan.FREE: 100, HostingPlan.PRO: 5000, HostingPlan.ENTERPRISE: None}
SKU_LIMITS = {HostingPlan.FREE: 1000, HostingPlan.PRO: 100_000, HostingPlan.ENTERPRISE: None}
LEGACY_FREE_LIMITS = (300, 3000)
MAX_AI_TOKENS = 2**53 - 1
RESERVATION_TOKENS = 3000
ESTIMATE_TOKENS = 1000
HostingPeriodStatus = Literal["unpaid", "scheduled", "active", "expired"]



class HostingSkuLimitReached(ValueError):
    """The tenant cannot allocate another SKU under its current plan."""

def lock_hosting(session, tenant_id):
    # Serialize receipt activation, plan changes and new resource allocations.
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"hosting:{tenant_id}"},
    )


def utc_month(at):
    start = at.astimezone(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    return start, end


def hosting_plan(session, tenant_id, at):
    if integration_access_mode() == "saas":
        period = session.execute(text("""
            SELECT id, plan, period_start, period_end FROM hosting_invoices
            WHERE tenant_id = :tenant AND paid_at IS NOT NULL AND period_start <= :at
            ORDER BY (period_end > :at) DESC, period_start DESC, paid_at DESC, id
            LIMIT 1
        """), {"tenant": tenant_id, "at": at}).mappings().one_or_none()
        if period is not None:
            if at < period["period_end"]:
                return HostingPlan(period["plan"]), period
            return HostingPlan.FREE, None

    assigned = session.scalar(
        text("SELECT plan FROM tenant_hosting_plans WHERE tenant_id = :tenant"), {"tenant": tenant_id},
    )
    return HostingPlan(assigned or "free"), None


def hosting_period_status(invoice, at: datetime) -> HostingPeriodStatus:
    if invoice["paid_at"] is None:
        return "unpaid"
    if at < invoice["period_start"]:
        return "scheduled"
    if at >= invoice["period_end"]:
        return "expired"
    return "active"


def order_usage(session, tenant_id, start, end):
    return session.execute(text("""
        SELECT count(*), count(*) FILTER (WHERE channel = 'agent')
        FROM orders
        WHERE tenant_id = :tenant AND created_at >= :start AND created_at < :end
    """), {"tenant": tenant_id, "start": start, "end": end}).one()


def resource_limits(session, tenant_id, plan):
    if plan == HostingPlan.FREE and (integration_access_mode() != "saas" or session.scalar(text("""
        SELECT legacy_free_limits FROM tenants WHERE id = :tenant
    """), {"tenant": tenant_id})):
        return LEGACY_FREE_LIMITS
    return ORDER_LIMITS[plan], SKU_LIMITS[plan]


AiCounter = Annotated[str, StringConstraints(pattern=r"^[0-9]+$")]


class AiUsageTotals(BaseModel):
    tokens: AiCounter
    cost_microrubles: AiCounter
    gitsell_credits: AiCounter
    unpriced_events: AiCounter


def ai_usage(session, tenant_id, start, end):
    tokens, cost, credits, unpriced = session.execute(text("""
        WITH completed AS (
            SELECT tokens, cost_microrubles, gitsell_credits,
                   coalesce(cost_known, reserved_tokens IS NULL OR cost_microrubles > 0) AS priced
            FROM ai_usage_events
            WHERE tenant_id = :tenant AND occurred_at >= :start AND occurred_at < :end
              AND (reserved_tokens IS NULL OR settled_at IS NOT NULL)
        )
        SELECT coalesce(sum(tokens), 0), coalesce(sum(cost_microrubles) FILTER (WHERE priced), 0),
               coalesce(sum(gitsell_credits), 0), count(*) FILTER (WHERE NOT priced)
        FROM completed
    """), {"tenant": tenant_id, "start": start, "end": end}).one()
    return {"tokens": str(tokens), "cost_microrubles": str(cost),
            "gitsell_credits": str(credits), "unpriced_events": str(unpriced)}


def is_demo_assistant(tenant_id: str | None) -> bool:
    return bool(tenant_id and tenant_id == os.getenv("AI_ASSISTANT_DEMO_TENANT"))


def ai_token_limit(plan: HostingPlan, tenant_id: str | None = None) -> int:
    setting = f"SAAS_AI_{plan.name}_TOKENS_PER_MONTH"
    if is_demo_assistant(tenant_id):
        setting = "AI_ASSISTANT_DEMO_TOKENS_PER_MONTH"
    configured = os.getenv(setting, "")
    if integration_access_mode() != "saas" or not re.fullmatch(r"[0-9]{1,16}", configured):
        return 0
    limit = int(configured)
    return limit if limit <= MAX_AI_TOKENS else 0


@dataclass(frozen=True)
class AiBudgetUsage:
    used: int
    reserved: int
    included_used: int
    included_reserved: int
    pack_remaining: int
    pack_blocked: bool

    def included_remaining(self, limit: int) -> int:
        return max(limit - self.included_used - self.included_reserved, 0)

    def remaining(self, limit: int, tenant_id: str) -> int:
        if not limit:
            return 0
        unresolved_included = self.pack_blocked and self.included_used < limit
        usable_pack = 0 if unresolved_included or is_demo_assistant(tenant_id) else self.pack_remaining
        return self.included_remaining(limit) + usable_pack


def ai_budget_usage(session, tenant_id, start, end, *, included_limit: int) -> AiBudgetUsage:
    row = session.execute(text("""
        WITH monthly AS (
            SELECT coalesce(sum(tokens) FILTER (WHERE settled_at IS NOT NULL), 0) AS used,
                   coalesce(sum(reserved_tokens) FILTER (WHERE settled_at IS NULL), 0) AS reserved,
                   coalesce(sum(tokens - coalesce(pack_consumed_tokens, 0))
                            FILTER (WHERE settled_at IS NOT NULL), 0) AS included_used,
                   coalesce(sum(reserved_tokens - pack_reserved_tokens)
                            FILTER (WHERE settled_at IS NULL), 0) AS included_reserved,
                   coalesce(bool_or(included_limit_at_reservation IS DISTINCT FROM :limit
                                    AND reserved_tokens > pack_reserved_tokens)
                            FILTER (WHERE settled_at IS NULL), false) AS pack_blocked
            FROM ai_usage_events
            WHERE tenant_id = :tenant AND occurred_at >= :start AND occurred_at < :end
              AND reserved_tokens IS NOT NULL
        ), packs AS (
            SELECT coalesce((SELECT sum(tokens) FROM ai_pack_invoices
                             WHERE tenant_id = :tenant AND paid_at IS NOT NULL), 0)
                   - coalesce(sum(CASE WHEN settled_at IS NULL THEN pack_reserved_tokens
                                       ELSE pack_consumed_tokens END), 0) AS remaining
            FROM ai_usage_events
            WHERE tenant_id = :tenant
              AND ((settled_at IS NULL AND pack_reserved_tokens > 0) OR pack_consumed_tokens > 0)
        )
        SELECT used, reserved, included_used, included_reserved, greatest(packs.remaining, 0), pack_blocked
        FROM monthly CROSS JOIN packs
    """), {"tenant": tenant_id, "start": start, "end": end, "limit": included_limit}).one()
    return AiBudgetUsage(*(int(value) for value in row[:-1]), pack_blocked=row[-1])


def pro_quote(session, tenant_id, at, *, annual=False):
    price = os.getenv("SAAS_PRO_ANNUAL_KOPECKS" if annual else "SAAS_PRO_MONTHLY_KOPECKS", "")
    if (integration_access_mode() != "saas" or not paid_authority_available()
            or not re.fullmatch(r"[1-9][0-9]{0,11}", price)):
        return None
    if hosting_plan(session, tenant_id, at)[0] == HostingPlan.ENTERPRISE:
        return None
    last_end, pending = session.execute(text("""
        SELECT max(period_end) FILTER (WHERE paid_at IS NOT NULL AND period_start <= :at),
               bool_or(period_end > :at AND (paid_at IS NULL OR period_start > :at))
        FROM hosting_invoices WHERE tenant_id = :tenant
    """), {"tenant": tenant_id, "at": at}).one()
    if pending:
        return None
    today = at.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = max(today, last_end.astimezone(timezone.utc)) if last_end else today
    years, month_index = divmod(start.month - 1 + (12 if annual else 1), 12)
    year, month = start.year + years, month_index + 1
    end = start.replace(year=year, month=month, day=min(start.day, monthrange(year, month)[1]))
    return {"amount_kopecks": price, "period_start": start, "period_end": end}


def sku_usage(session, tenant_id):
    return session.scalar(text("""
        SELECT count(*) FROM offers JOIN products ON products.id = offers.product_id
        WHERE products.tenant_id = :tenant
    """), {"tenant": tenant_id})


def order_slot_available(session, tenant_id, at):
    plan, _ = hosting_plan(session, tenant_id, at)
    limit, _ = resource_limits(session, tenant_id, plan)
    return limit is None or order_usage(session, tenant_id, *utc_month(at))[0] < limit


def sku_slot_available(session, tenant_id, product_id, sku):
    if integration_access_mode() != "saas":
        return True
    lock_hosting(session, tenant_id)
    plan, _ = hosting_plan(session, tenant_id, datetime.now(timezone.utc))
    _, limit = resource_limits(session, tenant_id, plan)
    if limit is None:
        return True
    exists = session.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM offers WHERE product_id = :product_id AND sku = :sku
        )
    """), {"product_id": product_id, "sku": sku})
    return exists or sku_usage(session, tenant_id) < limit


def record_notifications(session, tenant_id, at):
    session.execute(text("""
        INSERT INTO hosting_notifications (tenant_id, kind, reference)
        SELECT tenant_id,
               CASE WHEN period_end <= :at THEN 'period_expired' ELSE 'period_ending' END,
               CAST(id AS text)
        FROM hosting_invoices
        WHERE tenant_id = :tenant AND paid_at IS NOT NULL AND period_start <= :at
          AND period_end <= :threshold
          AND NOT EXISTS (
              SELECT 1 FROM hosting_invoices AS renewal
              WHERE renewal.tenant_id = :tenant AND renewal.paid_at IS NOT NULL
                AND renewal.period_start = hosting_invoices.period_end
          )
        ON CONFLICT DO NOTHING
    """), {"tenant": tenant_id, "at": at, "threshold": at + timedelta(days=7)})

    plan, _ = hosting_plan(session, tenant_id, at)
    start, end = utc_month(at)
    order_limit, sku_limit = resource_limits(session, tenant_id, plan)
    notices = []
    token_limit = ai_token_limit(plan, tenant_id)
    measured = (
        ("order", order_usage(session, tenant_id, start, end)[0], order_limit),
        ("sku", sku_usage(session, tenant_id), sku_limit),
        ("ai_included", ai_budget_usage(session, tenant_id, start, end, included_limit=token_limit).included_used
         if token_limit else 0,
         token_limit or None),
    )
    for resource, amount, limit in measured:
        if limit is None:
            continue
        if amount >= limit:
            notices.append(f"{resource}_limit_reached")
        elif amount * 5 >= limit * 4:
            notices.append(f"{resource}_limit_warning")
    for kind in notices:
        session.execute(text("""
            INSERT INTO hosting_notifications (tenant_id, kind, reference)
            VALUES (:tenant, :kind, :reference) ON CONFLICT DO NOTHING
        """), {"tenant": tenant_id, "kind": kind, "reference": f"{start:%Y-%m}:{plan.value}"})
