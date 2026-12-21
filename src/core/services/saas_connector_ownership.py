"""Internal, point-in-time ownership checks for hosted connector assignments.

SAAS_CONNECTOR_OWNER_CHECK_ENABLED=1 enables local checks in SaaS. Results are
process-local and cannot authorize issuance. Issuance needs a persisted ownership
revision that changes with every ownership transition and an immutable assignment
record tied to that revision.
"""

import os
from dataclasses import dataclass, field
from typing import ClassVar, Literal
from uuid import UUID, uuid4

from sqlalchemy import select

from ..db import session_scope
from ..mw.tenant import integration_access_mode
from ..repositories.access_tokens import AccessTokensRepository
from ..table_metadata import reflected_tables
from . import saas_legal, seller_memberships


_PRODUCTS = frozenset({"connector.ozon", "connector.wildberries", "connector.yandex-market"})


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
    _principal: tuple[int, int] = field(repr=False)
    # Memberships have no revision that survives transfer away from and back to the same user.
    issuance_ready: ClassVar[Literal[False]] = False


def _current_principal(tenant_id: str, product_id: str, access_token: str) -> tuple[int, int]:
    if integration_access_mode() != "saas" or os.getenv("SAAS_CONNECTOR_OWNER_CHECK_ENABLED") != "1":
        raise OwnerCheckError("connector_owner_check_unavailable")
    if (
        not 0 < len(tenant_id) <= 128
        or "\x00" in tenant_id
        or product_id not in _PRODUCTS
        or not 0 < len(access_token) <= 512
        or not access_token.isascii()
        or "integrations.manage" not in seller_memberships.ROLE_OPERATIONS["owner"]
        or saas_legal.store_access_error(tenant_id) is not None
    ):
        raise OwnerCheckError("connector_owner_check_denied")

    with session_scope(tenant_id=tenant_id) as session:
        tokens = AccessTokensRepository(session).valid_query(access_token).subquery()
        shops, memberships, users = reflected_tables(session, "tenants", "seller_memberships", "users")
        # A statement snapshot binds the session, confirmation and membership to the same read.
        principal = session.execute(
            select(tokens.c.user_id, tokens.c.id)
            .join(users, users.c.id == tokens.c.user_id)
            .join(memberships, memberships.c.user_id == users.c.id)
            .join(shops, shops.c.id == memberships.c.tenant_id)
            .where(
                shops.c.id == tenant_id,
                shops.c.enabled.is_(True),
                memberships.c.role == "owner",
                memberships.c.revoked_at.is_(None),
                users.c.is_confirmed.is_(True),
            )
        ).one_or_none()
        if principal is None:
            raise OwnerCheckError("connector_owner_check_denied")
        return principal.user_id, principal.id


def begin_owner_check(tenant_id: str, product_id: str, *, access_token: str) -> CurrentOwnerCheck:
    """Check a live session and allocate a fresh scope using a server-generated ID."""
    principal = _current_principal(tenant_id, product_id, access_token)
    return CurrentOwnerCheck(AssignmentScope(tenant_id, product_id, uuid4()), principal)


def recheck_owner(previous: CurrentOwnerCheck, scope: AssignmentScope, *, access_token: str) -> None:
    """Recheck the original scope and session before continuing the same attempt."""
    if previous.scope != scope:
        raise OwnerCheckError("connector_owner_scope_changed")
    if _current_principal(scope.tenant_id, scope.product_id, access_token) != previous._principal:
        raise OwnerCheckError("connector_owner_check_denied")
