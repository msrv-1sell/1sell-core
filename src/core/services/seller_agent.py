"""Shared, shop-scoped tools for the seller cabinet and MCP."""

import base64
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import text

from ..api import seller_operations
from ..db import session_scope
from .saas_legal import require_unrestricted_store
from . import seller_memberships as sellers, storefront_appearance as appearance
from . import seller_sync, storefront_catalog

ReadBlock = Literal["catalog", "orders", "sync", "appearance"]
READ_BLOCKS = frozenset(get_args(ReadBlock))
Block = Literal["catalog", "orders", "sync", "appearance", "appearance_draft", "sync_retry"]
SYNC_RETRY_BLOCKS: tuple[Block, ...] = ("sync", "sync_retry")
OPERATIONS: dict[Block, sellers.Operation] = {
    "catalog": "catalog.read", "orders": "orders.read", "sync": "integrations.manage",
    "appearance": "appearance.read", "appearance_draft": "appearance.write",
    "sync_retry": "integrations.manage",
}


class ToolQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] = ""
    channel: seller_operations.OrderChannel | None = None
    limit: int = Field(default=10, ge=1, le=20, strict=True)


class ToolReport(BaseModel):
    block: Literal["catalog", "orders", "appearance"]
    records: list[dict]
    one_c_configured: bool | None = None


SyncQuery = ToolQuery | seller_sync.SyncDetailBody
SyncReport = seller_sync.Synchronizations | seller_sync.SyncDetail
Report = ToolReport | SyncReport


def policy_blocks(blocks: list[Block], retry: bool) -> list[Block]:
    return [*blocks, "sync_retry"] if retry and "sync" in blocks else blocks


def block_access(session, tenant_id: str, user_id: int, *, lock: bool = False):
    shop = sellers.require_membership(session, tenant_id, user_id)
    if lock:
        # Revocation and concurrent access changes serialize with the report.
        locked = session.scalar(text("""
            SELECT role FROM seller_memberships
            WHERE tenant_id = :tenant AND user_id = :user_id AND revoked_at IS NULL FOR SHARE
        """), {"tenant": tenant_id, "user_id": user_id})
        if locked != shop["role"]:
            raise sellers.seller_error(403, "seller_membership_required")
    sql = "SELECT blocks, sync_retry_enabled FROM seller_agent_access WHERE tenant_id = :tenant"
    if lock:
        sql += " FOR SHARE"
    policy = session.execute(text(sql), {"tenant": tenant_id}).one_or_none()
    enabled = policy_blocks(policy.blocks, policy.sync_retry_enabled) if policy is not None else []
    available = [
        block for block, right in OPERATIONS.items()
        if block in enabled and right in sellers.ROLE_OPERATIONS[shop["role"]]
        and (block != "sync_retry" or shop["role"] == "owner")
    ]
    return shop["role"], enabled, available


def digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def token_prefix(tenant_id: str) -> str:
    return base64.urlsafe_b64encode(tenant_id.encode()).rstrip(b"=").decode()


def token_shop(token: str) -> str:
    if not 44 <= len(token) <= 740:
        raise ValueError("Invalid MCP token")
    prefix, packed, secret = token.split(".")
    if prefix != "1sell-mcp" or len(secret) != 43:
        raise ValueError("Invalid MCP token")
    tenant_id = base64.b64decode(packed + "=" * (-len(packed) % 4), altchars=b"-_", validate=True).decode()
    if not 1 <= len(tenant_id) <= 128 or token_prefix(tenant_id) != packed:
        raise ValueError("Invalid MCP token")
    return tenant_id


def lookup_grant(session, tenant_id: str, token_hash: str | None = None, *, grant_id: UUID | None = None,
                 lock: bool = False):
    sql = """
        SELECT id, subject_user_id, blocks, sync_retry_granted, expires_at FROM seller_mcp_grants
        WHERE tenant_id = :tenant AND revoked_at IS NULL AND expires_at > clock_timestamp()
    """
    sql += " AND token_hash = :token_hash" if grant_id is None else " AND id = :grant_id"
    if lock:
        sql += " FOR SHARE"
    row = session.execute(
        text(sql), {"tenant": tenant_id, "token_hash": token_hash, "grant_id": grant_id},
    ).mappings().one_or_none()
    if row is None:
        return None
    return {**row, "blocks": policy_blocks(row["blocks"], row["sync_retry_granted"])}


