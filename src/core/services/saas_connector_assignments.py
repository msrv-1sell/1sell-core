"""Durable SaaS assignment projection. No transport, payment decision or issuance."""

import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import ClassVar, Literal
from uuid import UUID

from sqlalchemy import and_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import NoSuchTableError

from ..db import session_scope
from ..mw.tenant import integration_access_mode
from ..table_metadata import reflected_tables
from . import saas_connector_ownership as ownership
from .saas_connector_ownership import AssignmentScope, CurrentOwnerCheck, OwnerCheckError


_REVISION = re.compile(r"[1-9][0-9]{0,18}")
_PURCHASE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


@dataclass(frozen=True, slots=True)
class ConnectorAssignment:
    tenant_id: str
    product_id: str
    assignment_id: UUID
    owner_revision: str
    purchase_ref: str = field(repr=False)
    issuance_ready: ClassVar[Literal[False]] = False

    def __post_init__(self):
        if (
            not isinstance(self.assignment_id, UUID) or self.assignment_id.version != 4
            or not isinstance(self.tenant_id, str) or not 0 < len(self.tenant_id) <= 128 or "\x00" in self.tenant_id
            or not isinstance(self.product_id, str) or not 0 < len(self.product_id) <= 64
            or not isinstance(self.owner_revision, str) or not _REVISION.fullmatch(self.owner_revision)
            or int(self.owner_revision) > 2**63 - 1
            or not isinstance(self.purchase_ref, str) or not _PURCHASE_REF.fullmatch(self.purchase_ref)
        ):
            raise OwnerCheckError("connector_assignment_invalid")

    @property
    def scope(self) -> AssignmentScope:
        return AssignmentScope(self.tenant_id, self.product_id, self.assignment_id)


@dataclass(frozen=True, slots=True)
class VerifiedPurchase:
    """Fresh decision supplied by a trusted server caller for this exact assignment.

    The caller validates purchase status and connects its buyer to this Core owner
    before invoking Core. This value is never constructed from a client request.
    """

    assignment: ConnectorAssignment
    owner_user_id: int = field(repr=False)


@contextmanager
def _assignment_session(assignment: ConnectorAssignment):
    if (
        integration_access_mode() != "saas"
        or os.getenv("SAAS_CONNECTOR_ASSIGNMENTS_ENABLED") != "1"
        or os.getenv("SAAS_CONNECTOR_OWNER_CHECK_ENABLED") != "1"
    ):
        raise OwnerCheckError("connector_assignment_unavailable")
    with session_scope(tenant_id=assignment.tenant_id) as session:
        try:
            assignments, revocations = reflected_tables(
                session, "saas_connector_assignments", "saas_connector_assignment_revocations",
            )
        except NoSuchTableError:
            raise OwnerCheckError("connector_assignment_unavailable") from None
        # Serialize writes and rechecks in a tenant. NO KEY UPDATE lets 0087 take its FK lock
        # when a concurrent owner transfer writes its revision.
        if not session.scalar(text("SELECT true FROM tenants WHERE id = :tenant FOR NO KEY UPDATE"),
                              {"tenant": assignment.tenant_id}):
            raise OwnerCheckError("connector_assignment_not_found")
        yield session, assignments, revocations


def _stored_assignment(session, assignments, revocations, expected, *, missing="connector_assignment_not_found"):
    row = session.execute(
        select(assignments.c.product_id, assignments.c.owner_revision, assignments.c.purchase_ref,
               revocations.c.assignment_id.label("revoked_id"))
        .outerjoin(revocations, and_(
            revocations.c.assignment_id == assignments.c.assignment_id,
            revocations.c.tenant_id == assignments.c.tenant_id,
        ))
        .where(
            assignments.c.assignment_id == expected.assignment_id,
            assignments.c.tenant_id == expected.tenant_id,
        )
    ).one_or_none()
    if row is None:
        raise OwnerCheckError(missing)
    if (row.product_id, str(row.owner_revision), row.purchase_ref) != (
        expected.product_id, expected.owner_revision, expected.purchase_ref,
    ):
        raise OwnerCheckError("connector_assignment_conflict")
    return row.revoked_id is not None


