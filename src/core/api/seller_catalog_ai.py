"""Private seller drafts for catalog copy and product gallery photos."""

from base64 import b64encode
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import logging
from pathlib import PurePosixPath
import re
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

import anyio
from fastapi import APIRouter, HTTPException, UploadFile
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from sqlalchemy import func, select, text
from starlette.concurrency import run_in_threadpool

from ..catalog_attributes import catalog_attributes, catalog_specifications, edited_attribute
from ..catalog_media import catalog_media_kind, catalog_media_urls, catalog_photo_id
from ..db import session_scope
from ..media_client import get_media_client
from ..media_scope import managed_media_key, owns_media_key
from ..mw.auth import SELLER_PREFIX
from ..mw.tenant import integration_access_mode
from ..repositories.products_batch import ProductBatchRepository
from ..services import assistant_model, catalog_ai_drafts, catalog_ai_provider as provider, hosting, saas_legal, seller_agent
from ..services.seller_memberships import ROLE_OPERATIONS, lock_active_shop, seller_error
from . import ai_budget
from .seller_memberships import SellerUser, TenantId
from .seller_operations import (
    ExternalId, PhotoId, SpecificationName, SpecificationText, append_gallery_item, catalog_photo_folder,
    gallery_sources, prepare_product_photo, store_catalog_media,
)

router = APIRouter(prefix=SELLER_PREFIX + "/shops/{tenant_id}/catalog/assistant", tags=["seller catalog assistant"])
logger = logging.getLogger(__name__)
Action = Literal["content", "analyze", "edit", "generate"]
DraftField = Literal["description", "specifications", "alt"]
MAX_PHOTO = 900 * 1024
DESCRIPTION = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]
ALT = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
INSTRUCTION = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
DEFAULT_FIELDS = {"content": ["description", "specifications"], "analyze": ["description", "specifications", "alt"]}
INVALID_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")
PROVIDER_ERRORS = {
    "catalog_ai_disabled": 403,
    "catalog_ai_invalid_input": 422,
    "catalog_ai_invalid_output": 502,
    "catalog_ai_provider_unavailable": 502,
    "catalog_ai_screening_unavailable": 502,
    "catalog_ai_usage_unavailable": 502,
    "catalog_ai_privacy_blocked": 422,
}


def clean_text(value: str) -> str:
    if INVALID_TEXT.search(value):
        raise ValueError("Invalid characters in catalog text")
    return value


class Specification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: SpecificationName
    value: SpecificationText

    @field_validator("name")
    @classmethod
    def clean_name(cls, value):
        if any(ord(char) < 32 for char in value):
            raise ValueError("Invalid specification name")
        return clean_text(value)

    @field_validator("value")
    @classmethod
    def clean_value(cls, value):
        return clean_text(value)


class DraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    expected_version: PhotoId
    request_id: UUID
    action: Action
    instruction: INSTRUCTION
    photo_id: PhotoId | None = None
    fields: Annotated[list[DraftField], Field(max_length=3)] = Field(default_factory=list)

    @field_validator("external_id", "instruction")
    @classmethod
    def clean_input(cls, value):
        return clean_text(value)

    @model_validator(mode="after")
    def action_parameters(self):
        if (self.photo_id is not None) != (self.action in {"analyze", "edit"}):
            raise ValueError("Invalid photo selection")
        if not self.instruction and self.action in {"edit", "generate"}:
            raise ValueError("An instruction is required")
        if len(set(self.fields)) != len(self.fields) or set(self.fields) - set(DEFAULT_FIELDS.get(self.action, [])):
            raise ValueError("Invalid fields for this action")
        return self


class SelectedEdits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: PhotoId
    description: DESCRIPTION = ""
    specifications: Annotated[list[Specification], Field(max_length=20)] = Field(default_factory=list)
    alt: ALT = ""
    add_image: bool = Field(default=False, strict=True)

    @field_validator("description", "alt")
    @classmethod
    def clean_edit(cls, value):
        return clean_text(value)

    @model_validator(mode="after")
    def selected_fields(self):
        if not (self.add_image or self.specifications or self.model_fields_set & {"alt", "description"}):
            raise ValueError("Select fields to apply")
        if len({item.name.casefold() for item in self.specifications}) != len(self.specifications):
            raise ValueError("Specification names must be distinct")
        return self


class AssistantState(BaseModel):
    version: PhotoId
    enabled: bool
    actions: list[Action]
    photo_ids: list[PhotoId]
    reservations: dict[Action, str]


