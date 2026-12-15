"""Seller read, draft, publish and restore operations for storefront presentation."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, File, Form, Response, UploadFile

from ..db import session_scope
from ..media_scope import media_prefix, media_public_url
from ..services.saas_legal import require_unrestricted_store
from ..mw.auth import SELLER_PREFIX
from ..mw.tenant import get_tenant_id
from ..services import seller_memberships as sellers, storefront_appearance as appearance
from ..services import storefront_catalog as catalog
from .seller_memberships import SellerUser, TenantId
from .seller_operations import store_catalog_photo

router = APIRouter(prefix=SELLER_PREFIX + "/shops/{tenant_id}/appearance", tags=["seller appearance"])
public_router = APIRouter(prefix="/meta", tags=["storefront appearance"])


class EditorState(appearance.AppearanceState):
    media_origin: str | None = None


@public_router.get("/appearance", response_model=appearance.PublicAppearance, operation_id="getStorefrontAppearance")
def get_published(response: Response):
    response.headers["Cache-Control"] = "no-store"
    tenant_id = get_tenant_id()
    with session_scope(tenant_id=tenant_id) as session:
        return appearance.read_published(session, tenant_id)


@router.get("", response_model=EditorState)
def get_editor(tenant_id: TenantId, user_id: SellerUser):
    with session_scope(tenant_id=tenant_id) as session:
        sellers.require_membership(session, tenant_id, user_id, "appearance.read")
        state = appearance.read_state(session, tenant_id)
    origin = None
    try:
        origin = media_public_url("", tenant_id).removesuffix("/media/")
    except ValueError:
        pass
    return EditorState(**state.model_dump(), media_origin=origin)


@router.get("/storefronts", operation_id="listSellerStorefronts")
def list_storefronts(tenant_id: TenantId, user_id: SellerUser) -> dict:
    with session_scope(tenant_id=tenant_id) as session:
        sellers.require_membership(session, tenant_id, user_id, "appearance.read")
    try:
        return catalog.snapshot()
    except catalog.CatalogUnavailable:
        raise sellers.seller_error(503, "appearance_storefront_catalog_unavailable") from None


@router.put("/draft", response_model=appearance.AppearanceState)
def save_draft(tenant_id: TenantId, user_id: SellerUser, change: appearance.DraftChange):
    with session_scope(tenant_id=tenant_id) as session:
        sellers.lock_active_shop(session, tenant_id)
        sellers.require_membership(session, tenant_id, user_id, "appearance.write")
        require_unrestricted_store(tenant_id)
        return appearance.save_draft(session, tenant_id, change)


@router.post("/draft/image", response_model=appearance.AppearanceState)
def upload_draft_image(
    tenant_id: TenantId, user_id: SellerUser,
    kind: Annotated[Literal["logo_url", "cover_url"], Form()],
    photo: Annotated[UploadFile, File()],
    expected_draft_version: Annotated[UUID | None, Form()] = None,
):
    with session_scope(tenant_id=tenant_id) as session:
        sellers.lock_active_shop(session, tenant_id)
        sellers.require_membership(session, tenant_id, user_id, "appearance.write")
        require_unrestricted_store(tenant_id)
        appearance.configuration_lock(session, tenant_id)
        state = appearance.read_state(session, tenant_id)
        if state.draft_version != expected_draft_version:
            raise sellers.seller_error(409, "appearance_draft_changed")
        baseline = state.draft or state.published or appearance.Appearance()
        appearance.require_storefront(baseline)
        url = store_catalog_photo(session, tenant_id, f"{media_prefix(tenant_id)}appearance/", photo)
        settings = baseline.model_copy(update={kind: url})
        return appearance.save_draft(session, tenant_id, appearance.DraftChange(
            expected_draft_version=expected_draft_version, settings=settings,
        ))


@router.post("/publish", response_model=appearance.AppearanceState)
def publish(tenant_id: TenantId, user_id: SellerUser, command: appearance.PublishDraft):
    with session_scope(tenant_id=tenant_id) as session:
        sellers.lock_active_shop(session, tenant_id)
        sellers.require_membership(session, tenant_id, user_id, "appearance.publish")
        require_unrestricted_store(tenant_id)
        return appearance.publish_draft(session, tenant_id, user_id, command)


@router.post("/restore", response_model=appearance.AppearanceState)
def restore(tenant_id: TenantId, user_id: SellerUser, command: appearance.RestoreAppearance):
    with session_scope(tenant_id=tenant_id) as session:
        sellers.lock_active_shop(session, tenant_id)
        sellers.require_membership(session, tenant_id, user_id, "appearance.publish")
        require_unrestricted_store(tenant_id)
        return appearance.restore(session, tenant_id, user_id, command)
