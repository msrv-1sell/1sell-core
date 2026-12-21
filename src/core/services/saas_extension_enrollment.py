"""Owner enrollment and live, fail-closed hosted runtime authorization."""

import hashlib
import os
from datetime import timedelta
from secrets import token_hex
from uuid import UUID

from sqlalchemy import String, and_, insert, or_, select, text
from sqlalchemy.exc import NoSuchTableError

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
        if not session.scalar(text("SELECT enabled FROM tenants WHERE id=:tenant FOR NO KEY UPDATE"), {"tenant": tenant_id}):
            raise ownership.OwnerCheckError("connector_owner_check_denied")
        principal = ownership.current_owner(session, checked.scope, access_token=access_token, lock=True)
        if (principal.user_id, principal.session_id) != checked._principal or principal.revision != checked.owner_revision:
            raise ownership.OwnerCheckError("connector_owner_revision_changed")
        session.execute(insert(table).values(
            assignment_id=scope.assignment_id, tenant_id=tenant_id, scope=scope.model_dump(mode="json"),
            session_binding=_session_binding(access_token),
        ))
    # The verifier can now read the exact committed scope via its private owner callback.
    # On a transport failure the orphan cannot yield a code and expires with the request.
    service.register(scope)
    with session_scope(tenant_id=tenant_id) as session:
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


def runtime_allowed(session, tenant_id: str, product_id: peer.Product) -> bool:
    """Require a current publisher grant in addition to the local projection."""
    try:
        service = peer.verifier()
        table = _enrollment_table(session)
        bound, revoked = reflected_tables(session, "saas_connector_assignments", "saas_connector_assignment_revocations")
        rows = session.execute(select(table.c.scope, bound.c.purchase_ref).join(bound, and_(
            bound.c.tenant_id == table.c.tenant_id, bound.c.assignment_id == table.c.assignment_id,
        )).where(
            table.c.tenant_id == tenant_id, bound.c.product_id == product_id,
            ~select(revoked.c.assignment_id).where(
                revoked.c.tenant_id == tenant_id, revoked.c.assignment_id == bound.c.assignment_id,
            ).exists(),
        ).order_by(table.c.scope["expires_at"].astext.desc()).limit(1)).one_or_none()
        if rows is None:
            return False
        scope = peer.Scope.model_validate_json(peer.canonical_json(rows.scope))
        if not _matches_profile(scope, service):
            return False
        assignment = _assignment(scope, rows.purchase_ref)
        assignments.verify_runtime_projection(session, assignment)
        decision = service.check(scope, "runtime", assignment.purchase_ref)
        if decision.status != "confirmed" or not decision.runtime_allowed or decision.grant_expires_at is None:
            return False
        if not peer.now() < peer.timestamp(decision.grant_expires_at) <= peer.timestamp(decision.purchase_expires_at):
            return False
        assignments.verify_runtime_projection(session, assignment)
        return True
    except (peer.EnrollmentError, ownership.OwnerCheckError, NoSuchTableError, ValueError):
        return False


def owner_witness(scope: peer.Scope, purpose: str) -> dict:
    """Provide fresh Core evidence to the authenticated verifier without a buyer or seller token."""
    service = peer.verifier()
    if not _matches_profile(scope, service):
        raise peer.EnrollmentError("extension_enrollment_not_found", 404)
    if purpose != "runtime" and peer.now() >= peer.timestamp(scope.expires_at):
        raise peer.EnrollmentError("extension_enrollment_expired", 410)
    with session_scope(tenant_id=scope.tenant_id) as session:
        table = _enrollment_table(session)
        bound, revisions, registered = reflected_tables(
            session, "saas_connector_assignments", "saas_connector_owner_revisions", _REGISTERED,
        )
        stored = session.execute(select(table.c.scope, bound.c.purchase_ref, revisions.c.revision)
                                 .outerjoin(bound, and_(bound.c.tenant_id == table.c.tenant_id,
                                                        bound.c.assignment_id == table.c.assignment_id))
                                 .outerjoin(revisions, revisions.c.tenant_id == table.c.tenant_id)
                                 .where(table.c.tenant_id == scope.tenant_id,
                                        table.c.assignment_id == scope.assignment_id)).one_or_none()
        if stored is None or stored.scope != scope.model_dump(mode="json"):
            raise peer.EnrollmentError("extension_enrollment_not_found", 404)
        if purpose != "register" and session.scalar(select(registered.c.assignment_id).where(
            registered.c.tenant_id == scope.tenant_id, registered.c.assignment_id == scope.assignment_id,
        )) is None:
            raise peer.EnrollmentError("extension_enrollment_not_found", 404)
        if stored.revision is not None and str(stored.revision) != scope.owner_revision:
            raise ownership.OwnerCheckError("connector_owner_revision_changed")
        if purpose == "runtime":
            if stored.purchase_ref is None:
                raise peer.EnrollmentError("extension_enrollment_not_found", 404)
            assignments.verify_runtime_projection(session, _assignment(scope, stored.purchase_ref))
        else:
            current = ownership.current_owner(session, _scope(scope))
            if str(current.revision) != scope.owner_revision:
                raise ownership.OwnerCheckError("connector_owner_revision_changed")
        return {"scope": scope, "checked_at": peer.stamp(peer.now())}
