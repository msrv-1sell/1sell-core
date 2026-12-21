"""Private storefront cabinet routes for hosted extension enrollment."""

import os
import re
from hmac import compare_digest
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, model_validator

from ..services import saas_extension_enrollment as enrollment, saas_extension_verifier as peer
from ..services.saas_connector_ownership import OwnerCheckError
from .seller_memberships import TenantId

router = APIRouter(prefix="/internal/v1/seller/shops/{tenant_id}/extension-enrollments", include_in_schema=False)
peer_router = APIRouter(prefix="/internal/v1/extensions", include_in_schema=False)


def _owner_token(request: Request) -> str:
    request.state.seller_private = True
    headers = request.headers.getlist("Authorization")
    if len(headers) == 1 and headers[0].startswith("Bearer "):
        token = headers[0][7:]
        if 0 < len(token) <= 512 and token.isascii() and not any(c.isspace() for c in token):
            return token
    raise HTTPException(401, detail={"code": "seller_login_required"})


OwnerToken = Annotated[str, Depends(_owner_token)]


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Start(StrictBody):
    product_id: peer.Product


class Confirm(StrictBody):
    assignment_id: UUID
    expected_product_id: peer.Product | None = None


class StatusLookup(StrictBody):
    assignment_id: UUID | None = None
    product_id: peer.Product | None = None
    expected_product_id: peer.Product | None = None

    @model_validator(mode="after")
    def one_key(self):
        if (self.assignment_id is None) == (self.product_id is None) or (
            self.assignment_id is None and self.expected_product_id is not None
        ):
            raise ValueError("Provide one lookup key")
        return self


class Started(BaseModel):
    assignment_id: UUID
    code: str
    expires_at: peer.Timestamp


class EnrollmentStatus(BaseModel):
    assignment_id: UUID
    status: peer.Status
    expires_at: peer.Timestamp | None
    issuance_ready: Literal[False]


class OwnerWitnessRequest(StrictBody):
    scope: peer.Scope
    purpose: Literal["register", "enrollment", "runtime"]


class OwnerWitness(BaseModel):
    scope: peer.Scope
    checked_at: peer.Timestamp


def _run(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except peer.EnrollmentError as error:
        raise HTTPException(error.status, detail={"code": str(error)}) from None
    except OwnerCheckError as error:
        code = str(error)
        status = 403 if code == "connector_owner_check_denied" else 409
        if code == "connector_owner_check_unavailable":
            status = 503
        raise HTTPException(status, detail={"code": code}) from None


@router.post("/start", response_model=Started, status_code=201)
def start(tenant_id: TenantId, body: Start, token: OwnerToken):
    return _run(enrollment.start, tenant_id, body.product_id, token)


@router.post("/status", response_model=EnrollmentStatus)
def status(tenant_id: TenantId, body: StatusLookup, token: OwnerToken):
    return _run(enrollment.status, tenant_id, token, assignment_id=body.assignment_id, product_id=body.product_id,
                expected_product_id=body.expected_product_id)


@router.post("/confirm", response_model=EnrollmentStatus)
def confirm(tenant_id: TenantId, body: Confirm, token: OwnerToken):
    return _run(enrollment.status, tenant_id, token, assignment_id=body.assignment_id,
                expected_product_id=body.expected_product_id, confirm=True)


def _require_peer(request: Request) -> None:
    request.state.seller_private = True
    expected = os.getenv("SAAS_EXTENSION_OWNER_CALLBACK_TOKEN", "")
    supplied = request.headers.getlist("Authorization")
    if (
        not peer.enabled() or not re.fullmatch(r"[A-Za-z0-9._~-]{32,512}", expected)
        or expected == os.getenv("SAAS_EXTENSION_VERIFIER_TOKEN")
    ):
        raise HTTPException(404, detail={"code": "extension_enrollment_not_found"})
    if len(supplied) != 1 or not supplied[0].isascii() or not compare_digest(supplied[0], "Bearer " + expected):
        raise HTTPException(401, detail={"code": "extension_verifier_unauthorized"})


@peer_router.post("/owner-check", response_model=OwnerWitness, dependencies=[Depends(_require_peer)])
def owner_check(body: OwnerWitnessRequest):
    try:
        return _run(enrollment.owner_witness, body.scope, body.purpose)
    except HTTPException as error:
        # The private verifier transport checks the exact callback error code.
        return JSONResponse({"detail": error.detail}, status_code=error.status_code)
