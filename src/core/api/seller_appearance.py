"""Seller read, draft, publish and restore operations for storefront presentation."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, File, Form, Response, UploadFile
from fastapi.responses import JSONResponse
from typing_extensions import NotRequired, TypedDict

from ..db import session_scope
from ..media_scope import media_prefix, media_public_url
from ..services.saas_legal import require_unrestricted_store
from ..mw.auth import SELLER_PREFIX
from ..mw.tenant import get_tenant_id
from ..services import seller_memberships as sellers, storefront_appearance as appearance
from ..services import storefront_catalog as catalog
from ..services import studio_design, studio_release_peer
from .seller_memberships import SellerUser, TenantId
from .seller_operations import store_catalog_photo

router = APIRouter(prefix=SELLER_PREFIX + "/shops/{tenant_id}/appearance", tags=["seller appearance"])
public_router = APIRouter(prefix="/meta", tags=["storefront appearance"])


class EditorState(appearance.AppearanceState):
    media_origin: str | None = None


class StorefrontTranslations(TypedDict):
    en: str
    ru: str


class StorefrontPreset(TypedDict):
    theme: Literal["classic", "soft"]
    accent: str
    layout: catalog.Layout


class StorefrontCard(TypedDict):
    id: str
    version: str
    publisher: str
    name: StorefrontTranslations
    description: StorefrontTranslations
    countries: list[str]
    languages: list[str]
    license: str
    kind: Literal["template", "standalone"]
    distribution: Literal["builtin", "community", "commercial"]
    compatibility: str
    preset: StorefrontPreset | None
    selectable: NotRequired[bool]


class StorefrontCatalog(TypedDict):
    schema_version: Literal[1]
    items: list[StorefrontCard]


class StorefrontPolicy(TypedDict):
    id: str
    version: str
    saas: bool
    self_hosted: bool
    ai_ready: bool
    verified: bool
    storage: Literal["core_only", "external", "unknown"]
    additional_data: StorefrontTranslations
    on_switch: StorefrontTranslations
    on_expiry: StorefrontTranslations
    retention: StorefrontTranslations
    export_instructions: StorefrontTranslations


class StorefrontPolicies(TypedDict):
    schema_version: Literal[1]
    items: list[StorefrontPolicy]


@public_router.get("/appearance", response_model=appearance.PublicAppearance, operation_id="getStorefrontAppearance")
def get_published(response: Response):
    response.headers["Cache-Control"] = "no-store"
    tenant_id = get_tenant_id()
    if studio_design.enabled():
        studio_release_peer.refresh(tenant_id, published=True)
    result = catalog.with_studio_grant(tenant_id, lambda session, grant: appearance.read_published(
        session, tenant_id, studio_grant=grant,
    ))
    if isinstance(result, appearance.StudioPublicAppearance):
        return JSONResponse(result.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
    return result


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


@router.get("/storefronts", response_model=StorefrontCatalog, operation_id="listSellerStorefronts")
def list_storefronts(tenant_id: TenantId, user_id: SellerUser, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"

    def read(session, grant):
        sellers.require_membership(session, tenant_id, user_id, "appearance.read")
        return catalog.seller_snapshot(tenant_id, session=session, studio_grant=grant)

    try:
        return catalog.with_studio_grant(tenant_id, read)
    except catalog.CatalogUnavailable:
        raise sellers.seller_error(503, "appearance_storefront_catalog_unavailable") from None


@router.get(
    "/storefront-policies", response_model=StorefrontPolicies, operation_id="listSellerStorefrontPolicies",
    responses={
        200: {"headers": {"Cache-Control": {"schema": {"type": "string", "enum": ["no-store"]}}}},
        401: {"description": "Seller session required"},
        403: {"description": "Store appearance permission required"},
        503: {"description": "The trusted policy snapshot is unavailable"},
    },
)
def list_storefront_policies(tenant_id: TenantId, user_id: SellerUser, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    with session_scope(tenant_id=tenant_id) as session:
        sellers.require_membership(session, tenant_id, user_id, "appearance.read")
    try:
        return catalog.policy_snapshot()
    except catalog.CatalogUnavailable:
        raise sellers.seller_error(503, "appearance_storefront_policies_unavailable") from None


@router.put("/draft", response_model=appearance.AppearanceState)
def save_draft(tenant_id: TenantId, user_id: SellerUser, change: appearance.DraftChange):
    def save(session, grant):
        sellers.lock_active_shop(session, tenant_id)
        sellers.require_membership(session, tenant_id, user_id, "appearance.write")
        require_unrestricted_store(tenant_id)
        return appearance.save_draft(session, tenant_id, change, studio_grant=grant)

    return catalog.with_studio_grant(tenant_id, save)


@router.post("/draft/image", response_model=appearance.AppearanceState)
def upload_draft_image(
    tenant_id: TenantId, user_id: SellerUser,
    kind: Annotated[Literal["logo_url", "cover_url"], Form()],
    photo: Annotated[UploadFile, File()],
    expected_draft_version: Annotated[UUID | None, Form()] = None,
):
    def save_image(session, grant):
        sellers.lock_active_shop(session, tenant_id)
        sellers.require_membership(session, tenant_id, user_id, "appearance.write")
        require_unrestricted_store(tenant_id)
        appearance.configuration_lock(session, tenant_id)
        state = appearance.read_state(session, tenant_id)
        if state.draft_version != expected_draft_version:
            raise sellers.seller_error(409, "appearance_draft_changed")
        baseline = state.draft or state.published or appearance.Appearance()
        appearance.require_storefront(baseline, tenant_id, session=session, studio_grant=grant)
        url = store_catalog_photo(session, tenant_id, f"{media_prefix(tenant_id)}appearance/", photo)
        settings = baseline.model_copy(update={kind: url})
        return appearance.save_draft(session, tenant_id, appearance.DraftChange(
            expected_draft_version=expected_draft_version, settings=settings,
        ), studio_grant=grant)

    return catalog.with_studio_grant(tenant_id, save_image)


@router.post("/publish", response_model=appearance.AppearanceState)
def publish(tenant_id: TenantId, user_id: SellerUser, command: appearance.PublishDraft):
    def publish_draft(session, grant):
        sellers.lock_active_shop(session, tenant_id)
        sellers.require_membership(session, tenant_id, user_id, "appearance.publish")
        require_unrestricted_store(tenant_id)
        return appearance.publish_draft(session, tenant_id, user_id, command, studio_grant=grant)

    return catalog.with_studio_grant(tenant_id, publish_draft)


@router.post("/restore", response_model=appearance.AppearanceState)
def restore(tenant_id: TenantId, user_id: SellerUser, command: appearance.RestoreAppearance):
    def restore_version(session, grant):
        sellers.lock_active_shop(session, tenant_id)
        sellers.require_membership(session, tenant_id, user_id, "appearance.publish")
        require_unrestricted_store(tenant_id)
        return appearance.restore(session, tenant_id, user_id, command, studio_grant=grant)

    return catalog.with_studio_grant(tenant_id, restore_version)
