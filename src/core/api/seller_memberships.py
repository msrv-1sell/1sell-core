"""Seller shop discovery and authorization for the cabinet BFF."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, SecretStr

from ..db import session_scope
from ..mw.auth import SELLER_PREFIX
from ..repositories.access_tokens import AccessTokensRepository
from ..repositories.users import UsersRepository
from ..services import saas_legal
from ..services import seller_memberships as sellers
from ..services.order_channels import additional_order_read_channels
from ..versions import APPEARANCE_COMPATIBILITY, CONNECTOR_API_VERSION, CORE_API_VERSION

router = APIRouter(prefix=SELLER_PREFIX, tags=["seller"])
seller_bearer = HTTPBearer(scheme_name="sellerLoginBearer", auto_error=False)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Security(seller_bearer)]
TenantId = Annotated[str, Path(min_length=1, max_length=128)]


class Shop(BaseModel):
    tenant_id: str
    name: str
    role: sellers.Role


class ExtensionCompatibility(BaseModel):
    core: str = CORE_API_VERSION
    connector_api: str = CONNECTOR_API_VERSION
    appearance: str = APPEARANCE_COMPATIBILITY


class ShopAccess(Shop):
    operations: tuple[sellers.Operation, ...]
    order_read_channels: list[str] | None = None
    extension_compatibility: ExtensionCompatibility | None = None


class InvitationRequest(BaseModel):
    email: EmailStr


class InvitationIssued(BaseModel):
    tenant_id: str
    role: sellers.Role
    token: str
    expires_at: datetime


class InvitationAcceptance(BaseModel):
    token: SecretStr


def require_seller_login(request: Request, credentials: Credentials) -> int:
    request.state.seller_private = True
    if credentials is not None and 0 < len(credentials.credentials) <= 512:
        with session_scope(tenant_id="") as session:
            token = AccessTokensRepository(session).get_valid(credentials.credentials)
            if token is not None:
                user_id = token["user_id"]
                if saas_legal.mode() == "pilot":
                    return user_id
                user = UsersRepository(session).get_by_id(user_id)
                if user and user["is_confirmed"]:
                    return user_id
    raise sellers.seller_error(401, "seller_login_required")


SellerUser = Annotated[int, Depends(require_seller_login)]


@router.get("/shops", response_model=list[Shop])
def list_shops(user_id: SellerUser):
    with session_scope(tenant_id="") as session:
        return sellers.list_shops(session, user_id)


@router.get("/shops/{tenant_id}/access", response_model=ShopAccess, response_model_exclude_none=True)
def check_access(tenant_id: TenantId, user_id: SellerUser, operation: sellers.Operation | None = None):
    with session_scope(tenant_id=tenant_id) as session:
        shop = sellers.require_membership(session, tenant_id, user_id, operation)
        operations = sellers.ROLE_OPERATIONS[shop["role"]]
        channels = None
        if operation in (None, "orders.read") and "orders.read" in operations:
            channels = additional_order_read_channels(tenant_id) or None
        return ShopAccess(**shop, operations=operations, order_read_channels=channels,
                          extension_compatibility=ExtensionCompatibility())


@router.post("/shops/{tenant_id}/invitations", response_model=InvitationIssued, status_code=201)
def invite_staff(tenant_id: TenantId, invitation: InvitationRequest, user_id: SellerUser):
    with session_scope(tenant_id=tenant_id) as session:
        sellers.lock_active_shop(session, tenant_id)
        sellers.require_membership(session, tenant_id, user_id, "staff.manage")
        saas_legal.require_store_policy(tenant_id)
        return sellers.issue_invitation(session, tenant_id, invitation.email, "staff")


@router.post("/shops/{tenant_id}/invitations/accept", response_model=Shop)
def accept_invitation(tenant_id: TenantId, invitation: InvitationAcceptance, user_id: SellerUser):
    token = invitation.token.get_secret_value()
    if len(token) != 43:
        raise sellers.seller_error(404, "seller_invitation_not_found")
    with session_scope(tenant_id=tenant_id) as session:
        saas_legal.require_store_policy(tenant_id)
        sellers.accept_invitation(session, tenant_id, user_id, token)
        return sellers.require_membership(session, tenant_id, user_id)


@router.delete("/shops/{tenant_id}/staff/{staff_user_id}", status_code=204)
def revoke_staff(tenant_id: TenantId, staff_user_id: Annotated[int, Path(gt=0, le=2**63 - 1)], user_id: SellerUser):
    with session_scope(tenant_id=tenant_id) as session:
        sellers.lock_active_shop(session, tenant_id)
        sellers.require_membership(session, tenant_id, user_id, "staff.manage")
        sellers.revoke_staff(session, tenant_id, staff_user_id)
    return Response(status_code=204)


class StaffMember(BaseModel):
    user_id: int
    email: EmailStr
    revoked_at: datetime | None


@router.get("/shops/{tenant_id}/staff", response_model=list[StaffMember])
def list_staff(tenant_id: TenantId, user_id: SellerUser):
    with session_scope(tenant_id=tenant_id) as session:
        sellers.require_membership(session, tenant_id, user_id, "staff.manage")
        return sellers.list_staff(session, tenant_id)
