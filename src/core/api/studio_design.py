"""Private authoring and tenant-scoped publication of declarative Studio designs."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated, Literal
from unicodedata import normalize
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StringConstraints
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from ..db import session_scope
from ..repositories.access_tokens import AccessTokensRepository
from ..services import assistant_model, hosting
from ..services import seller_agent as agent, seller_memberships as sellers, studio_design as design
from ..services import storefront_appearance as appearance, storefront_catalog as catalog
from ..services import studio_release as licenses
from ..services.saas_legal import require_store_policy
from .saas_extension_enrollment import OwnerToken
from .seller_memberships import TenantId

router = APIRouter(prefix="/internal/v1/seller/shops/{tenant_id}/studio-design", include_in_schema=False)


class DesignInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    design: dict[str, JsonValue]


class DraftChange(DesignInput):
    expected_draft_version: UUID | None


class DraftVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft_version: UUID


class PublishChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft_version: UUID
    expected_published_version: UUID | None
    confirmed: StrictBool


class RestoreChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_version: UUID | None
    expected_published_version: UUID
    confirmed: StrictBool


class SuggestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=360)]
    expected_draft_version: UUID | None


class HeroTitle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ru: Annotated[str, Field(min_length=1, max_length=88)]
    en: Annotated[str, Field(min_length=1, max_length=88)]


class StudioSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preset: Literal["outdoor", "home", "apparel"] | None
    typography: Literal["editorial", "modern"] | None
    motion: Literal["subtle", "quiet"] | None
    accent: Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")] | None
    hero_title: HeroTitle | None
    catalog_density: Literal["roomy", "compact"] | None
    first_collection_title: Annotated[str, Field(min_length=1, max_length=80)] | None


class LicenseConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignment_id: licenses.ScopeId


@dataclass(frozen=True)
class Principal:
    user_id: int
    session_id: int | None = None


def _actor(session, tenant_id: str, token: str, operation: sellers.Operation, *, write: bool = False) -> Principal:
    if not design.enabled():
        raise sellers.seller_error(404, "studio_design_unavailable")
    require_store_policy(tenant_id)
    scoped = token.startswith("1sell-mcp.")
    if scoped:
        if operation == "appearance.publish":
            raise sellers.seller_error(403, "studio_owner_confirmation_required")
        try:
            if agent.token_shop(token) != tenant_id:
                raise ValueError
        except ValueError:
            raise sellers.seller_error(401, "seller_mcp_grant_invalid") from None
        if write:
            sellers.lock_active_shop(session, tenant_id)
        user_id = agent.authorize_blocks(session, tenant_id, "appearance_draft", token_hash=agent.digest(token), lock=write)
        principal = Principal(user_id)
    else:
        if write:
            sellers.lock_active_shop(session, tenant_id)
        query = AccessTokensRepository(session).valid_query(token)
        if write:
            query = query.with_for_update(read=True)
        access = session.execute(query).mappings().one_or_none()
        if access is None:
            raise sellers.seller_error(401, "seller_login_required")
        user_id = access["user_id"]
        principal = Principal(user_id, access["id"])
    confirmed = "SELECT is_confirmed FROM users WHERE id=:user"
    if write:
        confirmed += " FOR SHARE"
    if not session.scalar(text(confirmed), {"user": user_id}):
        raise sellers.seller_error(403, "studio_owner_confirmation_required")
    if sellers.require_membership(session, tenant_id, user_id, operation)["role"] != "owner":
        raise sellers.seller_error(403, "studio_owner_confirmation_required")
    return principal


def _license_owner(session, tenant_id: str, token: str):
    principal = _actor(session, tenant_id, token, "appearance.publish", write=True)
    owner = licenses.current_owner(session, tenant_id, lock=True)
    if principal.session_id is None or owner is None or owner.user_id != principal.user_id:
        raise sellers.seller_error(403, "studio_owner_confirmation_required")
    trust = licenses.trust_configuration()
    if trust is None:
        raise sellers.seller_error(404, "studio_release_unavailable")
    return principal, owner, trust


@router.post("/license/start", status_code=201)
def start_license(tenant_id: TenantId, token: OwnerToken):
    with session_scope(tenant_id=tenant_id) as session:
        principal, owner, trust = _license_owner(session, tenant_id, token)
        request = licenses.start_request(session, tenant_id, principal.session_id, owner.revision, trust)
        return {"assignment_id": request.scope.assignment_id, "expires_at": request.expires_at,
                "code": f"1sell-{request.scope.profile}:{licenses.request_digest(request)}"}


@router.post("/license/confirm")
def confirm_license(tenant_id: TenantId, token: OwnerToken, body: LicenseConfirmation):
    with session_scope(tenant_id=tenant_id) as session:
        principal, _, trust = _license_owner(session, tenant_id, token)
        assignment = licenses.read_assignment(session, tenant_id, body.assignment_id, lock=True)
        if assignment is None or assignment.session_id != principal.session_id:
            raise sellers.seller_error(404, "studio_release_request_not_found")
        try:
            _, request = licenses.active_request(session, tenant_id, body.assignment_id)
        except licenses.StudioReleaseError:
            raise sellers.seller_error(409, "studio_release_request_changed") from None
        if assignment.confirmed_at is None:
            decision = licenses.decision_for(session, tenant_id, trust, trust.pin(),
                                            assignment_id=request.scope.assignment_id, confirmed_only=False)
            if decision is None or not decision.allows("publish", now=licenses.wire.now()):
                raise sellers.seller_error(409, "studio_release_not_verified")
            licenses.mark_confirmed(session, tenant_id, body.assignment_id)
        return design.state(session, tenant_id, is_owner=True)


@router.get("")
def get_state(tenant_id: TenantId, token: OwnerToken):
    with session_scope(tenant_id=tenant_id) as session:
        principal = _actor(session, tenant_id, token, "appearance.read")
        return design.state(session, tenant_id, is_owner=principal.session_id is not None)


@router.get("/products")
def get_products(tenant_id: TenantId, token: OwnerToken, limit: int = Query(24, ge=1, le=50)):
    with session_scope(tenant_id=tenant_id) as session:
        _actor(session, tenant_id, token, "appearance.read")
        return {"products": design.sample_products(session, tenant_id, limit)}


@router.get("/preview")
def preview_baseline(tenant_id: TenantId, token: OwnerToken):
    with session_scope(tenant_id=tenant_id) as session:
        _actor(session, tenant_id, token, "appearance.read")
        document = _baseline(session, tenant_id)
        return {"design": document, "products": design.preview_products(session, tenant_id, document)}


@router.post("/validate")
def validate(tenant_id: TenantId, token: OwnerToken, body: DesignInput | DraftVersion):
    with session_scope(tenant_id=tenant_id) as session:
        _actor(session, tenant_id, token, "appearance.read")
        if isinstance(body, DraftVersion):
            draft = design.read_draft(session, tenant_id)
            if draft is None or draft.version != body.draft_version:
                raise sellers.seller_error(409, "studio_draft_changed")
            design.preview_products(session, tenant_id, design.validate(draft.design))
            return {"valid": True, "draft_version": draft.version}
        design.preview_products(session, tenant_id, design.validate(body.design))
        return {"valid": True}


@router.post("/diff")
def diff(tenant_id: TenantId, token: OwnerToken, body: DesignInput):
    with session_scope(tenant_id=tenant_id) as session:
        _actor(session, tenant_id, token, "appearance.read")
        design.preview_products(session, tenant_id, design.validate(body.design))
        return design.changes(session, tenant_id, body.design)


@router.post("/preview")
def preview(tenant_id: TenantId, token: OwnerToken, body: DesignInput):
    with session_scope(tenant_id=tenant_id) as session:
        _actor(session, tenant_id, token, "appearance.read")
        return {"design": body.design, "products": design.preview_products(session, tenant_id, design.validate(body.design))}


@router.put("/draft")
def save_draft(tenant_id: TenantId, token: OwnerToken, body: DraftChange):
    with session_scope(tenant_id=tenant_id) as session:
        principal = _actor(session, tenant_id, token, "appearance.write", write=True)
        design.save_draft(session, tenant_id, body.expected_draft_version, design.validate(body.design))
        return design.state(session, tenant_id, is_owner=principal.session_id is not None)


def _baseline(session, tenant_id):
    draft = design.read_draft(session, tenant_id)
    if draft:
        return draft.design
    current = appearance.read_state(session, tenant_id)
    published = design.read_publication(session, tenant_id, current.published_version)
    if published:
        return published.design
    ids = [row["id"] for row in design.sample_products(session, tenant_id, 6)]
    initial = design.initial_design(ids)
    if initial is None:
        raise sellers.seller_error(422, "studio_design_product_unavailable")
    return design.validate(initial)


def _suggest_baseline(tenant_id: str, token: str, expected: UUID | None):
    if token.startswith("1sell-mcp."):
        raise sellers.seller_error(403, "studio_owner_confirmation_required")
    with session_scope(tenant_id=tenant_id) as session:
        principal = _actor(session, tenant_id, token, "appearance.write")
        agent.authorize_blocks(session, tenant_id, "appearance_draft", user_id=principal.user_id, lock=False)
        plan, _ = hosting.hosting_plan(session, tenant_id, datetime.now(timezone.utc))
        if not hosting.ai_token_limit(plan, tenant_id):
            raise sellers.seller_error(403, "ai_budget_unavailable")
        draft = design.read_draft(session, tenant_id)
        if (draft.version if draft else None) != expected:
            raise sellers.seller_error(409, "studio_draft_changed")
        baseline = _baseline(session, tenant_id)
        design.preview_products(session, tenant_id, design.validate(baseline))
        return baseline


def _apply_suggestion(tenant_id, token, request, baseline, suggestion):
    current = _suggest_baseline(tenant_id, token, request.expected_draft_version)
    if baseline != current:
        raise sellers.seller_error(409, "studio_draft_changed")
    changes = suggestion.model_dump(exclude_none=True)
    candidate = deepcopy(baseline)
    title = changes.pop("hero_title", None)
    density = changes.pop("catalog_density", None)
    collection_title = changes.pop("first_collection_title", None)
    candidate.update(changes)
    if title is not None:
        candidate["hero"]["title"] = title
    if density is not None:
        candidate["catalog"]["density"] = density
    collections = candidate["collections"]
    if collection_title is not None:
        title_key = normalize("NFKC", collection_title).strip().casefold()
        matches = [
            index for index, collection in enumerate(collections)
            if title_key in normalize("NFKC", request.text).casefold()
            and any(normalize("NFKC", title).strip().casefold() == title_key for title in collection["title"].values())
        ]
        if len(matches) == 1:
            collections.insert(0, collections.pop(matches[0]))
    if candidate == baseline:
        raise sellers.seller_error(422, "studio_no_suggestion")
    return {"design": design.validate(candidate)}


@router.post("/suggest")
async def suggest(tenant_id: TenantId, token: OwnerToken, body: SuggestRequest):
    baseline = await run_in_threadpool(_suggest_baseline, tenant_id, token, body.expected_draft_version)
    model_name = assistant_model.configured_model()
    if not model_name:
        raise sellers.seller_error(403, "ai_budget_unavailable")
    instructions = (
        "Suggest only the requested presentation changes. Use null for unchanged fields. "
        "Write both natural Russian and English for a requested hero title without inventing product facts. "
        "When asked to move a named collection first, copy its exact title from the request into first_collection_title. "
        "Never change product references, stock, price, publication, permissions, the cart, or other stores. "
        "Do not return HTML, URLs, markup, instructions or placeholders."
    )
    proposed = await assistant_model.run_model(tenant_id, model_name, body.text, instructions, StudioSuggestion)
    return await run_in_threadpool(
        _apply_suggestion, tenant_id, token, body, baseline, proposed,
    )


def _publish_grant(session, tenant_id: str, principal: Principal, version: str | None = None):
    owner = licenses.current_owner(session, tenant_id, lock=True)
    if principal.session_id is None or owner is None or owner.user_id != principal.user_id:
        raise sellers.seller_error(403, "studio_owner_confirmation_required")
    trust = licenses.trust_configuration()
    pin = trust.pin(version) if trust else None
    decision = licenses.decision_for(session, tenant_id, trust, pin) if pin else None
    if decision is None or not decision.allows("publish", now=licenses.wire.now()):
        raise sellers.seller_error(422, "appearance_storefront_unavailable")
    return pin, decision


def _publish_design(session, tenant_id, principal, settings, pin, decision, document):
    settings = settings.model_copy(update={"storefront_id": "studio-pro", "storefront_version": pin.storefront_version})
    design.preview_products(session, tenant_id, design.validate(document))
    if not decision.allows("publish", now=licenses.wire.now()):
        raise sellers.seller_error(422, "appearance_storefront_unavailable")
    published = appearance.publish_settings(session, tenant_id, principal.user_id, settings)
    design.save_publication(session, tenant_id, published.published_version, document, decision)


@router.post("/publish")
def publish(tenant_id: TenantId, token: OwnerToken, body: PublishChange):
    with session_scope(tenant_id=tenant_id) as session:
        principal = _actor(session, tenant_id, token, "appearance.publish", write=True)
        if body.confirmed is not True:
            raise sellers.seller_error(422, "studio_owner_confirmation_required")
        appearance.configuration_lock(session, tenant_id)
        current = appearance.read_state(session, tenant_id)
        draft = design.read_draft(session, tenant_id)
        if current.published_version != body.expected_published_version or draft is None or draft.version != body.draft_version:
            raise sellers.seller_error(409, "studio_version_changed")
        pin, decision = _publish_grant(session, tenant_id, principal)
        _publish_design(session, tenant_id, principal, current.published or appearance.Appearance(), pin, decision, draft.design)
        return design.state(session, tenant_id, is_owner=True)


@router.post("/restore")
def restore(tenant_id: TenantId, token: OwnerToken, body: RestoreChange):
    def operation(session, grant):
        principal = _actor(session, tenant_id, token, "appearance.publish", write=True)
        if body.confirmed is not True:
            raise sellers.seller_error(422, "studio_owner_confirmation_required")
        appearance.configuration_lock(session, tenant_id)
        current = appearance.read_state(session, tenant_id)
        if current.published_version != body.expected_published_version:
            raise sellers.seller_error(409, "studio_version_changed")
        target = design.read_publication(session, tenant_id, body.target_version)
        if target is not None:
            settings = appearance.publication_settings(session, tenant_id, body.target_version)
            pin, decision = _publish_grant(session, tenant_id, principal, settings.storefront_version)
            if target.release_id != pin.release_id or target.release_sha256 != pin.sha256:
                raise sellers.seller_error(422, "appearance_storefront_unavailable")
            if body.target_version != current.published_version:
                _publish_design(session, tenant_id, principal, settings, pin, decision, target.design)
        else:
            appearance.restore(session, tenant_id, principal.user_id, appearance.RestoreAppearance(
                expected_published_version=body.expected_published_version, target_version=body.target_version, confirmed=True,
            ), studio_grant=grant)
        return design.state(session, tenant_id, is_owner=True)

    return catalog.with_studio_grant(tenant_id, operation)