def _check_purchase_owner(purchase: VerifiedPurchase, principal) -> None:
    if str(principal.revision) != purchase.assignment.owner_revision:
        raise OwnerCheckError("connector_owner_revision_changed")
    if type(purchase.owner_user_id) is not int or principal.user_id != purchase.owner_user_id:
        raise OwnerCheckError("connector_purchase_owner_mismatch")


def save_assignment(
    owner_check: CurrentOwnerCheck, purchase: VerifiedPurchase, *, access_token: str, valid_until: datetime | None = None,
) -> ConnectorAssignment:
    assignment = purchase.assignment
    if owner_check.scope != assignment.scope or str(owner_check.owner_revision) != assignment.owner_revision:
        raise OwnerCheckError("connector_assignment_conflict")
    if not isinstance(access_token, str) or not access_token:
        raise OwnerCheckError("connector_owner_check_denied")
    with _assignment_session(assignment) as (session, assignments, revocations):
        principal = ownership.current_owner(session, assignment.scope, access_token=access_token, lock=True)
        _check_purchase_owner(purchase, principal)
        if (principal.user_id, principal.session_id) != owner_check._principal:
            raise OwnerCheckError("connector_owner_check_denied")
        if valid_until is not None and datetime.now(timezone.utc) >= valid_until:
            raise OwnerCheckError("extension_enrollment_expired")
        if assignment.product_id == "storefront.studio-pro":
            studio, = reflected_tables(session, "saas_studio_purchase_shops")
            session.execute(insert(studio).values(
                purchase_ref=assignment.purchase_ref, tenant_id=assignment.tenant_id,
            ).on_conflict_do_nothing())
            bound = session.scalar(select(studio.c.tenant_id).where(
                studio.c.purchase_ref == assignment.purchase_ref, studio.c.tenant_id == assignment.tenant_id,
            ))
            if bound is None:
                raise OwnerCheckError("connector_assignment_conflict")
        saved = session.scalar(
            insert(assignments).values(
                assignment_id=assignment.assignment_id, tenant_id=assignment.tenant_id, product_id=assignment.product_id,
                owner_revision=int(assignment.owner_revision), purchase_ref=assignment.purchase_ref,
            ).on_conflict_do_nothing().returning(assignments.c.assignment_id)
        )
        if saved is None:
            revoked = _stored_assignment(
                session, assignments, revocations, assignment, missing="connector_assignment_conflict",
            )
            if revoked:
                raise OwnerCheckError("connector_assignment_revoked")
        return assignment


def verify_runtime_projection(session, assignment: ConnectorAssignment) -> None:
    """Verify local scope and current owner without taking out a new session or issuing a right."""
    assignments, revocations = reflected_tables(
        session, "saas_connector_assignments", "saas_connector_assignment_revocations",
    )
    if _stored_assignment(session, assignments, revocations, assignment):
        raise OwnerCheckError("connector_assignment_revoked")
    current = ownership.current_owner(session, assignment.scope)
    if str(current.revision) != assignment.owner_revision:
        raise OwnerCheckError("connector_owner_revision_changed")


def recheck_assignment(expected: ConnectorAssignment, purchase: VerifiedPurchase) -> ConnectorAssignment:
    """Revalidate a stored assignment using fresh server evidence and no seller session."""
    if expected != purchase.assignment:
        raise OwnerCheckError("connector_assignment_conflict")
    with _assignment_session(expected) as (session, assignments, revocations):
        if _stored_assignment(session, assignments, revocations, expected):
            raise OwnerCheckError("connector_assignment_revoked")
        principal = ownership.current_owner(session, expected.scope, lock=True)
        _check_purchase_owner(purchase, principal)
        return expected


def revoke_assignment(expected: ConnectorAssignment) -> None:
    """Append a terminal marker on trusted instruction, even when the owner has changed."""
    with _assignment_session(expected) as (session, assignments, revocations):
        if not _stored_assignment(session, assignments, revocations, expected):
            session.execute(insert(revocations).values(tenant_id=expected.tenant_id, assignment_id=expected.assignment_id))