class DraftText(BaseModel):
    description: DESCRIPTION | None
    specifications: Annotated[list[Specification], Field(max_length=20)]
    alt: ALT | None
    tokens: hosting.AiCounter


class DraftResponse(DraftText):
    draft_id: UUID
    external_id: str
    version: PhotoId
    action: Action
    photo_id: PhotoId | None
    image_base64: str | None


class Applied(BaseModel):
    applied: Literal[True] = True


@dataclass(frozen=True, repr=False)
class DraftWork:
    id: UUID
    fields: list[str]
    context: dict
    photo: bytes | None
    recovery_limit: int | None = None


def fingerprint(value) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def access(session, tenant_id, user_id, *, write=False):
    if write:
        lock_active_shop(session, tenant_id)
    role, _, available = seller_agent.block_access(session, tenant_id, user_id, lock=write)
    if "catalog" not in available or not {"catalog.read", "catalog.write"}.issubset(ROLE_OPERATIONS[role]):
        raise seller_error(403, "seller_agent_block_forbidden")
    if write:
        saas_legal.require_unrestricted_store(tenant_id)
    catalog_ai_drafts.set_author(session, user_id)


def read_product(session, tenant_id, external_id, *, lock=False):
    products = ProductBatchRepository(session, tenant_id).products
    query = select(products.c.id, products.c.title, products.c.description_md, products.c.updated_at,
                   products.c.attributes, products.c.seller_attribute_overrides, products.c.attribute_import_snapshot,
                   products.c.images, products.c.gallery_alts).where(
        products.c.tenant_id == tenant_id, products.c.external_id == external_id,
    )
    product = session.execute(query.with_for_update() if lock else query).mappings().one_or_none()
    if product is None:
        raise seller_error(404, "seller_product_not_found")
    return products, product


def product_version(product):
    return fingerprint({**product, "updated_at": str(product["updated_at"])})


def eligible_photos(product, tenant_id):
    choices = {}
    for photo_id, url in gallery_sources(product["images"]).items():
        try:
            key = managed_media_key(url)
        except ValueError:
            continue
        if (key and catalog_media_kind(url) == "image" and owns_media_key(key, tenant_id)
                and PurePosixPath(key).suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}):
            choices[photo_id] = key
    return choices


def photo_bytes(product, tenant_id, photo_id) -> bytes:
    key = eligible_photos(product, tenant_id).get(photo_id)
    if key is None:
        raise seller_error(422, "catalog_ai_photo_unavailable")
    try:
        return get_media_client().read_object(key, MAX_PHOTO, tenant_id=tenant_id)
    except (ValueError, FileNotFoundError):
        raise seller_error(422, "catalog_ai_photo_unavailable") from None
    except OSError:
        raise seller_error(503, "catalog_ai_storage_unavailable") from None


def draft_photo(raw: bytes) -> bytes:
    try:
        photo = prepare_product_photo(UploadFile(BytesIO(raw)))
    except HTTPException:
        raise seller_error(422, "catalog_ai_photo_unavailable") from None
    # The provider normalizes its visual input again before any transmission.
    if len(photo) > MAX_PHOTO:
        raise seller_error(422, "catalog_ai_photo_unavailable")
    return photo


def source_context(product):
    specs = catalog_specifications(catalog_attributes(product["attributes"]))
    result = []
    seen = set()
    for name, value in specs.items():
        name = name[:80].strip()
        shown = ", ".join(str(item) for item in value) if isinstance(value, list) else str(value)
        shown = shown[:500].strip()
        if name and shown and name.casefold() not in seen and not INVALID_TEXT.search(name + shown):
            result.append({"name": name, "value": shown})
            seen.add(name.casefold())
        if len(result) == 20:
            break
    return {"name": product["title"], "description": (product["description_md"] or "")[:20000],
            "specifications": result}


def configured_actions(session, tenant_id):
    if not saas_legal.model_calls_allowed():
        return []
    plan, _ = hosting.hosting_plan(session, tenant_id, datetime.now(timezone.utc))
    if not hosting.ai_token_limit(plan, tenant_id):
        return []
    actions = provider.available_actions()
    if integration_access_mode() == "saas" and plan == hosting.HostingPlan.FREE:
        return [action for action in actions if action != "generate"]
    return actions


