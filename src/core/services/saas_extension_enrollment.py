"""Owner enrollment and live, fail-closed hosted runtime authorization."""

import hashlib
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from secrets import token_hex
from uuid import UUID

from sqlalchemy import String, and_, insert, or_, select, text
from sqlalchemy.exc import NoSuchTableError, ProgrammingError

from ..db import session_scope
from ..table_metadata import reflected_tables
from . import saas_connector_assignments as assignments, saas_connector_ownership as ownership
from . import saas_extension_verifier as peer


CODE_PREFIX = "1sell-saas-v1:"
STUDIO = "storefront.studio-pro"
_TABLE = "saas_extension_enrollments"
_REGISTERED = "saas_extension_enrollment_registered"


def product_release(product_id: peer.Product) -> tuple[str, str | None]:
    if product_id != STUDIO:
        return "0.2.3", None
    if os.getenv("SAAS_EXTENSION_STUDIO_TEST_ENABLED") != "1":
        raise peer.EnrollmentError("extension_enrollment_not_found", 404)
    from . import storefront_catalog, storefront_entitlements

    card = next((card for card in storefront_catalog.snapshot()["items"] if
                 card["id"] == "studio-pro" and card["version"] == "1.0.0" and card["kind"] == "template"
                 and card["distribution"] == "commercial"), None)
    if card is None:
        raise peer.EnrollmentError("extension_verifier_unavailable")
    return "1.0.0", storefront_entitlements.card_digest(card)


def _session_binding(token: str) -> str:
    return hashlib.sha256(b"1sell-hosted-enrollment-session-v1:" + token.encode("ascii")).hexdigest()


def _scope(value: peer.Scope) -> ownership.AssignmentScope:
    return ownership.AssignmentScope(value.tenant_id, value.product_id, value.assignment_id)


def _view(scope: peer.Scope, status: peer.Status, expires_at: str | None) -> dict:
    return {"assignment_id": scope.assignment_id, "status": status, "expires_at": expires_at,
            "issuance_ready": False}


def _enrollment_table(session):
    try:
        table, = reflected_tables(session, _TABLE)
        return table
    except NoSuchTableError:
        raise peer.EnrollmentError("extension_verifier_unavailable") from None


def _lock_start_owner(session, checked: ownership.CurrentOwnerCheck, access_token: str) -> None:
    tenant_id = checked.scope.tenant_id
    if not session.scalar(text("SELECT enabled FROM tenants WHERE id=:tenant FOR NO KEY UPDATE"), {"tenant": tenant_id}):
        raise ownership.OwnerCheckError("connector_owner_check_denied")
    principal = ownership.current_owner(session, checked.scope, access_token=access_token, lock=True)
    if (principal.user_id, principal.session_id) != checked._principal or principal.revision != checked.owner_revision:
        raise ownership.OwnerCheckError("connector_owner_revision_changed")


def start(tenant_id: str, product_id: peer.Product, access_token: str) -> dict:
    service = peer.verifier()
    checked = ownership.begin_owner_check(tenant_id, product_id, access_token=access_token)
    version, digest = product_release(product_id)
    scope = peer.Scope(
        profile="saas-v1", service_id=service.service_id, assignment_id=checked.scope.assignment_id, tenant_id=tenant_id,
        owner_revision=str(checked.owner_revision), product_id=product_id, version=version,
        template_sha256=digest, expires_at=peer.stamp(peer.now() + timedelta(minutes=15)), nonce=token_hex(32),
    )
    with session_scope(tenant_id=tenant_id) as session:
        table = _enrollment_table(session)
        _lock_start_owner(session, checked, access_token)
        session.execute(insert(table).values(
            assignment_id=scope.assignment_id, tenant_id=tenant_id, scope=scope.model_dump(mode="json"),
            session_binding=_session_binding(access_token),
        ))
    # The verifier can now read the exact committed scope via its private owner callback.
    # On a transport failure the orphan cannot yield a code and expires with the request.
    service.register(scope)
    with session_scope(tenant_id=tenant_id) as session:
        # Core must still recognize the original owner session after the Hub round trip.
        _lock_start_owner(session, checked, access_token)
        if peer.now() >= peer.timestamp(scope.expires_at):
            raise peer.EnrollmentError("extension_enrollment_expired", 410)
        registered, = reflected_tables(session, _REGISTERED)
        session.execute(insert(registered).values(tenant_id=tenant_id, assignment_id=scope.assignment_id))
    return {"assignment_id": scope.assignment_id, "code": CODE_PREFIX + peer.enrollment_suffix(scope),
            "expires_at": scope.expires_at}