def grant_scope(token: str) -> tuple[str, str, datetime]:
    tenant_id = token_shop(token)
    token_hash = digest(token)
    with session_scope(tenant_id=tenant_id) as session:
        grant = lookup_grant(session, tenant_id, token_hash)
        if not grant:
            raise ValueError("Invalid or expired MCP token")
        block_access(session, tenant_id, grant["subject_user_id"])
        return tenant_id, token_hash, grant["expires_at"]


def external_blocks(tenant_id: str, token_hash: str) -> list[Block]:
    with session_scope(tenant_id=tenant_id) as session:
        grant = lookup_grant(session, tenant_id, token_hash)
        if grant is None:
            raise sellers.seller_error(401, "seller_mcp_grant_invalid")
        _, _, available = block_access(session, tenant_id, grant["subject_user_id"])
        return [block for block in available if block in grant["blocks"]]


def authorize_blocks(session, tenant_id: str, *blocks: Block, user_id: int | None = None,
                     token_hash: str | None = None, lock: bool = True) -> int:
    required = set(blocks)
    if token_hash is not None:
        grant = lookup_grant(session, tenant_id, token_hash, lock=lock)
        if grant is None:
            raise sellers.seller_error(401, "seller_mcp_grant_invalid")
        user_id = grant["subject_user_id"]
        if not required.issubset(grant["blocks"]):
            raise sellers.seller_error(403, "seller_agent_block_forbidden")
    if user_id is None:
        raise sellers.seller_error(401, "seller_login_required")
    _, _, available = block_access(session, tenant_id, user_id, lock=lock)
    if not required.issubset(available):
        raise sellers.seller_error(403, "seller_agent_block_forbidden")
    return user_id


def report(tenant_id: str, block: ReadBlock, query: SyncQuery, *, user_id: int | None = None,
           token_hash: str | None = None) -> Report:
    with session_scope(tenant_id=tenant_id) as session:
        if isinstance(query, seller_sync.SyncDetailBody):
            authorize_blocks(session, tenant_id, "sync", "orders", "catalog", user_id=user_id, token_hash=token_hash)
            return seller_sync.detail_report(session, tenant_id, query)
        user_id = authorize_blocks(session, tenant_id, block, user_id=user_id, token_hash=token_hash)
        if block == "appearance":
            state = appearance.read_state(session, tenant_id)
            return ToolReport(block=block, records=[state.model_dump(mode="json")])
        if block == "catalog":
            rows = seller_operations.catalog(tenant_id, user_id, limit=query.limit, q=query.query)
            return ToolReport(block=block, records=rows)
        if block == "orders":
            rows = seller_operations.orders(tenant_id, user_id, limit=query.limit, channel=query.channel)
            fields = ("id", "status", "total", "channel", "created_at", "currency")
            return ToolReport(block=block, records=[{key: row[key] for key in fields if key in row} for row in rows])
        if query.channel is not None and query.channel not in seller_sync.SYNC_CHANNELS:
            raise sellers.seller_error(422, "seller_sync_channel_invalid")
        return seller_sync.report(session, tenant_id, channel=query.channel)


def change_appearance_draft(tenant_id: str, change: appearance.DraftChange, *, user_id: int | None = None,
                            token_hash: str | None = None) -> appearance.AppearanceState:
    def save(session, grant):
        sellers.lock_active_shop(session, tenant_id)
        authorize_blocks(session, tenant_id, "appearance_draft", user_id=user_id, token_hash=token_hash)
        require_unrestricted_store(tenant_id)
        return appearance.save_draft(session, tenant_id, change, studio_grant=grant)

    return storefront_catalog.with_studio_grant(tenant_id, save)