@router.get("", response_model=AssistantState, operation_id="getSellerCatalogAssistant")
def status(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId):
    with session_scope(tenant_id=tenant_id) as session:
        access(session, tenant_id, user_id)
        _, product = read_product(session, tenant_id, external_id)
        actions = configured_actions(session, tenant_id)
        return AssistantState(version=product_version(product), enabled=bool(actions), actions=actions,
                              photo_ids=list(eligible_photos(product, tenant_id)),
                              reservations={action: str(provider.reservation_tokens(action)) for action in actions})


def draft_record(session, tenant_id, draft_id, *, lock=False):
    query = """
        SELECT *, expires_at <= clock_timestamp() AS expired, recover_after <= clock_timestamp() AS retry_ready
        FROM catalog_ai_drafts WHERE tenant_id = :tenant AND id = :id
    """
    if lock:
        query += " FOR UPDATE"
    return session.execute(text(query), {"tenant": tenant_id, "id": draft_id}).mappings().one_or_none()


def draft_response(row):
    image = row["image"]
    values = DraftText.model_validate(row["result"])
    return DraftResponse(draft_id=row["id"], external_id=row["external_id"], version=row["product_version"],
                         action=row["action"], photo_id=row["photo_id"],
                         image_base64=b64encode(image).decode("ascii") if image is not None else None,
                         **values.model_dump())


def provider_error(code):
    safe = code if code in PROVIDER_ERRORS else "catalog_ai_provider_unavailable"
    return seller_error(PROVIDER_ERRORS[safe], safe)


def begin_draft(tenant_id, user_id, data):
    draft_id = uuid5(NAMESPACE_URL, f"1sell:catalog-ai:{tenant_id}:{user_id}:{data.request_id}")
    request_hash = fingerprint(data.model_dump(mode="json"))
    effective_fields = data.fields or DEFAULT_FIELDS.get(data.action, [])
    with session_scope(tenant_id=tenant_id) as session:
        hosting.lock_hosting(session, tenant_id)
        access(session, tenant_id, user_id, write=True)
        old = draft_record(session, tenant_id, draft_id, lock=True)
        if old is not None:
            if old["request_hash"] != request_hash:
                raise seller_error(409, "catalog_ai_request_conflict")
            if old["expired"]:
                raise seller_error(409, "catalog_ai_draft_expired")
            if old["state"] == "ready":
                _, product = read_product(session, tenant_id, old["external_id"])
                if product["id"] != old["product_id"]:
                    raise seller_error(409, "catalog_ai_version_changed")
                return draft_response(old)
            if old["state"] == "failed":
                raise provider_error(old["error_code"])
            if data.action == "generate" and old["retry_ready"]:
                if not saas_legal.model_calls_allowed():
                    raise provider_error("catalog_ai_disabled")
                _, product = read_product(session, tenant_id, old["external_id"])
                if product["id"] != old["product_id"]:
                    raise seller_error(409, "catalog_ai_version_changed")
                session.execute(text("""
                    UPDATE catalog_ai_drafts SET recover_after = clock_timestamp() + interval '30 seconds'
                    WHERE tenant_id = :tenant AND id = :id
                """), {"tenant": tenant_id, "id": draft_id})
                event = ai_budget.read_event(session, tenant_id, draft_id)
                return DraftWork(draft_id, effective_fields, {}, None, recovery_limit=event["reserved_tokens"])
            if old["state"] == "recoverable":
                raise provider_error(old["error_code"])
            raise seller_error(409, "catalog_ai_request_pending")
        if ai_budget.read_event(session, tenant_id, draft_id) is not None:
            raise seller_error(409, "catalog_ai_draft_expired")
        # A plan change restricts new drafts. Existing drafts and receipt recovery were handled above.
        if data.action not in configured_actions(session, tenant_id):
            raise seller_error(403, "catalog_ai_disabled")
        _, product = read_product(session, tenant_id, data.external_id, lock=True)
        if product_version(product) != data.expected_version:
            raise seller_error(409, "catalog_ai_version_changed")
        raw = photo_bytes(product, tenant_id, data.photo_id) if data.photo_id else None
        photo = draft_photo(raw) if raw is not None else None
        hold = ai_budget.ReservationRequest(event_id=draft_id, max_tokens=provider.reservation_tokens(data.action))
        credit_price = None if provider.uses_local_vision(data.action) else assistant_model.configured_credit_price()
        try:
            ai_budget.reserve_budget_in_session(
                session, tenant_id, hold, gitsell_microrubles_per_credit=credit_price,
            )
        except HTTPException as error:
            if error.status_code != 429:
                raise
            raise seller_error(429, "ai_token_limit_reached") from None
        session.execute(text("""
            INSERT INTO catalog_ai_drafts
                (tenant_id, id, author_id, external_id, product_id, product_version, request_hash, action, photo_id, photo_hash)
            VALUES (:tenant, :id, :author, :external, :product, :version, :hash, :action, :photo_id, :photo_hash)
        """), {"tenant": tenant_id, "id": draft_id, "author": user_id, "external": data.external_id,
                 "product": product["id"], "version": data.expected_version, "hash": request_hash, "action": data.action,
                 "photo_id": data.photo_id, "photo_hash": sha256(raw).hexdigest() if raw is not None else None})
        return DraftWork(draft_id, effective_fields, source_context(product), photo)


