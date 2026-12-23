"""Private live ownership and publication witness for the Studio release verifier."""

from hmac import compare_digest

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..db import session_scope
from ..services import studio_design
from ..services import studio_release as licenses
from ..services import studio_release_onprem as delivery
from ..services import studio_release_peer as peer
from ..services import studio_release_secrets as credentials
from ..services.studio_release_witness import WitnessError, owner_witness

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
    return _witness(inbound, body, trust, remote, remote.callback_token)


@router.post("/onprem-release-owner-check")
def onprem_release_owner_check(inbound: Request, body: peer.WitnessRequest):
    inbound.state.seller_private = True
    if inbound.client is None or inbound.client.host not in {"127.0.0.1", "::1"}:
        return _error(404, "release_not_available")
    try:
        credential = credentials.bearer("STUDIO_RELEASE_MTLS_LOCAL_WITNESS_TOKEN")
    except ValueError:
        return _error(404, "release_not_available")
    supplied = inbound.headers.getlist("Authorization")
    if len(supplied) != 1 or not supplied[0].isascii() or not compare_digest(supplied[0], "Bearer " + credential):
        return _error(401, "release_verifier_unauthorized")
    trust = licenses.trust_configuration() if studio_design.enabled() else None
    remote = delivery.configured(trust, body.scope.store_id)
    if remote is None:
        return _error(404, "release_not_available")
    if (body.scope.store_id != remote.store_id or remote.assignment_id not in {None, body.scope.assignment_id}
            or (body.release_id, body.asset_sha256) != (remote.pin.release_id, remote.pin.sha256)):
        return _error(404, "release_not_available")
    return _witness(inbound, body, trust, remote, credential)


def _witness(inbound, body, trust, remote, credential):
    supplied = inbound.headers.getlist("Authorization")
    if len(supplied) != 1 or not supplied[0].isascii() or not compare_digest(supplied[0], "Bearer " + credential):
        return _error(401, "release_verifier_unauthorized")
    try:
        with session_scope(tenant_id=body.scope.store_id) as session:
            witness = owner_witness(session, trust, body, remote.owner_ref)
    except WitnessError as error:
        return _error(error.status, str(error))
    return JSONResponse(witness, headers=PRIVATE)
