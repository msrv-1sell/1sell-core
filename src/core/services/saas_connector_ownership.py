"""Internal, point-in-time ownership checks for hosted connector assignments.

SAAS_CONNECTOR_OWNER_CHECK_ENABLED=1 enables local checks in SaaS. Results are
process-local and cannot authorize issuance. The persisted ownership revision
prevents an earlier check from surviving reassignment.
"""

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import ClassVar, Literal
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import NoSuchTableError

from ..db import session_scope
from ..mw.tenant import integration_access_mode
from ..repositories.access_tokens import AccessTokensRepository
from ..table_metadata import reflected_tables
from . import saas_legal, seller_memberships


_PRODUCTS = frozenset({"connector.ozon", "connector.wildberries", "connector.yandex-market", "storefront.studio-pro"})


class OwnerCheckError(ValueError):
    """A safe internal error code with no request or account data."""


@dataclass(frozen=True, slots=True)
class AssignmentScope:
    tenant_id: str
    product_id: str
    assignment_id: UUID


@dataclass(frozen=True, slots=True)
class CurrentOwnerCheck:
    """Process-local result. Keep the principal private and retain no access token."""

    scope: AssignmentScope
    owner_revision: int
    _principal: tuple[int, int] = field(repr=False)
    issuance_ready: ClassVar[Literal[False]] = False


def require_owner_scope(scope: AssignmentScope) -> None:
    if integration_access_mode() != "saas" or os.getenv("SAAS_CONNECTOR_OWNER_CHECK_ENABLED") != "1":
        raise OwnerCheckError("connector_owner_check_unavailable")
    tenant_id = scope.tenant_id
    operations = seller_memberships.ROLE_OPERATIONS["owner"]
    if (
        not 0 < len(tenant_id) <= 128
        or "\x00" in tenant_id
        or scope.product_id not in _PRODUCTS
        or "integrations.manage" not in operations
        or (scope.product_id == "storefront.studio-pro" and "appearance.write" not in operations)
        or saas_legal.store_access_error(tenant_id) is not None
    ):
        raise OwnerCheckError("connector_owner_check_denied")


def current_owner(session, scope: AssignmentScope, *, access_token: str | None = None, lock: bool = False):
    """Read current authority. A writer must first lock the tenant and keep this transaction open."""
    require_owner_scope(scope)
    if access_token is not None and (not 0 < len(access_token) <= 512 or not access_token.isascii()):
        raise OwnerCheckError("connector_owner_check_denied")
    try:
        shops, memberships, users, revisions = reflected_tables(
            session, "tenants", "seller_memberships", "users", "saas_connector_owner_revisions",
        )
    except NoSuchTableError:
        raise OwnerCheckError("connector_owner_check_unavailable") from None
    query = (
        select(memberships.c.user_id, revisions.c.revision)
        .join(users, users.c.id == memberships.c.user_id)
        .join(shops, shops.c.id == memberships.c.tenant_id)
        .join(revisions, revisions.c.tenant_id == shops.c.id)
        .where(
            shops.c.id == scope.tenant_id,
            shops.c.enabled.is_(True),
            memberships.c.role == "owner",
            memberships.c.revoked_at.is_(None),
            users.c.is_confirmed.is_(True),
        )
    )
    if lock:
        # A lock wait can cross an ownership transfer. Read the revision in a fresh statement
        # after locking the membership and account to avoid authorizing against the old snapshot.
        if session.execute(query.with_for_update(of=(memberships, users), read=True)).one_or_none() is None:
            raise OwnerCheckError("connector_owner_check_denied")
    if access_token is not None:
        tokens = AccessTokensRepository(session).valid_query(access_token)
        if lock:
            tokens = tokens.with_for_update(read=True)
        tokens = tokens.subquery()
        query = query.add_columns(tokens.c.id.label("session_id"), tokens.c.expires_at).join(
            tokens, tokens.c.user_id == users.c.id,
        )
    principal = session.execute(query).one_or_none()
    if principal is None or (access_token is not None and principal.expires_at <= datetime.now(timezone.utc)):
        raise OwnerCheckError("connector_owner_check_denied")
    return principal


def check_scope(scope: AssignmentScope, access_token: str) -> CurrentOwnerCheck:
    require_owner_scope(scope)
    with session_scope(tenant_id=scope.tenant_id) as session:
        principal = current_owner(session, scope, access_token=access_token)
        return CurrentOwnerCheck(scope, principal.revision, (principal.user_id, principal.session_id))


def begin_owner_check(tenant_id: str, product_id: str, *, access_token: str) -> CurrentOwnerCheck:
    """Check a live session and allocate a fresh scope using a server-generated ID."""
    return check_scope(AssignmentScope(tenant_id, product_id, uuid4()), access_token)


def recheck_owner(previous: CurrentOwnerCheck, scope: AssignmentScope, *, access_token: str) -> None:
    """Recheck the original scope and session before continuing the same attempt."""
    if previous.scope != scope:
        raise OwnerCheckError("connector_owner_scope_changed")
    current = check_scope(scope, access_token)
    if current.owner_revision != previous.owner_revision:
        raise OwnerCheckError("connector_owner_revision_changed")
    if current._principal != previous._principal:
        raise OwnerCheckError("connector_owner_check_denied")