def result_payload(action, fields, result):
    description = result.description if "description" in fields else None
    alt = result.alt if "alt" in fields or action == "edit" else None
    specs = result.specifications if "specifications" in fields else []
    payload = {
        "description": clean_text(description) if description is not None else None,
        "specifications": [Specification.model_validate(item).model_dump() for item in specs],
        "alt": clean_text(alt) if alt is not None else None,
        "tokens": str(result.tokens),
    }
    image = result.image
    if (image is not None) != (action in {"generate", "edit"}):
        raise ValueError("Unexpected catalog image result")
    if image is not None:
        if len(image) > MAX_PHOTO:
            raise ValueError("Catalog image result exceeds the size limit")
        with Image.open(BytesIO(image), formats=["WEBP"]) as decoded:
            if (max(decoded.size) > 1600 or getattr(decoded, "is_animated", False)
                    or {"exif", "xmp", "icc_profile"} & decoded.info.keys()):
                raise ValueError("Invalid catalog image result")
            decoded.load()
    return {**DraftText.model_validate(payload).model_dump(), "fields": fields}, image


def finish_draft(tenant_id, user_id, work, action, outcome):
    known_tokens, credits = outcome.tokens, outcome.credits
    image = payload = error = None
    if isinstance(outcome, provider.ProviderError):
        error = outcome.code
    else:
        try:
            payload, image = result_payload(action, work.fields, outcome)
        except (ValueError, OSError, Image.DecompressionBombError):
            error = "catalog_ai_invalid_output"
    if type(known_tokens) is not int or not 0 <= known_tokens <= hosting.MAX_AI_TOKENS:
        known_tokens = None
        error = "catalog_ai_usage_unavailable" if error is None else error
    if type(credits) is not int or not 0 <= credits <= ai_budget.MAX_GITSELL_AMOUNT:
        credits = None
    error = error if error is None or error in PROVIDER_ERRORS else "catalog_ai_provider_unavailable"
    with session_scope(tenant_id=tenant_id) as session:
        hosting.lock_hosting(session, tenant_id)
        catalog_ai_drafts.set_author(session, user_id)
        current = draft_record(session, tenant_id, work.id, lock=True)
        if current is not None and current["state"] in {"ready", "failed"}:
            return
        if known_tokens is not None:
            ai_budget.settle_usage_in_session(session, tenant_id, work.id, known_tokens, gitsell_credits=credits,
                                              local_inference=outcome.local_inference)
        if current is not None and not current["expired"]:
            if error is None:
                state = "ready"
            else:
                state = "recoverable" if action == "generate" and known_tokens is None else "failed"
            session.execute(text("""
                UPDATE catalog_ai_drafts SET state = :state, error_code = :error, result = CAST(:result AS jsonb),
                    image = :image, recover_after = clock_timestamp() + interval '5 seconds'
                WHERE tenant_id = :tenant AND id = :id
            """), {"state": state, "error": error, "result": json.dumps(payload) if error is None else None,
                     "image": image if error is None else None, "tenant": tenant_id, "id": work.id})


def read_finished(tenant_id, user_id, draft_id):
    with session_scope(tenant_id=tenant_id) as session:
        access(session, tenant_id, user_id)
        row = draft_record(session, tenant_id, draft_id)
        if row is None or row["expired"]:
            raise seller_error(409, "catalog_ai_draft_expired")
        if row["state"] != "ready":
            raise provider_error(row["error_code"])
        _, product = read_product(session, tenant_id, row["external_id"])
        if product["id"] != row["product_id"]:
            raise seller_error(409, "catalog_ai_version_changed")
        return draft_response(row)