def _latest_scope(
    tenant_id: str, access_token: str, *, assignment_id: UUID | None, product_id: peer.Product | None,
    pending_only: bool = False,
) -> tuple[peer.Scope, str | None] | None:
    with session_scope(tenant_id=tenant_id) as session:
        table = _enrollment_table(session)
        bound, registered, revisions = reflected_tables(
            session, "saas_connector_assignments", _REGISTERED, "saas_connector_owner_revisions",
        )
        query = select(table.c.scope, bound.c.purchase_ref).join(registered, and_(
            registered.c.tenant_id == table.c.tenant_id, registered.c.assignment_id == table.c.assignment_id,
        )).outerjoin(bound, and_(
            bound.c.tenant_id == table.c.tenant_id, bound.c.assignment_id == table.c.assignment_id,
        )).where(table.c.tenant_id == tenant_id)
        session_binding = _session_binding(access_token)
        if assignment_id is not None:
            query = query.where(table.c.assignment_id == assignment_id, table.c.session_binding == session_binding)
        else:
            query = query.join(revisions, revisions.c.tenant_id == table.c.tenant_id).where(
                table.c.scope["product_id"].astext == product_id,
                table.c.scope["owner_revision"].astext == revisions.c.revision.cast(String),
            )
            pending_in_session = and_(bound.c.assignment_id.is_(None), table.c.session_binding == session_binding)
            if pending_only:
                query = query.where(pending_in_session, table.c.scope["expires_at"].astext > peer.stamp(peer.now()))
            else:
                query = query.where(or_(pending_in_session, bound.c.owner_revision == revisions.c.revision))
            query = query.order_by(
                bound.c.assignment_id.is_not(None).desc(),
                table.c.scope["expires_at"].astext.desc(), table.c.assignment_id.desc(),
            ).limit(1)
        record = session.execute(query).one_or_none()
        if record is None:
            return None
        return peer.Scope.model_validate_json(peer.canonical_json(record.scope)), record.purchase_ref


def _matches_profile(scope: peer.Scope, service: peer.Verifier) -> bool:
    return scope.service_id == service.service_id and product_release(scope.product_id) == (
        scope.version, scope.template_sha256,
    )


def _assignment(scope: peer.Scope, reference: str) -> assignments.ConnectorAssignment:
    return assignments.ConnectorAssignment(
        scope.tenant_id, scope.product_id, scope.assignment_id, scope.owner_revision, reference,
    )


def status(
    tenant_id: str, access_token: str, *, assignment_id: UUID | None = None,
    product_id: peer.Product | None = None, expected_product_id: peer.Product | None = None, confirm: bool = False,
) -> dict:
    if not peer.enabled():
        raise peer.EnrollmentError("extension_enrollment_disabled", 404)
    selected = _latest_scope(tenant_id, access_token, assignment_id=assignment_id, product_id=product_id)
    if selected is None:
        raise peer.EnrollmentError("extension_enrollment_not_found", 404)
    scope, recorded_ref = selected
    if expected_product_id is not None and expected_product_id != scope.product_id:
        raise peer.EnrollmentError("extension_enrollment_not_found", 404)
    result = _scope_status(scope, recorded_ref, access_token, confirm=confirm)
    if product_id is not None and recorded_ref is not None and result["status"] in {"revoked", "expired"}:
        pending = _latest_scope(tenant_id, access_token, assignment_id=None, product_id=product_id, pending_only=True)
        if pending is not None:
            return _scope_status(*pending, access_token, confirm=False)
    return result


