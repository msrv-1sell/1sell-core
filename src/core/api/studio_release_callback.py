"""Private live ownership and publication witness for the Studio release verifier."""

from hmac import compare_digest

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from ..db import session_scope
from ..services import studio_design, studio_release as licenses, studio_release_peer as peer
from ..services.storefront_appearance import publication_settings

router = APIRouter(prefix="/internal/v1/extensions", include_in_schema=False)
PRIVATE = {"Cache-Control": "private, no-store"}


def _error(status: int, code: str):
    return JSONResponse({"detail": {"code": code}}, status_code=status, headers=PRIVATE)


@router.post("/release-owner-check")
def release_owner_check(inbound: Request, body: peer.WitnessRequest):
    inbound.state.seller_private = True
    trust = licenses.trust_configuration() if studio_design.enabled() else None
    remote = peer.configured(trust)
    if remote is None:
        return _error(404, "release_not_available")
    supplied = inbound.headers.getlist("Authorization")
    if len(supplied) != 1 or not supplied[0].isascii() or not compare_digest(supplied[0], "Bearer " + remote.callback_token):
        return _error(401, "release_verifier_unauthorized")
    scope = body.scope
    if (scope.profile, scope.service_id, scope.installation_id) != (trust.profile, trust.service_id, trust.installation_id):
        return _error(404, "release_not_available")
    pin = next((pin for pin in trust.pins.releases if (pin.release_id, pin.sha256)
                == (body.release_id, body.asset_sha256)), None)
    if pin is None:
        return _error(404, "release_not_available")

    with session_scope(tenant_id=scope.store_id) as session:
        if not licenses.schema_ready(session):
            return _error(503, "release_verifier_unavailable")
        assignment = licenses.read_assignment(session, scope.store_id, scope.assignment_id)
        if assignment is None or not assignment.registered:
            return _error(404, "release_not_available")
        stored = licenses.EnrollmentRequest.model_validate_json(licenses.wire.canonical_json(assignment.request))
        if scope != stored.scope or (body.purpose == "enrollment" and body.request_sha256 != licenses.request_digest(stored)):
            return _error(404, "release_not_available")
        owner = licenses.current_owner(session, scope.store_id)
        if owner is None or owner.revision != scope.owner_revision:
            return _error(409, "release_owner_revision_changed")

        if body.purpose == "enrollment" or assignment.confirmed_at is None:
            if body.purpose == "publication":
                return _error(404, "release_not_available")
            try:
                licenses.active_request(session, scope.store_id, scope.assignment_id,
                                        require_session=body.purpose == "enrollment")
            except licenses.StudioReleaseError as error:
                if str(error) == "studio_release_request_expired":
                    return _error(410 if body.purpose == "enrollment" else 404, "release_enrollment_expired")
                return _error(409, "release_owner_revision_changed")

        published = body.purpose == "publication"
        if published:
            current = session.scalar(text("SELECT published_version FROM storefront_appearance WHERE tenant_id=:tenant"),
                                     {"tenant": scope.store_id})
            if current != body.publication_version:
                return _error(404, "release_not_available")
            design = studio_design.read_publication(session, scope.store_id, current)
            settings = publication_settings(session, scope.store_id, current)
            if (design is None or settings.storefront_id != "studio-pro" or settings.storefront_version != pin.storefront_version
                    or (design.assignment_id, design.release_id, design.release_sha256)
                    != (scope.assignment_id, pin.release_id, pin.sha256)):
                return _error(404, "release_not_available")
        return JSONResponse({
            "scope": scope.model_dump(mode="json"), "checked_at": licenses.wire.stamp(licenses.wire.now()),
            "request_sha256": body.request_sha256, "publication_version": (str(body.publication_version) if published else None),
            "published": published, "owner_ref": remote.owner_ref(scope, owner.user_id),
        }, headers=PRIVATE)