@router.post("/drafts", response_model=DraftResponse, operation_id="createSellerCatalogAiDraft")
async def create_draft(tenant_id: TenantId, user_id: SellerUser, data: DraftRequest):
    work = await run_in_threadpool(begin_draft, tenant_id, user_id, data)
    if isinstance(work, DraftResponse):
        return work
    with anyio.CancelScope(shield=True):
        try:
            if work.recovery_limit is not None:
                outcome = await provider.recover_generation(work.id, work.recovery_limit)
            else:
                outcome = await provider.request_draft(action=data.action, instruction=data.instruction, context=work.context,
                                                       fields=work.fields, photo=work.photo, event_id=work.id)
        except provider.ProviderError as error:
            outcome = error
        except Exception as error:
            logger.warning("Catalog draft provider failed", extra={"action": data.action, "error_type": type(error).__name__})
            outcome = provider.ProviderError("catalog_ai_provider_unavailable", None, None)
        await run_in_threadpool(finish_draft, tenant_id, user_id, work, data.action, outcome)
    return await run_in_threadpool(read_finished, tenant_id, user_id, work.id)


def edited_specifications(product, specs):
    attributes = catalog_attributes(product["attributes"]).copy()
    overrides = product["seller_attribute_overrides"].copy()
    known = {name.casefold(): name for name in attributes}
    for entry in specs:
        name = known.get(entry.name.casefold(), entry.name)
        attributes[name] = edited_attribute(attributes.get(name), entry.value)
        overrides[name] = attributes[name]
    return attributes, overrides


@router.post("/drafts/{draft_id}/apply", response_model=Applied, operation_id="applySellerCatalogAiDraft")
def apply_draft(tenant_id: TenantId, user_id: SellerUser, draft_id: UUID, change: SelectedEdits):
    apply_hash = fingerprint(change.model_dump(mode="json", exclude_unset=True))
    selected = change.model_fields_set & {"description", "specifications", "alt"}
    with session_scope(tenant_id=tenant_id) as session:
        access(session, tenant_id, user_id, write=True)
        draft = draft_record(session, tenant_id, draft_id, lock=True)
        if draft is None or draft["expired"] or draft["state"] != "ready":
            raise seller_error(404, "catalog_ai_draft_not_found")
        products, product = read_product(session, tenant_id, draft["external_id"], lock=True)
        if product["id"] != draft["product_id"]:
            raise seller_error(409, "catalog_ai_version_changed")
        if draft["apply_hash"] is not None:
            if draft["apply_hash"] != apply_hash:
                raise seller_error(409, "catalog_ai_apply_conflict")
            return Applied()
        if change.expected_version != draft["product_version"] or change.expected_version != product_version(product):
            raise seller_error(409, "catalog_ai_version_changed")
        allowed = set(draft["result"]["fields"])
        if change.add_image and draft["image"] is not None:
            allowed.add("alt")
        if selected - allowed or (change.add_image and draft["image"] is None):
            raise seller_error(422, "catalog_ai_invalid_input")
        if draft["photo_id"] is not None:
            source = photo_bytes(product, tenant_id, draft["photo_id"])
            if sha256(source).hexdigest() != draft["photo_hash"]:
                raise seller_error(409, "catalog_ai_version_changed")
        patch = {}
        if "description" in selected:
            patch["description_md"] = change.description or None
        if change.specifications:
            patch["attributes"], patch["seller_attribute_overrides"] = edited_specifications(product, change.specifications)
        target_photo = draft["photo_id"]
        if change.add_image:
            folder = catalog_photo_folder(tenant_id, "products", product["id"]) + "gallery/"
            url = store_catalog_media(session, tenant_id, folder, bytes(draft["image"]), ".webp", "image/webp", "photo")
            patch["images"] = append_gallery_item(product["images"], url)
            target_photo = catalog_photo_id(url)
        if "alt" in selected:
            alts = catalog_attributes(product["gallery_alts"])
            current_ids = {catalog_photo_id(url) for url in catalog_media_urls(patch.get("images", product["images"]))}
            patch["gallery_alts"] = {key: value for key, value in alts.items() if key in current_ids and key != target_photo}
            if change.alt:
                patch["gallery_alts"][target_photo] = change.alt
        if patch:
            session.execute(products.update().where(products.c.id == product["id"], products.c.tenant_id == tenant_id)
                            .values(**patch, updated_at=func.clock_timestamp()))
        session.execute(text("""
            UPDATE catalog_ai_drafts SET apply_hash = :hash WHERE tenant_id = :tenant AND id = :id
        """), {"hash": apply_hash, "tenant": tenant_id, "id": draft_id})
    return Applied()