def _scope_status(scope: peer.Scope, recorded_ref: str | None, access_token: str, *, confirm: bool) -> dict:
    tenant_id = scope.tenant_id
    checked = ownership.check_scope(_scope(scope), access_token)
    if str(checked.owner_revision) != scope.owner_revision:
        raise ownership.OwnerCheckError("connector_owner_revision_changed")
    if recorded_ref is None and peer.now() >= peer.timestamp(scope.expires_at):
        return _view(scope, "expired", scope.expires_at)
    if recorded_ref is None and not confirm:
        return _view(scope, "pending", scope.expires_at)
    prior = _assignment(scope, recorded_ref) if recorded_ref is not None else None
    if prior is not None:
        with session_scope(tenant_id=tenant_id) as session:
            try:
                assignments.verify_runtime_projection(session, prior)
            except ownership.OwnerCheckError as error:
                if str(error) == "connector_assignment_revoked":
                    return _view(scope, "revoked", None)
                raise
    try:
        service = peer.verifier()
        if not _matches_profile(scope, service):
            return _view(scope, "unavailable", scope.expires_at if prior is None else None)
        decision = service.check(scope, "runtime" if prior is not None else "enrollment", recorded_ref)
    except peer.EnrollmentError:
        return _view(scope, "unavailable", scope.expires_at if prior is None else None)
    if decision.status == "revoked" and prior is not None:
        assignments.revoke_assignment(prior)
    deadline = min(filter(None, (scope.expires_at, decision.enrollment_expires_at, decision.purchase_expires_at)))
    if decision.status != "confirmed":
        return _view(scope, decision.status, deadline if prior is None else decision.purchase_expires_at)
    if prior is not None:
        if peer.now() >= peer.timestamp(decision.purchase_expires_at):
            return _view(scope, "expired", decision.purchase_expires_at)
        ownership.recheck_owner(checked, _scope(scope), access_token=access_token)
        return _view(scope, "confirmed", decision.purchase_expires_at)
    if peer.now() >= peer.timestamp(deadline):
        return _view(scope, "expired", deadline)
    assignment = _assignment(scope, decision.purchase_ref)
    assignments.save_assignment(
        checked, assignments.VerifiedPurchase(assignment, checked._principal[0]), access_token=access_token,
        valid_until=min(peer.timestamp(deadline), peer.timestamp(decision.checked_at) + timedelta(seconds=30)),
    )
    return _view(scope, "confirmed", decision.purchase_expires_at)


@dataclass(frozen=True, slots=True)
class RuntimeGrant:
    scope: peer.Scope
    purchase_ref: str = field(repr=False)
    valid_until: datetime


def _runtime_snapshot(session, tenant_id: str, *, assignment_id: UUID | None = None,
                      product_id: peer.Product | None = None):
    # The callback and each runtime consumer read their fixed schema in one PostgreSQL
    # snapshot. Avoid catalog reflection and return the connection promptly.
    try:
        return session.execute(text("""
            SELECT enrollment.scope, revision.revision, bound.product_id, bound.owner_revision, bound.purchase_ref,
                   registered.assignment_id IS NOT NULL AS registered,
                   revoked.assignment_id IS NOT NULL AS revoked,
                   EXISTS (
                       SELECT FROM tenants AS shop
                       JOIN seller_memberships AS member ON member.tenant_id = shop.id
                       JOIN users AS account ON account.id = member.user_id
                       WHERE shop.id = enrollment.tenant_id AND shop.enabled AND account.is_confirmed
                         AND member.role = 'owner' AND member.revoked_at IS NULL
                   ) AS owner_active
            FROM saas_extension_enrollments AS enrollment
            LEFT JOIN saas_connector_owner_revisions AS revision USING (tenant_id)
            LEFT JOIN saas_connector_assignments AS bound
              ON bound.tenant_id = enrollment.tenant_id AND bound.assignment_id = enrollment.assignment_id
            LEFT JOIN saas_extension_enrollment_registered AS registered
              ON registered.tenant_id = enrollment.tenant_id AND registered.assignment_id = enrollment.assignment_id
            LEFT JOIN saas_connector_assignment_revocations AS revoked
              ON revoked.tenant_id = enrollment.tenant_id AND revoked.assignment_id = enrollment.assignment_id
            WHERE enrollment.tenant_id = :tenant AND (
                enrollment.assignment_id = :assignment OR (
                    bound.product_id = :product AND bound.owner_revision = revision.revision
                    AND revoked.assignment_id IS NULL
                )
            )
            ORDER BY enrollment.scope->>'expires_at' DESC, enrollment.assignment_id DESC
            LIMIT 1
        """), {"tenant": tenant_id, "assignment": assignment_id, "product": product_id}).one_or_none()
    except ProgrammingError as error:
        if getattr(error.orig, "pgcode", None) != "42P01":
            raise
        raise peer.EnrollmentError("extension_verifier_unavailable") from None


