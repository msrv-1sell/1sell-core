"""Read-only evidence for Free shop retention. Does not select shops for termination."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import re

from sqlalchemy import text

from src.core import db
from src.core.db import session_scope
from src.core.mw.tenant import integration_access_mode
from src.core.services.hosting import HostingPlan, hosting_plan


MISSING_EVIDENCE = (
    "complete_owner_and_staff_login_history", "complete_tenant_api_activity", "complete_dispute_history",
    "notice_delivery_and_end_of_waiting_period", "approved_retention_and_restore_evidence",
)

OBSERVATIONS = text("""
    SELECT
        (SELECT max(greatest(created_at, updated_at)) FROM orders WHERE tenant_id=:tenant) AS last_order_activity,
        (SELECT count(*) FROM orders WHERE tenant_id=:tenant
            AND status NOT IN ('cancelled', 'canceled', 'delivered', 'refunded')) AS nonfinal_orders,
        (SELECT count(*) FROM payments WHERE tenant_id=:tenant
            AND status NOT IN ('succeeded', 'cancelled', 'canceled', 'failed', 'refunded')) AS nonfinal_payments,
        (SELECT count(*) FROM payment_refunds r JOIN payments p ON p.id = r.payment_id
            WHERE p.tenant_id=:tenant AND r.status IN ('created', 'pending', 'failed')) AS refunds_to_check,
        (SELECT count(*) FROM payment_discrepancies WHERE tenant_id=:tenant AND resolved_at IS NULL) AS open_discrepancies
""")


def assess(tenant_id: str, now: datetime):
    read_only = db._engine.execution_options(postgresql_readonly=True)
    with session_scope(tenant_id=tenant_id, bind=read_only) as session:
        if not session.scalar(text("SELECT id FROM tenants WHERE id=:tenant"), {"tenant": tenant_id}):
            return {"tenant_id": tenant_id, "assessment": "not_found"}
        if hosting_plan(session, tenant_id, now)[0] != HostingPlan.FREE:
            return {"tenant_id": tenant_id, "assessment": "out_of_scope"}
        observed = session.execute(OBSERVATIONS, {"tenant": tenant_id}).mappings().one()
    last_order = observed["last_order_activity"]
    cutoff = now - timedelta(days=180)
    return {
        "tenant_id": tenant_id,
        "assessment": "recent_activity_observed" if last_order and last_order >= cutoff else "not_proven",
        "last_order_activity": last_order.astimezone(timezone.utc).isoformat() if last_order else None,
        "cutoff": cutoff.isoformat(),
        "nonfinal_orders": observed["nonfinal_orders"],
        "nonfinal_payments": observed["nonfinal_payments"],
        "refunds_to_check": observed["refunds_to_check"],
        "open_discrepancies": observed["open_discrepancies"],
        "missing_evidence": MISSING_EVIDENCE,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", action="append", required=True, help="Exact tenant ID, repeat up to 100 times")
    args = parser.parse_args()
    if integration_access_mode() != "saas":
        parser.error("The report requires SaaS mode")
    if len(args.tenant) > 100 or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", t) for t in args.tenant):
        parser.error("Invalid tenant selection")
    now = datetime.now(timezone.utc)
    try:
        report = [assess(tenant, now) for tenant in dict.fromkeys(args.tenant)]
    except Exception:
        parser.exit(1, "Could not verify the available evidence. No assessment was produced.\n")
    print(json.dumps({"as_of": now.isoformat(), "shops": report}, ensure_ascii=False))


if __name__ == "__main__":
    main()
