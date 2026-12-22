"""Build a release witness from the installation's stored authority."""

from sqlalchemy import text

from . import studio_design
from . import studio_release as licenses
from .storefront_appearance import publication_settings


class WitnessError(ValueError):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status


def owner_witness(session, trust: licenses.Trust, body, owner_ref):
    scope = body.scope
    if (scope.profile, scope.service_id, scope.installation_id) != (trust.profile, trust.service_id, trust.installation_id):
        raise WitnessError(404, "release_not_available")
    pin = next((pin for pin in trust.pins.releases if (pin.release_id, pin.sha256)
                == (body.release_id, body.asset_sha256)), None)
    if pin is None:
        raise WitnessError(404, "release_not_available")

    if not licenses.schema_ready(session):
        raise WitnessError(503, "release_verifier_unavailable")
    assignment = licenses.read_assignment(session, scope.store_id, scope.assignment_id)
    if assignment is None or not assignment.registered:
        raise WitnessError(404, "release_not_available")
    if scope.profile == "onprem-release-v1" and body.purpose != "enrollment" and assignment.confirmed_at is None:
        raise WitnessError(404, "release_not_available")
    stored = licenses.EnrollmentRequest.model_validate_json(licenses.wire.canonical_json(assignment.request))
    if scope != stored.scope or (body.purpose == "enrollment" and body.request_sha256 != licenses.request_digest(stored)):
        raise WitnessError(404, "release_not_available")
    owner = licenses.current_owner(session, scope.store_id)
    if owner is None or owner.revision != scope.owner_revision:
        raise WitnessError(409, "release_owner_revision_changed")

    if body.purpose == "enrollment" or assignment.confirmed_at is None:
        if body.purpose == "publication":
            raise WitnessError(404, "release_not_available")
        try:
            licenses.active_request(session, scope.store_id, scope.assignment_id,
                                    require_session=body.purpose == "enrollment")
        except licenses.StudioReleaseError as error:
            if str(error) == "studio_release_request_expired":
                raise WitnessError(410 if body.purpose == "enrollment" else 404, "release_enrollment_expired")
            raise WitnessError(409, "release_owner_revision_changed")

    published = body.purpose == "publication"
    if published:
        current = session.scalar(text("SELECT published_version FROM storefront_appearance WHERE tenant_id=:tenant"),
                                 {"tenant": scope.store_id})
        if current != body.publication_version:
            raise WitnessError(404, "release_not_available")
        design = studio_design.read_publication(session, scope.store_id, current)
        settings = publication_settings(session, scope.store_id, current)
        if (design is None or settings.storefront_id != "studio-pro" or settings.storefront_version != pin.storefront_version
                or (design.assignment_id, design.release_id, design.release_sha256)
                != (scope.assignment_id, pin.release_id, pin.sha256)):
            raise WitnessError(404, "release_not_available")
    return {
        "scope": scope.model_dump(mode="json"), "checked_at": licenses.wire.stamp(licenses.wire.now()),
        "request_sha256": body.request_sha256, "publication_version": (str(body.publication_version) if published else None),
        "published": published, "owner_ref": owner_ref(scope, owner.user_id),
    }