def _verify_witness(stored, scope: peer.Scope, purpose: str) -> None:
    if stored is None or stored.scope != scope.model_dump(mode="json"):
        raise peer.EnrollmentError("extension_enrollment_not_found", 404)
    if purpose != "register" and not stored.registered:
        raise peer.EnrollmentError("extension_enrollment_not_found", 404)
    if stored.revision is not None and str(stored.revision) != scope.owner_revision:
        raise ownership.OwnerCheckError("connector_owner_revision_changed")
    if purpose == "runtime":
        if stored.purchase_ref is None:
            raise peer.EnrollmentError("extension_enrollment_not_found", 404)
        if (stored.product_id, str(stored.owner_revision)) != (scope.product_id, scope.owner_revision):
            raise ownership.OwnerCheckError("connector_assignment_conflict")
        if stored.revoked:
            raise ownership.OwnerCheckError("connector_assignment_revoked")
    ownership.require_owner_scope(_scope(scope))
    if stored.revision is None or not stored.owner_active:
        raise ownership.OwnerCheckError("connector_owner_check_denied")


def runtime_grant(tenant_id: str, product_id: peer.Product) -> RuntimeGrant | None:
    """Read the local projection and release its connection before the verifier calls back."""
    try:
        service = peer.verifier()
        with session_scope(tenant_id=tenant_id) as session:
            stored = _runtime_snapshot(session, tenant_id, product_id=product_id)
            if stored is None:
                return None
            scope = peer.Scope.model_validate_json(peer.canonical_json(stored.scope))
            _verify_witness(stored, scope, "runtime")
            purchase_ref = stored.purchase_ref
        if not _matches_profile(scope, service):
            return None
        decision = service.check(scope, "runtime", purchase_ref)
        if decision.status != "confirmed" or not decision.runtime_allowed or decision.grant_expires_at is None:
            return None
        expires = peer.timestamp(decision.grant_expires_at)
        if not peer.now() < expires <= peer.timestamp(decision.purchase_expires_at):
            return None
        return RuntimeGrant(scope, purchase_ref, min(expires, peer.timestamp(decision.checked_at) + timedelta(seconds=30)))
    except (peer.EnrollmentError, ownership.OwnerCheckError, ValueError):
        return None


def runtime_allowed(session, tenant_id: str, product_id: peer.Product, grant: RuntimeGrant | None) -> bool:
    """Apply a fresh publisher grant only to the same current local projection."""
    if grant is None or not peer.enabled() or (grant.scope.tenant_id, grant.scope.product_id) != (
        tenant_id, product_id,
    ) or peer.now() >= grant.valid_until:
        return False
    try:
        stored = _runtime_snapshot(session, tenant_id, assignment_id=grant.scope.assignment_id)
        _verify_witness(stored, grant.scope, "runtime")
    except (peer.EnrollmentError, ownership.OwnerCheckError):
        return False
    return stored.purchase_ref == grant.purchase_ref and peer.now() < grant.valid_until


def owner_witness(scope: peer.Scope, purpose: str) -> dict:
    """Provide fresh Core evidence to the authenticated verifier without a buyer or seller token."""
    service = peer.verifier()
    if not _matches_profile(scope, service):
        raise peer.EnrollmentError("extension_enrollment_not_found", 404)
    if purpose != "runtime" and peer.now() >= peer.timestamp(scope.expires_at):
        raise peer.EnrollmentError("extension_enrollment_expired", 410)
    with session_scope(tenant_id=scope.tenant_id) as session:
        stored = _runtime_snapshot(session, scope.tenant_id, assignment_id=scope.assignment_id)
        _verify_witness(stored, scope, purpose)
        return {"scope": scope, "checked_at": peer.stamp(peer.now())}
