"""Tenant-scoped operations for the seller cabinet."""

import json
import re
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, File, Form, Query, Request, Response, UploadFile
from PIL import Image, ImageOps
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, StrictBool, StrictInt, StringConstraints, model_validator
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy import and_, func, select, text

from ..catalog_attributes import catalog_attributes, display_attribute, edited_attribute
from ..catalog_media import VIDEO_LIMIT, catalog_media_kind, catalog_media_urls, catalog_photo_id, validate_clip
from ..db import session_scope
from ..media_client import get_media_client
from ..media_config import media_config
from ..media_scope import lock_media_store, media_prefix, media_public_url, owns_media_key
from ..mw.auth import SELLER_PREFIX
from ..mw.tenant import integration_access_mode, managed_storefront_hostname, on_prem_checkout_enabled, verified_domains
from ..payments.checkout_config import resolve_checkout_payment, storefront_payment_status
from ..payments.schemas import RefundSummary
from ..repositories.agent_stock import AgentStockRepository, WAREHOUSE, is_on_prem_checkout_hold
from ..repositories.connector_jobs import MARKETPLACE_CHANNELS, ConnectorJobsRepository
from ..repositories.offer_batch import OfferBatchRepository
from ..repositories.payment_discrepancies import DiscrepancyState, PaymentDiscrepancies, list_discrepancies
from ..repositories.payments import get_refund_summary
from ..repositories.products_batch import ProductBatchRepository
from ..services import ai_packs, hosting, paid_legal, saas_legal, seller_sync
from ..services import on_prem_manual_payment as manual
from ..services import checkout_adapter_flow as checkout_flow, checkout_adapters as checkout_wire
from ..services import checkout_logistics
from ..services.checkout_legacy_ports import legacy_port
from ..services.checkout_provider_schemas import HISTORICAL_CARRIER, HISTORICAL_PAYMENT
from ..services.checkout_shipping import ProviderStatus, carrier_configuration
from ..services.markdown import seller_markdown_renderer
from ..services.unf_stock_reconciliation import StockReconciliationError
from ..services.order_channels import BUILTIN_ORDER_CHANNELS, allowed_order_read_channels
from ..services.seller_memberships import (
    MANUAL_PAYMENT_CONFIRM,
    ROLE_OPERATIONS,
    lock_active_shop,
    manual_payment_capabilities,
    require_membership,
    seller_error,
)
from ..utils.slug import create_canonical_attribute
from .offers_batch import OfferModel
from .prices_batch import PriceModel
from .sale_terms import SaleTermsRepository, ShopSaleSettings, Version, configured_sale_settings
from .seller_memberships import SellerUser, TenantId
from .stocks_batch import StockModel

router = APIRouter(prefix=f"{SELLER_PREFIX}/shops", tags=["seller"])
Page = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
OrderChannel = Annotated[str, Query(min_length=1, max_length=32)]
OrderId = Annotated[str, Query(min_length=1, max_length=64)]
CatalogQuery = Annotated[str, Query(max_length=128)]
CatalogCategoryFilter = Annotated[str, Query(max_length=517, pattern=r"^(?:none|tree:.+|text:.+)?$")]
CatalogPriceFilter = Annotated[Decimal, Query(ge=0, max_digits=12, decimal_places=2)]
ExternalId = Annotated[str, Query(min_length=1, max_length=128)]
OfferId = Annotated[str, Query(min_length=1, max_length=64)]
PRODUCT_PHOTO_LIMIT = 900 * 1024
VARIANT_AXES = {"color": "цвет", "size": "размер"}
VARIANT_AXIS_KEYS = {*VARIANT_AXES, *VARIANT_AXES.values()}
VARIANT_AXIS_ALIASES = {alias: name for name, alias in VARIANT_AXES.items()}


@contextmanager
def seller_session(tenant_id, user_id, operation, *, write=False, lock_hosting=False, owner_only=False):
    with session_scope(tenant_id=tenant_id) as session:
        if lock_hosting:
            # Checkout also takes the hosting lock before locking inventory.
            hosting.lock_hosting(session, tenant_id)
        if write:
            lock_active_shop(session, tenant_id)
        membership = require_membership(session, tenant_id, user_id, operation)
        if owner_only and membership["role"] != "owner":
            raise seller_error(403, "seller_operation_forbidden")
        if write and operation in {"catalog.write", "appearance.write", "appearance.publish"}:
            saas_legal.require_unrestricted_store(tenant_id)
        yield session


class CatalogVariantTerms(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    stock: int = Field(ge=0, le=999_999_999, strict=True)


class StorefrontOfferEdit(CatalogVariantTerms):
    sku: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


class ProductEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    offer: StorefrontOfferEdit | None = None


class SellerCatalogProduct(BaseModel):
    id: str
    external_id: str
    title: str
    category_title: str | None
    primary_category_path: str | None
    min_price: Decimal | None


class SellerCatalogCategory(BaseModel):
    value: str
    title: str
    path: str | None


@router.get("/{tenant_id}/catalog")
def catalog(tenant_id: TenantId, user_id: SellerUser, limit: Page = 50, offset: Offset = 0, q: CatalogQuery = "",
            category: CatalogCategoryFilter = "", min_price: CatalogPriceFilter | None = None,
            max_price: CatalogPriceFilter | None = None) -> list[SellerCatalogProduct]:
    with seller_session(tenant_id, user_id, "catalog.read") as session:
        if min_price is not None and max_price is not None and min_price > max_price:
            raise seller_error(422, "seller_catalog_price_range_invalid")
        rows = session.execute(text("""
            SELECT p.id, p.external_id, p.title,
                   coalesce(c.title, nullif(btrim(p.category), '')) AS category_title,
                   c.path AS primary_category_path, price.min_price
            FROM products p
            LEFT JOIN categories c ON c.id = p.category_id
            LEFT JOIN LATERAL (
                SELECT min(pr.amount) AS min_price
                FROM offers o JOIN prices pr ON pr.offer_id = o.id
                WHERE o.product_id = p.id AND pr.price_type = 'regular' AND pr.currency = 'RUB'
            ) price ON true
            WHERE p.tenant_id = :tenant AND (
                :q = '' OR strpos(lower(p.title), lower(:q)) > 0 OR strpos(lower(p.external_id), lower(:q)) > 0
                OR EXISTS (SELECT 1 FROM offers o WHERE o.product_id = p.id AND strpos(lower(o.sku), lower(:q)) > 0)
            )
            AND (
                :category = ''
                OR (:category = 'none' AND p.category_id IS NULL AND nullif(btrim(p.category), '') IS NULL)
                OR (p.category_id IS NULL AND :category = 'text:' || btrim(p.category))
                OR EXISTS (
                    SELECT 1 FROM categories root
                    WHERE root.id = :category_id
                      AND (c.id = root.id OR starts_with(c.path, rtrim(root.path, '/') || '/'))
                )
            )
            AND (CAST(:min_price AS numeric) IS NULL OR price.min_price >= :min_price)
            AND (CAST(:max_price AS numeric) IS NULL OR price.min_price <= :max_price)
            ORDER BY p.external_id, p.id LIMIT :limit OFFSET :offset
        """), {
            "tenant": tenant_id, "limit": limit, "offset": offset, "q": q.strip(), "category": category,
            "category_id": category.removeprefix("tree:") if category.startswith("tree:") else None,
            "min_price": min_price, "max_price": max_price,
        }).mappings().all()
        return [dict(row) for row in rows]


@router.get("/{tenant_id}/catalog/categories")
def catalog_categories(tenant_id: TenantId, user_id: SellerUser) -> list[SellerCatalogCategory]:
    with seller_session(tenant_id, user_id, "catalog.read") as session:
        rows = session.execute(text("""
            WITH assigned AS (
                SELECT DISTINCT p.category_id, nullif(btrim(p.category), '') AS imported,
                                c.path
                FROM products p LEFT JOIN categories c ON c.id = p.category_id
                WHERE p.tenant_id = :tenant
            )
            SELECT 'tree:' || c.id AS value, c.title, c.path
            FROM categories c
            WHERE EXISTS (
                SELECT 1 FROM assigned a
                WHERE a.category_id = c.id OR starts_with(a.path, rtrim(c.path, '/') || '/')
            )
            UNION ALL
            SELECT DISTINCT 'text:' || imported, imported, NULL
            FROM assigned WHERE category_id IS NULL AND length(imported) <= 512
            ORDER BY title, value
        """), {"tenant": tenant_id}).mappings().all()
        return [dict(row) for row in rows]


def save_variant_terms(repository, offer_id, offer):
    repository.upsert_price(PriceModel(offer_id=offer_id, price_type="regular", amount=offer.price, currency="RUB"))
    try:
        repository.upsert_stock(StockModel(offer_id=offer_id, warehouse_id=WAREHOUSE, qty=offer.stock))
    except StockReconciliationError as error:
        raise seller_error(409, str(error)) from None


def save_storefront_offer(session, tenant_id, product_id, offer):
    repository = OfferBatchRepository(session, tenant_id, "seller:catalog")
    try:
        offer_id = repository.upsert_offer(OfferModel(product_id=product_id, sku=offer.sku))
    except hosting.HostingSkuLimitReached as exc:
        raise seller_error(409, "hosting_sku_limit_reached") from exc
    save_variant_terms(repository, offer_id, offer)


@router.put("/{tenant_id}/catalog")
def save_product(tenant_id: TenantId, user_id: SellerUser, product: ProductEdit):
    offer = product.offer
    with seller_session(tenant_id, user_id, "catalog.write", write=True, lock_hosting=offer is not None) as session:
        product_id = ProductBatchRepository(session, tenant_id).upsert(
            product.external_id, None, {"title": product.title, "updated_at": datetime.now(timezone.utc)},
        )
        if offer is not None:
            save_storefront_offer(session, tenant_id, product_id, offer)
    return product.model_dump(mode="json", exclude_none=True)


PhotoId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class CatalogGalleryItem(BaseModel):
    id: PhotoId
    preview_url: str | None
    kind: Literal["image", "video"]
    alt: str | None = Field(default=None, exclude_if=lambda value: value is None)


class CatalogGallery(BaseModel):
    version: PhotoId
    photos: list[CatalogGalleryItem]
    items: list[CatalogGalleryItem]


class CatalogGalleryEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: PhotoId
    photo_ids: list[PhotoId] | None = None
    media_ids: list[PhotoId] | None = None


SpecificationName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
SpecificationText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
SpecificationNumber = Annotated[FiniteFloat, Field(strict=True)]
SpecificationScalar = SpecificationText | StrictBool | StrictInt | SpecificationNumber
SpecificationValue = SpecificationScalar | Annotated[list[SpecificationScalar], Field(min_length=1, max_length=30)]
DisplayScalar = str | bool | int | float
DisplayValue = DisplayScalar | list[DisplayScalar] | None


class ManualSpecification(BaseModel):
    value: DisplayValue
    removed: bool
    import_state: Literal["unavailable", "missing", "available"]
    imported_value: DisplayValue


class CatalogSpecifications(BaseModel):
    version: PhotoId
    values: dict[str, DisplayValue]
    manual: dict[str, ManualSpecification]


class CatalogSpecificationEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: PhotoId
    operation: Literal["add", "edit", "remove", "restore"]
    name: SpecificationName
    value: SpecificationValue | None = None

    @model_validator(mode="after")
    def validate_change(self):
        if any(ord(character) < 32 for character in self.name):
            raise ValueError("Invalid specification name")
        if (self.operation in {"remove", "restore"}) != (self.value is None):
            raise ValueError("A value is required when adding or editing a specification")
        return self


class CatalogVariant(BaseModel):
    id: str
    sku: str
    attributes: dict
    specifications: CatalogSpecifications
    price: Decimal | None
    currency: str | None
    stock: Decimal | None
    available: Decimal
    color: str | None
    size: str | None
    photo_url: str | None
    gallery: CatalogGallery

    logistics: checkout_logistics.Metrics | None = None


class CatalogProductDetail(BaseModel):
    external_id: str
    title: str
    description_md: str | None
    description_html: str | None = None
    specifications: CatalogSpecifications
    gallery: CatalogGallery
    variants: list[CatalogVariant]
    next_offset: int | None


def parse_catalog_json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


def preview_catalog_photo(url, tenant_id):
    if url.startswith("/media/"):
        key = url.removeprefix("/media/")
        if not owns_media_key(key, tenant_id):
            return None
        try:
            return media_public_url(key, tenant_id)
        except ValueError:
            return None
    try:
        target = urlsplit(url)
    except ValueError:
        return None
    if target.scheme in {"http", "https"} and target.hostname and target.username is None:
        return url
    return None


def gallery_sources(images):
    return {catalog_photo_id(url): url for url in catalog_media_urls(images)}


def gallery_version(sources):
    return sha256("".join(sources).encode()).hexdigest()


def catalog_gallery(images, tenant_id, alts=None):
    sources = gallery_sources(images)
    alts = catalog_attributes(alts)
    items = []
    for item_id, url in sources.items():
        kind = catalog_media_kind(url)
        preview = preview_catalog_photo(url, tenant_id)
        alt = alts.get(item_id) if kind == "image" and preview is not None else None
        items.append(CatalogGalleryItem(id=item_id, preview_url=preview, kind=kind, alt=alt))
    return CatalogGallery(
        version=gallery_version(sources), photos=[item for item in items if item.kind == "image"], items=items,
    )


def variant_axis_label(attributes, name):
    value = attributes.get(name, attributes.get(VARIANT_AXES[name]))
    if isinstance(value, dict):
        value = value.get("value_label_ru") or value.get("value_slug")
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def specification_keys(name, variant):
    return (name, VARIANT_AXES[name]) if variant and name in VARIANT_AXES else (name,)


def seller_specifications(attributes, overrides, snapshot, *, variant=False):
    editable = {name: value for name, value in attributes.items() if not variant or name not in VARIANT_AXIS_KEYS}
    manual = {}
    version_sources = {}
    for name in {VARIANT_AXIS_ALIASES.get(key, key) if variant else key for key in overrides}:
        keys = specification_keys(name, variant)
        current = {key: attributes[key] for key in keys if key in attributes}
        imported = None if snapshot is None else {key: snapshot[key] for key in keys if key in snapshot}
        state = "unavailable" if imported is None else ("available" if imported else "missing")
        manual[name] = ManualSpecification(
            value=display_attribute(next(iter(current.values()), None)),
            removed=not current,
            import_state=state,
            imported_value=display_attribute(next(iter(imported.values()), None)) if imported else None,
        )
        version_sources[name] = [current, imported]
    encoded = json.dumps([editable, version_sources], sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return CatalogSpecifications(
        version=sha256(encoded).hexdigest(),
        values={name: display_attribute(value) for name, value in editable.items()},
        manual=manual,
    )


@router.get("/{tenant_id}/catalog/detail", response_model_exclude_unset=True)
def catalog_detail(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId, limit: Page = 25,
                   offset: Offset = 0) -> CatalogProductDetail:
    with seller_session(tenant_id, user_id, "catalog.read") as session:
        repository = OfferBatchRepository(session, tenant_id, "seller:catalog")
        products, offers, prices, stocks = (repository.table(name) for name in ("products", "offers", "prices", "stocks"))
        shop_product = (products.c.tenant_id == tenant_id, products.c.external_id == external_id)
        product = session.execute(
            select(products.c.external_id, products.c.title, products.c.description_md, products.c.images,
                   products.c.attributes, products.c.seller_attribute_overrides, products.c.attribute_import_snapshot,
                   products.c.gallery_alts)
            .where(*shop_product),
        ).mappings().one_or_none()
        if product is None:
            raise seller_error(404, "seller_product_not_found")
        variants = session.execute(
            select(offers.c.id, offers.c.sku, offers.c.attributes, offers.c.images, offers.c.weight, offers.c.dimensions,
                   offers.c.seller_attribute_overrides, offers.c.attribute_import_snapshot,
                   prices.c.amount.label("price"), prices.c.currency, stocks.c.qty.label("stock"),
                   func.greatest(AgentStockRepository.available_quantity(), 0).label("available"))
            .select_from(offers.join(products, offers.c.product_id == products.c.id))
            .outerjoin(prices, and_(prices.c.offer_id == offers.c.id, prices.c.price_type == "regular"))
            .outerjoin(stocks, and_(stocks.c.offer_id == offers.c.id, stocks.c.warehouse_id == WAREHOUSE))
            .where(*shop_product)
            .order_by(offers.c.sku, offers.c.id).limit(limit + 1).offset(offset),
        ).mappings().all()
        items = []
        for row in variants[:limit]:
            data = dict(row)
            attributes = data["attributes"] = catalog_attributes(row["attributes"])
            gallery = catalog_gallery(data.pop("images"), tenant_id)
            specifications = seller_specifications(
                attributes, data.pop("seller_attribute_overrides"), data.pop("attribute_import_snapshot"), variant=True,
            )
            data.pop("weight")
            data.pop("dimensions")
            if checkout_wire.enabled():
                data["logistics"] = checkout_logistics.metrics_or_none(row)
            items.append(CatalogVariant(
                **data, specifications=specifications,
                color=variant_axis_label(attributes, "color"), size=variant_axis_label(attributes, "size"),
                photo_url=next((photo.preview_url for photo in gallery.photos if photo.preview_url is not None), None),
                gallery=gallery,
            ))
    product_details = dict(product)
    gallery = catalog_gallery(product_details.pop("images"), tenant_id, product_details.pop("gallery_alts"))
    specifications = seller_specifications(
        catalog_attributes(product_details.pop("attributes")), product_details.pop("seller_attribute_overrides"),
        product_details.pop("attribute_import_snapshot"),
    )
    return CatalogProductDetail(
        **product_details, gallery=gallery, specifications=specifications, variants=items,
        description_html=seller_markdown_renderer.render_product_description(product_details["description_md"]),
        next_offset=offset + limit if len(variants) > limit else None,
    )


@router.put("/{tenant_id}/catalog/variant")
def save_catalog_variant(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                         offer: StorefrontOfferEdit) -> StorefrontOfferEdit:
    with seller_session(tenant_id, user_id, "catalog.write", write=True, lock_hosting=True) as session:
        product_id = session.scalar(text("""
            SELECT id FROM products WHERE tenant_id = :tenant AND external_id = :external_id FOR UPDATE
        """), {"tenant": tenant_id, "external_id": external_id})
        if product_id is None:
            raise seller_error(404, "seller_product_not_found")
        save_storefront_offer(session, tenant_id, product_id, offer)
    return offer


@router.patch("/{tenant_id}/catalog/variant")
def update_catalog_variant(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                           offer_id: OfferId,
                           offer: CatalogVariantTerms) -> CatalogVariantTerms:
    with seller_session(tenant_id, user_id, "catalog.write", write=True, lock_hosting=True) as session:
        scoped_id = session.scalar(text("""
            SELECT o.id FROM offers o JOIN products p ON p.id = o.product_id
            WHERE p.tenant_id = :tenant AND p.external_id = :external_id AND o.id = :offer_id
            FOR KEY SHARE OF o
        """), {"tenant": tenant_id, "external_id": external_id, "offer_id": offer_id})
        if scoped_id is None:
            raise seller_error(404, "seller_variant_not_found")
        save_variant_terms(OfferBatchRepository(session, tenant_id, "seller:catalog"), scoped_id, offer)
    return offer


VariantAxis = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class CatalogVariantAttributes(BaseModel):
    model_config = ConfigDict(extra="forbid")

    color: VariantAxis | None = None
    size: VariantAxis | None = None


def lock_catalog_variant(session, tenant_id, external_id, offer_id):
    variant = session.execute(text("""
        SELECT o.id, o.attributes, o.images, o.seller_attribute_overrides, o.attribute_import_snapshot
        FROM offers o JOIN products p ON p.id = o.product_id
        WHERE p.tenant_id = :tenant AND p.external_id = :external_id AND o.id = :offer_id
        FOR NO KEY UPDATE OF o
    """), {"tenant": tenant_id, "external_id": external_id, "offer_id": offer_id}).one_or_none()
    if variant is None:
        raise seller_error(404, "seller_variant_not_found")
    return variant


def change_specification(previous, change, *, variant=False):
    name = change.name
    attributes = catalog_attributes(previous.attributes)
    overrides = previous.seller_attribute_overrides.copy()
    snapshot = previous.attribute_import_snapshot
    current = seller_specifications(attributes, overrides, snapshot, variant=variant)
    if current.version != change.expected_version:
        raise seller_error(409, "seller_specifications_changed")
    if change.operation == "restore":
        if name not in current.manual:
            raise seller_error(404, "seller_specification_override_not_found")
        if snapshot is None:
            raise seller_error(422, "seller_specification_import_unavailable")
        for key in specification_keys(name, variant):
            overrides.pop(key, None)
            if key in snapshot:
                attributes[key] = snapshot[key]
            else:
                attributes.pop(key, None)
        return attributes, overrides
    if variant and name in VARIANT_AXIS_KEYS:
        raise seller_error(422, "seller_specification_reserved")
    if change.operation == "add":
        if any(existing.casefold() == name.casefold() for existing in attributes):
            raise seller_error(422, "seller_specification_exists")
        if variant and name.casefold() in VARIANT_AXIS_KEYS:
            raise seller_error(422, "seller_specification_reserved")
    elif name not in current.values:
        raise seller_error(404, "seller_specification_not_found")
    if change.operation == "remove":
        del attributes[name]
    else:
        attributes[name] = edited_attribute(attributes.get(name), change.value)
    overrides[name] = attributes.get(name)
    return attributes, overrides


@router.patch("/{tenant_id}/catalog/specifications")
def edit_product_specifications(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                                change: CatalogSpecificationEdit) -> CatalogSpecifications:
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        products = ProductBatchRepository(session, tenant_id).products
        product = lock_catalog_product(session, products, tenant_id, external_id)
        updated, overrides = change_specification(product, change)
        session.execute(products.update().where(
            products.c.tenant_id == tenant_id, products.c.id == product.id,
        ).values(attributes=updated, seller_attribute_overrides=overrides, updated_at=func.clock_timestamp()))
    return seller_specifications(updated, overrides, product.attribute_import_snapshot)


@router.patch("/{tenant_id}/catalog/variant/specifications")
def edit_variant_specifications(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                                offer_id: OfferId, change: CatalogSpecificationEdit) -> CatalogSpecifications:
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        variant = lock_catalog_variant(session, tenant_id, external_id, offer_id)
        updated, overrides = change_specification(variant, change, variant=True)
        save_variant_attributes(session, variant.id, updated, overrides)
    return seller_specifications(updated, overrides, variant.attribute_import_snapshot, variant=True)


def save_variant_attributes(session, variant_id, attributes, overrides):
    session.execute(text("""
        UPDATE offers SET attributes = CAST(:attributes AS jsonb),
            seller_attribute_overrides = CAST(:overrides AS jsonb), updated_at = clock_timestamp()
        WHERE id = :id
    """), {"id": variant_id, "attributes": json.dumps(attributes), "overrides": json.dumps(overrides)})


@router.patch("/{tenant_id}/catalog/variant/attributes")
def edit_variant_attributes(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                            offer_id: OfferId, change: CatalogVariantAttributes) -> CatalogVariantAttributes:
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        variant = lock_catalog_variant(session, tenant_id, external_id, offer_id)
        previous = catalog_attributes(variant.attributes)
        attributes = previous.copy()
        existing_overrides = catalog_attributes(variant.seller_attribute_overrides)
        overrides = existing_overrides.copy()
        for name, value in change.model_dump(exclude_unset=True).items():
            if value is not None and value == variant_axis_label(attributes, name):
                continue
            alias = VARIANT_AXES[name]
            attributes.pop(alias, None)
            overrides[alias] = None
            if value is None:
                attributes.pop(name, None)
                overrides[name] = None
            else:
                canonical = create_canonical_attribute(value)
                if not canonical["value_slug"]:
                    raise seller_error(422, "seller_variant_attribute_invalid")
                attributes[name] = canonical
                overrides[name] = canonical
        if attributes != previous or overrides != existing_overrides:
            save_variant_attributes(session, variant.id, attributes, overrides)
    return change


def prepare_product_photo(file: UploadFile) -> bytes:
    limit = min(PRODUCT_PHOTO_LIMIT, media_config.max_file_size)
    data = file.file.read(limit + 1)
    if len(data) > limit:
        raise seller_error(413, "seller_product_photo_too_large")
    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as source:
            if source.width * source.height > 20_000_000 or getattr(source, "is_animated", False):
                raise ValueError("Unsupported photo dimensions or frames")
            photo = ImageOps.exif_transpose(source)
            photo.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            transparent = "A" in photo.getbands() or "transparency" in photo.info
            photo = photo.convert("RGBA" if transparent else "RGB")
            output = BytesIO()
            photo.save(output, format="WEBP", quality=85)
            return output.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise seller_error(422, "seller_product_photo_invalid") from exc


def store_catalog_photo(session, tenant_id, folder, photo):
    content = prepare_product_photo(photo)
    return store_catalog_media(session, tenant_id, folder, content, ".webp", "image/webp", "photo")


def store_catalog_media(session, tenant_id, folder, content, extension, mime, media_type):
    key = folder + sha256(content).hexdigest() + extension
    url_prefix = f"/media/{folder}" if integration_access_mode() == "saas" else media_public_url(folder, tenant_id)
    url = url_prefix + key.removeprefix(folder)
    lock_media_store(session, tenant_id)
    try:
        get_media_client().write_object(key, content, mime, tenant_id=tenant_id)
    except OSError as exc:
        raise seller_error(503, f"seller_product_{media_type}_storage_unavailable") from exc
    return url


def catalog_photo_folder(tenant_id, entity: Literal["products", "variants"], entity_id):
    return media_prefix(tenant_id) + f"seller-{entity}/{sha256(str(entity_id).encode()).hexdigest()}/"


def lock_catalog_product(session, products, tenant_id, external_id):
    product = session.execute(select(
        products.c.id, products.c.images, products.c.attributes, products.c.seller_attribute_overrides,
        products.c.attribute_import_snapshot, products.c.gallery_alts,
    ).where(
        products.c.tenant_id == tenant_id, products.c.external_id == external_id,
    ).with_for_update()).one_or_none()
    if product is None:
        raise seller_error(404, "seller_product_not_found")
    return product


def save_product_gallery(session, products, tenant_id, product, photos):
    kept = gallery_sources(photos)
    alts = {key: value for key, value in catalog_attributes(product.gallery_alts).items() if key in kept}
    if photos != parse_catalog_json(product.images):
        session.execute(products.update().where(
            products.c.tenant_id == tenant_id, products.c.id == product.id,
        ).values(images=photos, gallery_alts=alts, updated_at=func.clock_timestamp()))
    return alts


def replace_catalog_cover(url, images):
    parent = url.rsplit("/", 1)[0]
    return [url, *(item for item in catalog_media_urls(images) if item.rsplit("/", 1)[0] != parent)]


def append_gallery_item(images, url):
    return list(dict.fromkeys([*catalog_media_urls(images), url]))


def store_gallery_video(session, tenant_id, folder, video):
    limit = min(VIDEO_LIMIT, media_config.max_file_size)
    content = video.file.read(limit + 1)
    if len(content) > limit:
        raise seller_error(413, "seller_product_video_too_large")
    try:
        validate_clip(content)
    except ValueError as exc:
        raise seller_error(422, "seller_product_video_invalid") from exc
    except OSError as exc:
        raise seller_error(503, "seller_product_video_storage_unavailable") from exc
    return store_catalog_media(session, tenant_id, folder, content, ".mp4", "video/mp4", "video")


def gallery_edit(images, change, error_prefix):
    sources = gallery_sources(images)
    if (change.photo_ids is None) == (change.media_ids is None):
        raise seller_error(422, error_prefix + "_invalid_selection")
    photo_only = change.media_ids is None
    editable = {item_id: url for item_id, url in sources.items() if not photo_only or catalog_media_kind(url) == "image"}
    order = change.photo_ids if photo_only else change.media_ids
    if order == list(editable):
        return None
    ids = set(order)
    if len(ids) != len(order):
        raise seller_error(422, error_prefix + "_duplicate_photo")
    if change.expected_version != gallery_version(sources):
        raise seller_error(409, error_prefix + "_changed")
    if not editable.keys() >= ids:
        raise seller_error(422, error_prefix + "_unknown_photo")
    if photo_only:
        # Older clients may only reorder or remove photos. Keep video slots.
        photos = iter(editable[item_id] for item_id in order)
        return [url for item_id, previous in sources.items()
                if (url := next(photos, None) if item_id in editable else previous) is not None]
    return [sources[item_id] for item_id in order]


@router.post("/{tenant_id}/catalog/photo")
def upload_product_photo(
    tenant_id: TenantId,
    user_id: SellerUser,
    external_id: Annotated[str, Form(min_length=1, max_length=128)],
    photo: Annotated[UploadFile, File()],
):
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        products = ProductBatchRepository(session, tenant_id).products
        product = lock_catalog_product(session, products, tenant_id, external_id)
        folder = catalog_photo_folder(tenant_id, "products", product.id)
        url = store_catalog_photo(session, tenant_id, folder, photo)
        save_product_gallery(session, products, tenant_id, product, replace_catalog_cover(url, product.images))
    return {"url": url}


@router.post("/{tenant_id}/catalog/gallery/photos")
def append_product_gallery_photo(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                                 photo: Annotated[UploadFile, File()]) -> CatalogGallery:
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        products = ProductBatchRepository(session, tenant_id).products
        product = lock_catalog_product(session, products, tenant_id, external_id)
        folder = catalog_photo_folder(tenant_id, "products", product.id) + "gallery/"
        url = store_catalog_photo(session, tenant_id, folder, photo)
        photos = append_gallery_item(product.images, url)
        alts = save_product_gallery(session, products, tenant_id, product, photos)
    return catalog_gallery(photos, tenant_id, alts)


@router.post("/{tenant_id}/catalog/gallery/videos")
def append_product_gallery_video(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                                 video: Annotated[UploadFile, File()]) -> CatalogGallery:
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        products = ProductBatchRepository(session, tenant_id).products
        product = lock_catalog_product(session, products, tenant_id, external_id)
        folder = catalog_photo_folder(tenant_id, "products", product.id) + "gallery/"
        url = store_gallery_video(session, tenant_id, folder, video)
        items = append_gallery_item(product.images, url)
        alts = save_product_gallery(session, products, tenant_id, product, items)
    return catalog_gallery(items, tenant_id, alts)


@router.patch("/{tenant_id}/catalog/gallery")
def edit_product_gallery(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                         change: CatalogGalleryEdit) -> CatalogGallery:
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        products = ProductBatchRepository(session, tenant_id).products
        product = lock_catalog_product(session, products, tenant_id, external_id)
        photos = gallery_edit(product.images, change, "seller_product_gallery")
        if photos is None:
            return catalog_gallery(product.images, tenant_id, product.gallery_alts)
        lock_media_store(session, tenant_id)
        alts = save_product_gallery(session, products, tenant_id, product, photos)
    return catalog_gallery(photos, tenant_id, alts)


def save_variant_gallery(session, variant, photos):
    if photos != parse_catalog_json(variant.images):
        session.execute(text("""
            UPDATE offers SET images = CAST(:images AS jsonb), updated_at = clock_timestamp() WHERE id = :id
        """), {"id": variant.id, "images": json.dumps(photos)})


@router.post("/{tenant_id}/catalog/variant/photo")
def upload_variant_photo(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                         offer_id: OfferId, photo: Annotated[UploadFile, File()]):
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        variant = lock_catalog_variant(session, tenant_id, external_id, offer_id)
        folder = catalog_photo_folder(tenant_id, "variants", variant.id)
        url = store_catalog_photo(session, tenant_id, folder, photo)
        save_variant_gallery(session, variant, replace_catalog_cover(url, variant.images))
    return {"url": url}


@router.post("/{tenant_id}/catalog/variant/gallery/photos")
def append_variant_gallery_photo(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                                 offer_id: OfferId, photo: Annotated[UploadFile, File()]) -> CatalogGallery:
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        variant = lock_catalog_variant(session, tenant_id, external_id, offer_id)
        folder = catalog_photo_folder(tenant_id, "variants", variant.id) + "gallery/"
        url = store_catalog_photo(session, tenant_id, folder, photo)
        photos = append_gallery_item(variant.images, url)
        save_variant_gallery(session, variant, photos)
    return catalog_gallery(photos, tenant_id)


@router.post("/{tenant_id}/catalog/variant/gallery/videos")
def append_variant_gallery_video(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                                 offer_id: OfferId, video: Annotated[UploadFile, File()]) -> CatalogGallery:
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        variant = lock_catalog_variant(session, tenant_id, external_id, offer_id)
        folder = catalog_photo_folder(tenant_id, "variants", variant.id) + "gallery/"
        url = store_gallery_video(session, tenant_id, folder, video)
        items = append_gallery_item(variant.images, url)
        save_variant_gallery(session, variant, items)
    return catalog_gallery(items, tenant_id)


@router.patch("/{tenant_id}/catalog/variant/gallery")
def edit_variant_gallery(tenant_id: TenantId, user_id: SellerUser, external_id: ExternalId,
                         offer_id: OfferId, change: CatalogGalleryEdit) -> CatalogGallery:
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        variant = lock_catalog_variant(session, tenant_id, external_id, offer_id)
        photos = gallery_edit(variant.images, change, "seller_variant_gallery")
        if photos is None:
            return catalog_gallery(variant.images, tenant_id)
        lock_media_store(session, tenant_id)
        save_variant_gallery(session, variant, photos)
    return catalog_gallery(photos, tenant_id)


def saved_currency(value: str | None) -> str | None:
    return value if value and re.fullmatch(r"[A-Z]{3}", value) else None


def add_external_order_currencies(session, tenant_id, rows):
    external = [row for row in rows if row["channel"] is not None and row["channel"] not in BUILTIN_ORDER_CHANNELS]
    if not external:
        return
    records = session.execute(text("""
        SELECT o.id, COALESCE(reservation.currency, payment.currency)
        FROM orders o
        LEFT JOIN agent_stock_reservations reservation
            ON reservation.tenant_id = o.tenant_id AND reservation.order_id = o.id
        LEFT JOIN LATERAL (
            SELECT currency FROM payments WHERE tenant_id = o.tenant_id AND order_id = o.id
            ORDER BY created_at DESC, id DESC LIMIT 1
        ) payment ON true
        WHERE o.tenant_id = :tenant AND o.id = ANY(:ids)
    """), {"tenant": tenant_id, "ids": [row["id"] for row in external]})
    currencies = {order_id: currency for order_id, currency in records}
    for row in external:
        row["currency"] = saved_currency(currencies.get(row["id"]))


@router.get("/{tenant_id}/orders")
def orders(tenant_id: TenantId, user_id: SellerUser, limit: Page = 50, offset: Offset = 0,
           channel: OrderChannel | None = None):
    with seller_session(tenant_id, user_id, "orders.read") as session:
        channels = allowed_order_read_channels(tenant_id, channel)
        rows = session.execute(text("""
            SELECT o.id, o.status, o.total, o.channel, o.created_at, d.shipping
            FROM orders AS o
            LEFT JOIN order_deliveries AS d ON d.tenant_id = o.tenant_id AND d.order_id = o.id
            WHERE o.tenant_id = :tenant AND (o.channel IS NULL OR o.channel = ANY(:channels))
              AND (CAST(:channel AS text) IS NULL OR o.channel = :channel)
            ORDER BY o.created_at DESC, o.id DESC LIMIT :limit OFFSET :offset
        """), {"tenant": tenant_id, "limit": limit, "offset": offset,
               "channel": channel, "channels": channels}).mappings().all()
        orders = [dict(row) for row in rows]
        merchant_amounts = checkout_flow.merchant_delivery_money(session, tenant_id, orders)
        for order in orders:
            delivery = order["shipping"]
            amounts = merchant_amounts.get(order["id"])
            if amounts is not None:
                order_money, delivery_money = amounts
                order["currency"] = order_money["currency"]
                order["money"] = order_money
                order["shipping"] = {**delivery, "money": delivery_money}
            elif isinstance(delivery, dict) and delivery.get("method") == "carrier":
                order["shipping"] = carrier_shipping_details(delivery)
        add_external_order_currencies(session, tenant_id, orders)
        return orders


class FulfillmentUpdate(BaseModel):
    status: Literal["packed", "shipped", "delivered"]


FULFILLMENT_PREDECESSOR = {"packed": "paid", "shipped": "packed", "delivered": "shipped"}


def _offline_packing_enabled(tenant_id):
    return tenant_id == "default" and on_prem_checkout_enabled()


def _packable_offline_hold(session, stock, order_id):
    hold = stock.get(order_id)
    if not is_on_prem_checkout_hold(hold) or hold.state != "held" or _has_provider_payment(session, hold):
        return None
    snapshot = manual.snapshot_for_hold(session, hold)
    if snapshot is None or snapshot["confirmed_at"] is None:
        if hold.due or (snapshot is not None and snapshot["require_confirmation_before_packing"]):
            return None
    return hold, snapshot


def _has_provider_payment(session, hold):
    return hold.payment_id is not None or session.scalar(text("""
        SELECT EXISTS (SELECT FROM payments WHERE tenant_id=:tenant AND order_id=:id)
    """), {"tenant": hold.tenant_id, "id": hold.order_id})


@router.get("/{tenant_id}/orders/packing-eligibility", include_in_schema=False)
def offline_packing_eligibility(tenant_id: TenantId, user_id: SellerUser, order_id: OrderId):
    if not _offline_packing_enabled(tenant_id):
        raise seller_error(404, "seller_order_not_found")
    with seller_session(tenant_id, user_id, "orders.read") as session:
        require_membership(session, tenant_id, user_id, "orders.write")
        order = session.scalar(text("""
            SELECT id FROM orders WHERE tenant_id=:tenant AND id=:id AND channel='web' AND status='new'
        """), {"tenant": tenant_id, "id": order_id})
        if order is None:
            raise seller_error(404, "seller_order_not_found")
        packing = _packable_offline_hold(session, AgentStockRepository(session, tenant_id), order_id)
        if packing is None:
            raise seller_error(404, "seller_order_not_found")
        hold, snapshot = packing
        expires = None if snapshot is not None and snapshot["confirmed_at"] is not None else hold.expires_at
        return {"can_pack": True, "expires_at": expires.astimezone(timezone.utc).isoformat() if expires is not None else None}


def _require_manual_checkout(tenant_id):
    if not _offline_packing_enabled(tenant_id):
        raise seller_error(404, "manual_payment_unavailable")


@router.get("/{tenant_id}/checkout/manual-payment-settings", include_in_schema=False)
def read_manual_payment_settings(tenant_id: TenantId, user_id: SellerUser):
    _require_manual_checkout(tenant_id)
    with seller_session(tenant_id, user_id, "sale.manage", owner_only=True) as session:
        return manual.settings(session)


@router.put("/{tenant_id}/checkout/manual-payment-settings", include_in_schema=False)
def update_manual_payment_settings(tenant_id: TenantId, user_id: SellerUser, update: manual.SettingsUpdate):
    _require_manual_checkout(tenant_id)
    with seller_session(tenant_id, user_id, "sale.manage", owner_only=True, write=True) as session:
        return manual.publish_settings(session, update)


def _manual_payment_order(session, tenant_id, order_id, *, lock=False):
    lock_clause = " FOR UPDATE" if lock else ""
    order_status = session.scalar(text("""
        SELECT status FROM orders WHERE tenant_id=:tenant AND id=:id AND channel='web'
    """ + lock_clause), {"tenant": tenant_id, "id": order_id})
    if order_status is None:
        raise seller_error(404, "seller_order_not_found")
    hold = AgentStockRepository(session, tenant_id).get(order_id)
    snapshot = manual.snapshot_for_hold(session, hold)
    if snapshot is None:
        raise seller_error(404, "seller_order_not_found")
    return order_status, hold, snapshot


@router.get("/{tenant_id}/orders/{order_id}/manual-payment", include_in_schema=False)
def read_manual_payment(tenant_id: TenantId, order_id: str, user_id: SellerUser):
    _require_manual_checkout(tenant_id)
    with session_scope(tenant_id=tenant_id) as session:
        membership = require_membership(session, tenant_id, user_id, "orders.read")
        capabilities = manual_payment_capabilities(tenant_id, membership["role"])
        status, hold, snapshot = _manual_payment_order(session, tenant_id, order_id)
        return {
            "order_id": order_id, "manual_payment": manual.payment_view(snapshot, hold),
            "capabilities": capabilities,
            "can_confirm": capabilities[MANUAL_PAYMENT_CONFIRM] and manual.can_confirm(status, hold, snapshot)
            and not _has_provider_payment(session, hold),
        }


@router.post("/{tenant_id}/orders/{order_id}/manual-payment/confirm", include_in_schema=False)
def confirm_manual_payment(tenant_id: TenantId, order_id: str, user_id: SellerUser,
                           payment: manual.PaymentConfirmation, request: Request):
    _require_manual_checkout(tenant_id)
    with session_scope(tenant_id=tenant_id) as session:
        lock_active_shop(session, tenant_id)
        membership = require_membership(session, tenant_id, user_id, "orders.read")
        capabilities = manual_payment_capabilities(tenant_id, membership["role"])
        if not capabilities[MANUAL_PAYMENT_CONFIRM]:
            raise seller_error(403, "seller_operation_forbidden")
        keys = request.headers.getlist("Idempotency-Key")
        if len(keys) != 1 or re.fullmatch(r"[ -~]{1,128}", keys[0]) is None or not keys[0].strip():
            raise seller_error(422, "manual_payment_idempotency_key_required")
        status, hold, snapshot = _manual_payment_order(session, tenant_id, order_id, lock=True)
        if snapshot["confirmed_at"] is None and (not manual.can_confirm(status, hold, snapshot) or _has_provider_payment(session, hold)):
            raise seller_error(409, "manual_payment_not_confirmable")
        confirmed_at = manual.record_confirmation(session, snapshot, user_id, sha256(keys[0].encode()).hexdigest(), payment)
        return {
            "order_id": order_id,
            "manual_payment": manual.payment_view({**snapshot, "confirmed_at": confirmed_at}, hold),
            "capabilities": capabilities,
            "can_confirm": False,
        }


@router.patch("/{tenant_id}/orders/{order_id}/fulfillment")
def update_fulfillment(tenant_id: TenantId, order_id: str, user_id: SellerUser, change: FulfillmentUpdate):
    from ..services import checkout_fiscal

    params = {"tenant": tenant_id, "id": order_id, "channels": list(BUILTIN_ORDER_CHANNELS)}
    with seller_session(tenant_id, user_id, "orders.write", write=True) as session:
        order = session.execute(text("""
            SELECT status, channel FROM orders WHERE tenant_id = :tenant AND id = :id
                AND (channel IS NULL OR channel = ANY(:channels))
            FOR UPDATE
        """), params).one_or_none()
        if order is None:
            raise seller_error(404, "seller_order_not_found")
        if order.status == change.status:
            return change
        if order.channel in MARKETPLACE_CHANNELS:
            allowed = change.status == "packed" and order.status in {"new", "processing", "paid"}
        else:
            allowed = order.status == FULFILLMENT_PREDECESSOR[change.status]
            if _offline_packing_enabled(tenant_id) and order.channel == "web" and (
                order.status, change.status
            ) == ("new", "packed"):
                stock = AgentStockRepository(session, tenant_id)
                allowed = _packable_offline_hold(session, stock, order_id) is not None
                if allowed:
                    require_membership(session, tenant_id, user_id, "orders.read")
                    stock.settle(order_id, "consumed")
        if not allowed:
            raise seller_error(409, "seller_fulfillment_transition_conflict")
        if change.status == "delivered" and order.channel in {"web", "agent"}:
            try:
                checkout_fiscal.reserve_settlement(session, tenant_id, order_id)
            except checkout_wire.AdapterError as exc:
                raise seller_error(503, str(exc)) from None
        session.execute(text("""
            UPDATE orders SET status = :status, updated_at = clock_timestamp()
            WHERE tenant_id = :tenant AND id = :id
        """), {**params, "status": change.status})
        return change


class SellerOrderItem(BaseModel):
    offer_id: str
    title: str | None
    sku: str | None
    qty: Decimal
    price: Decimal | None


def order_items(session, tenant_id, order_ids):
    items = defaultdict(list)
    if not order_ids:
        return items
    rows = session.execute(text("""
        SELECT i.order_id, i.offer_id, i.qty, i.price, o.sku, p.title
        FROM order_items i
        LEFT JOIN (offers o JOIN products p ON p.id = o.product_id)
            ON o.id = i.offer_id AND p.tenant_id = i.tenant_id
        WHERE i.tenant_id = :tenant AND i.order_id = ANY(:orders)
        ORDER BY i.order_id, i.id
    """), {"tenant": tenant_id, "orders": order_ids}).mappings()
    for row in rows:
        items[row["order_id"]].append(SellerOrderItem.model_validate(row))
    return items


class SellerOrderShipping(BaseModel):
    method: Literal["delivery", "pickup"] | None
    address: str | None
    fee: Decimal | None
    money: checkout_wire.ClientMoney | None = None


class SellerCarrierAddress(BaseModel):
    display: str


class SellerShipmentActions(BaseModel):
    shipment_id: str
    parcel_ids: list[str]
    status: str | None
    tracking_number: str | None = None
    actions: list[Literal["create", "reconcile", "cancel", "label"] | SkipJsonSchema[Literal["prepare_label"]]]
    action_statuses: SkipJsonSchema[dict[checkout_wire.ShipmentAction, checkout_wire.ShipmentActionStatus] | None] = None


class SellerCarrierParcelSize(BaseModel):
    length: int
    width: int
    height: int


class SellerCarrierParcelItem(BaseModel):
    offer_id: str
    quantity: int


class SellerCarrierParcel(BaseModel):
    parcel_id: str
    outer_mm: SellerCarrierParcelSize
    gross_g: int
    volumetric_weight_g: int | None
    chargeable_weight_g: int | None
    items: list[SellerCarrierParcelItem]


class SellerCarrierShipping(BaseModel):
    method: Literal["carrier"]
    address: SellerCarrierAddress
    fee: Decimal
    provider: str
    pickup_point_code: str | None = None
    pickup_point_id: str | None = None
    delivery_mode: Literal["pickup_point", "door"] | None = None
    label: str | None = None
    money: checkout_wire.ClientMoney | None = None
    eta: dict[str, int] | None = None
    shipments: list[SellerShipmentActions] | None = None
    parcels: list[SellerCarrierParcel] | None = None


def carrier_shipping_details(delivery):
    snapshot = {key: delivery.get(key) for key in ("method", "address", "fee", "provider", "pickup_point_code")}
    address = snapshot["address"]
    snapshot["address"] = {"display": address.get("display")} if isinstance(address, dict) else None
    provider = snapshot["provider"]
    if isinstance(provider, str):
        try:
            projection = legacy_port("shipping", provider, persisted=True).adapter.project_order_shipping(delivery)
        except ValueError:
            projection = None
        if projection is not None:
            return projection
    if not all(snapshot[key] is not None for key in ("method", "fee", "provider", "address")) or not snapshot["address"].get("display"):
        return None
    return snapshot


class SellerOrderDetail(BaseModel):
    id: str
    status: str
    channel: str | None
    total: Decimal | None
    currency: str | None
    money: checkout_wire.ClientMoney | None = None
    created_at: datetime | None
    updated_at: datetime | None
    payment_status: str | None
    guest_email: str | None
    guest_phone: str | None
    shipping: SellerOrderShipping | SellerCarrierShipping | None
    items: list[SellerOrderItem]
    refund_summary: RefundSummary | None = None


@router.get("/{tenant_id}/orders/detail", response_model=SellerOrderDetail, response_model_exclude_unset=True)
def order_detail(tenant_id: TenantId, user_id: SellerUser, order_id: OrderId):
    with seller_session(tenant_id, user_id, "orders.read") as session:
        channels = allowed_order_read_channels(tenant_id)
        row = session.execute(text("""
            SELECT o.id, o.status, o.channel, o.total, o.created_at, o.updated_at,
                   o.guest_email, o.guest_phone, d.shipping, payment.status AS payment_status,
                   payment.id AS payment_id,
                   COALESCE(reservation.currency, payment.currency) AS currency
            FROM orders o
            LEFT JOIN order_deliveries d ON d.tenant_id = o.tenant_id AND d.order_id = o.id
            LEFT JOIN agent_stock_reservations reservation
                ON reservation.tenant_id = o.tenant_id AND reservation.order_id = o.id
            LEFT JOIN LATERAL (
                SELECT id, status, currency FROM payments
                WHERE tenant_id = o.tenant_id AND order_id = o.id
                ORDER BY created_at DESC, id DESC LIMIT 1
            ) payment ON true
            WHERE o.tenant_id = :tenant AND o.id = :id AND (o.channel IS NULL OR o.channel = ANY(:channels))
        """), {"tenant": tenant_id, "id": order_id, "channels": channels}).mappings().one_or_none()
        if row is None:
            raise seller_error(404, "seller_order_not_found")
        delivery = row["shipping"]
        shipping = None
        order_money = None
        if isinstance(delivery, dict) and delivery.get("method") == "carrier":
            shipping = carrier_shipping_details(delivery)
            if shipping is not None and checkout_wire.enabled():
                from ..services.seller_memberships import ROLE_OPERATIONS
                membership = require_membership(session, tenant_id, user_id)
                projection = checkout_flow.shipment_projection(
                    session, tenant_id, order_id, status=row["status"], seller_view=True,
                    can_write="orders.write" in ROLE_OPERATIONS[membership["role"]],
                )
                if projection is not None:
                    projection.pop("address", None)
                    shipping.update(projection)
        elif isinstance(delivery, dict):
            method, address, fee = delivery.get("method"), delivery.get("address"), delivery.get("fee")
            address = address.get("display") if isinstance(address, dict) else None
            try:
                amount = Decimal(str(fee)) if fee is not None else None
            except InvalidOperation:
                amount = None
            shipping = {
                "method": method if method in ("delivery", "pickup") else None,
                "address": address if isinstance(address, str) else None,
                "fee": amount if amount is not None and amount.is_finite() and amount >= 0 else None,
            }
            accepted_money = checkout_flow.merchant_delivery_money(session, tenant_id, [row]).get(order_id)
            if accepted_money is not None:
                order_money, shipping["money"] = accepted_money
        currency = (order_money["currency"] if order_money is not None else
                    saved_currency(row["currency"]) or ("RUB" if row["channel"] in MARKETPLACE_CHANNELS else None))
        refund_summary = get_refund_summary(
            session, tenant_id=tenant_id, order_id=order_id, payment_id=row["payment_id"],
        )
        return {**row, "currency": currency, "shipping": shipping,
                **({"money": order_money} if order_money is not None else {}),
                "items": order_items(session, tenant_id, [order_id])[order_id], "refund_summary": refund_summary}


@router.get("/{tenant_id}/orders/export")
def export_orders(tenant_id: TenantId, user_id: SellerUser, limit: Page = 100, offset: Offset = 0,
                  channel: OrderChannel | None = None, include_items: bool = False):
    with seller_session(tenant_id, user_id, "data.export") as session:
        require_membership(session, tenant_id, user_id, "orders.read")
        channels = allowed_order_read_channels(tenant_id, channel)
        rows = session.execute(text("""
            SELECT id, status, total, channel, created_at, updated_at
            FROM orders WHERE tenant_id = :tenant AND (channel IS NULL OR channel = ANY(:channels))
                AND (CAST(:channel AS text) IS NULL OR channel = :channel)
            ORDER BY created_at DESC, id DESC LIMIT :limit OFFSET :offset
        """), {"tenant": tenant_id, "limit": limit + 1, "offset": offset,
               "channel": channel, "channels": channels}).mappings().all()
        orders = [dict(row) for row in rows[:limit]]
        add_external_order_currencies(session, tenant_id, orders)
        if include_items:
            items = order_items(session, tenant_id, [row["id"] for row in orders])
            for row in orders:
                row["items"] = [item.model_dump(mode="json") for item in items[row["id"]]]
        return {
            "orders": orders,
            "next_offset": offset + limit if len(rows) > limit else None,
        }


class MarketplaceImportStatus(BaseModel):
    channel: str
    status: Literal["pending", "running", "retry_scheduled", "succeeded", "failed"]
    created_at: datetime
    last_success_at: datetime | None
    retry_at: datetime | None
    orders: int | None
    reason: seller_sync.ImportReason | None


@router.get("/{tenant_id}/marketplace-imports", response_model=list[MarketplaceImportStatus])
def marketplace_imports(tenant_id: TenantId, user_id: SellerUser):
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        rows = ConnectorJobsRepository.marketplace_status(session, tenant_id, imports_only=True)
        return [MarketplaceImportStatus(
            channel=row["channel"], status=row["status"], created_at=row["created_at"],
            last_success_at=row["last_success_at"],
            retry_at=row["not_before"] if row["status"] == "retry_scheduled" and row["reason"] != "lease_expired" else None,
            orders=row["orders"] if type(row["orders"]) is int and row["orders"] >= 0 else None,
            reason=row["reason"] if row["reason"] in seller_sync.IMPORT_REASONS else None,
        ) for row in rows]


@router.get("/{tenant_id}/synchronizations", response_model=seller_sync.Synchronizations)
def synchronizations(tenant_id: TenantId, user_id: SellerUser):
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        return seller_sync.report(session, tenant_id)


@router.get("/{tenant_id}/synchronizations/detail", response_model=seller_sync.SyncDetail)
def synchronization_detail(tenant_id: TenantId, user_id: SellerUser, query: Annotated[seller_sync.SyncDetailQuery, Query()]):
    with session_scope(tenant_id=tenant_id) as session:
        shop = require_membership(session, tenant_id, user_id)
        if not {"integrations.manage", "orders.read", "catalog.read"}.issubset(ROLE_OPERATIONS[shop["role"]]):
            raise seller_error(403, "seller_operation_forbidden")
        return seller_sync.detail_report(session, tenant_id, query)


@router.get("/{tenant_id}/domains")
def domains(tenant_id: TenantId, user_id: SellerUser):
    with seller_session(tenant_id, user_id, "domains.manage") as session:
        domains = {domain for domain, shop in verified_domains().items() if shop == tenant_id}
        managed = managed_storefront_hostname(session, tenant_id)
        if managed:
            domains.add(managed)
        return sorted(domains)


class SellerCheckoutProvider(BaseModel):
    id: Literal["yookassa", "cdek"]
    status: ProviderStatus


class SellerCheckoutProviders(BaseModel):
    providers: list[SellerCheckoutProvider]


@router.get("/{tenant_id}/checkout-providers", operation_id="getSellerCheckoutProviders",
            response_model=SellerCheckoutProviders)
def seller_checkout_providers(tenant_id: TenantId, user_id: SellerUser):
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        shipping_status, _ = carrier_configuration(tenant_id, session=session, adapter_id=HISTORICAL_CARRIER)
        payment_status = storefront_payment_status(tenant_id, session=session, adapter_id=HISTORICAL_PAYMENT)
        return SellerCheckoutProviders(providers=[
            SellerCheckoutProvider(id=HISTORICAL_PAYMENT, status=payment_status),
            SellerCheckoutProvider(id=HISTORICAL_CARRIER, status=shipping_status),
        ])


class SalePublication(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: Version | None
    settings: ShopSaleSettings


class SellerSaleTerms(BaseModel):
    version: str | None = None
    document_url: str | None = None
    settings: ShopSaleSettings | None = None


@router.get("/{tenant_id}/sale-terms", response_model=SellerSaleTerms)
def seller_sale_terms(tenant_id: TenantId, user_id: SellerUser):
    with seller_session(tenant_id, user_id, "sale.manage") as session:
        current = SaleTermsRepository(session, tenant_id).current(lock=False)
        if current is None:
            return SellerSaleTerms()
        return SellerSaleTerms(version=current.version, document_url=current.document_url,
                               settings=configured_sale_settings(current))


@router.put("/{tenant_id}/sale-terms", response_model=SellerSaleTerms)
def publish_sale_terms(tenant_id: TenantId, user_id: SellerUser, publication: SalePublication):
    with session_scope(tenant_id=tenant_id) as session:
        repository = SaleTermsRepository(session, tenant_id)
        repository.lock_configuration(write=True)
        lock_active_shop(session, tenant_id)
        require_membership(session, tenant_id, user_id, "sale.manage")
        if integration_access_mode() != "saas":
            raise seller_error(409, "seller_sale_terms_require_saas")
        return dict(repository.publish(publication.settings, publication.expected_version))


class SellerHostingInvoice(BaseModel):
    external_number: str
    plan: hosting.HostingPlan
    amount_kopecks: str
    period_start: datetime
    period_end: datetime
    period_status: hosting.HostingPeriodStatus


class ProQuote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_kopecks: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,11}$")]
    period_start: AwareDatetime
    period_end: AwareDatetime


class AssistantTokenBudget(BaseModel):
    limit: str
    used: str
    reserved: str
    remaining: str


class AssistantTokenDetails(BaseModel):
    included_limit: hosting.AiCounter
    included_remaining: hosting.AiCounter
    pack_remaining: hosting.AiCounter
    reservation_tokens: hosting.AiCounter
    estimate_tokens: hosting.AiCounter
    estimated_requests: hosting.AiCounter


class SellerHostingSummary(BaseModel):
    plan: hosting.HostingPlan
    orders_count: int
    agent_orders_count: int
    orders_limit: int | None
    sku_count: int
    sku_limit: int | None
    period_end: datetime | None
    invoices: list[SellerHostingInvoice]
    pro_quote: ProQuote | None
    pro_annual_quote: ProQuote | None
    ai_usage: hosting.AiUsageTotals
    assistant_budget: AssistantTokenBudget
    assistant_details: AssistantTokenDetails
    ai_pack_offers: list[ai_packs.PackOffer]
    ai_pack_invoices: list[ai_packs.PackInvoice]


@router.get("/{tenant_id}/payment-discrepancies", response_model=PaymentDiscrepancies)
def payment_discrepancies(
    tenant_id: TenantId,
    user_id: SellerUser,
    state: DiscrepancyState = "open",
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    order_id: Annotated[str | None, Query(min_length=1, max_length=64, pattern=r"\S")] = None,
):
    with session_scope(tenant_id=tenant_id) as session:
        shop = require_membership(session, tenant_id, user_id, "billing.manage")
        if shop["role"] != "owner":
            raise seller_error(403, "seller_operation_forbidden")
        return list_discrepancies(session, tenant_id, state=state, order_id=order_id, limit=limit)


@router.get("/{tenant_id}/legal/restriction", response_model=saas_legal.RestrictionStatus, include_in_schema=False)
def get_legal_restriction(tenant_id: TenantId, user_id: SellerUser):
    with seller_session(tenant_id, user_id, "staff.manage", owner_only=True):
        return saas_legal.restriction_status(tenant_id)


@router.get("/{tenant_id}/hosting", response_model=SellerHostingSummary, operation_id="getSellerHostingSummary")
def hosting_summary(tenant_id: TenantId, user_id: SellerUser):
    now = datetime.now(timezone.utc)
    with seller_session(tenant_id, user_id, "billing.manage") as session:
        plan, active_period = hosting.hosting_plan(session, tenant_id, now)
        period = hosting.utc_month(now)
        orders_count, agent_orders_count = hosting.order_usage(session, tenant_id, *period)
        order_limit, sku_limit = hosting.resource_limits(session, tenant_id, plan)
        token_limit = hosting.ai_token_limit(plan, tenant_id)
        budget = hosting.ai_budget_usage(session, tenant_id, *period, included_limit=token_limit)
        remaining = budget.remaining(token_limit, tenant_id)
        spare = remaining - hosting.RESERVATION_TOKENS
        invoices = session.execute(text("""
            SELECT external_number, plan, CAST(amount_kopecks AS text) AS amount_kopecks,
                   period_start, period_end, paid_at
            FROM hosting_invoices
            WHERE tenant_id = :tenant
            ORDER BY period_start DESC, period_end DESC, external_number
            LIMIT 20
        """), {"tenant": tenant_id}).mappings()
        return {
            "plan": plan,
            "orders_count": orders_count,
            "agent_orders_count": agent_orders_count,
            "orders_limit": order_limit,
            "sku_count": hosting.sku_usage(session, tenant_id),
            "sku_limit": sku_limit,
            "period_end": active_period["period_end"] if active_period else None,
            "invoices": [{**row, "period_status": hosting.hosting_period_status(row, now)} for row in invoices],
            "pro_quote": hosting.pro_quote(session, tenant_id, now),
            "pro_annual_quote": hosting.pro_quote(session, tenant_id, now, annual=True),
            "ai_usage": hosting.ai_usage(session, tenant_id, *period),
            "assistant_budget": AssistantTokenBudget(
                limit=str(token_limit), used=str(budget.used), reserved=str(budget.reserved), remaining=str(remaining),
            ),
            "assistant_details": AssistantTokenDetails(
                included_limit=str(token_limit), included_remaining=str(budget.included_remaining(token_limit)),
                pack_remaining=str(budget.pack_remaining), reservation_tokens=str(hosting.RESERVATION_TOKENS),
                estimate_tokens=str(hosting.ESTIMATE_TOKENS),
                estimated_requests=str(1 + spare // hosting.ESTIMATE_TOKENS if spare >= 0 else 0),
            ),
            "ai_pack_offers": ai_packs.pack_offers(tenant_id),
            "ai_pack_invoices": ai_packs.invoice_history(session, tenant_id),
        }


@router.get("/{tenant_id}/hosting/legal", response_model=paid_legal.SellerLegalStatus, include_in_schema=False)
def hosting_legal_status(tenant_id: TenantId, user_id: SellerUser, response: Response):
    with seller_session(tenant_id, user_id, "billing.manage", owner_only=True) as session:
        now = datetime.now(timezone.utc)
        config = paid_legal.configuration()
        signer = paid_legal.offer_signer(config, now)
        response.headers["Cache-Control"] = "private, no-store"
        return {plan: paid_legal.seller_status(session, tenant_id, plan, config, signer, now)
                for plan in ("pro", "enterprise")}


@router.post("/{tenant_id}/hosting/invoices", response_model=SellerHostingInvoice, status_code=201,
             operation_id="createSellerProInvoice")
def create_pro_invoice(tenant_id: TenantId, user_id: SellerUser, quote: ProQuote):
    if integration_access_mode() != "saas":
        raise seller_error(404, "seller_pro_unavailable")
    period_start = quote.period_start.astimezone(timezone.utc)
    number = f"PRO-{period_start.strftime('%Y%m%dT%H%M%S%f')}"
    params = {
        "tenant": tenant_id, "number": number, "amount": int(quote.amount_kopecks),
        "start": period_start, "end": quote.period_end,
    }
    with seller_session(tenant_id, user_id, "billing.manage", write=True, lock_hosting=True, owner_only=True) as session:
        now = datetime.now(timezone.utc)
        row = session.execute(text("""
            SELECT external_number, plan, amount_kopecks, period_start, period_end, paid_at
            FROM hosting_invoices WHERE tenant_id = :tenant AND external_number = :number
        """), params).mappings().one_or_none()
        if row is None:
            saas_legal.require_paid_authority()
            terms = quote.model_dump()
            if (hosting.pro_quote(session, tenant_id, now) != terms
                    and hosting.pro_quote(session, tenant_id, now, annual=True) != terms):
                raise seller_error(409, "seller_pro_quote_changed")
            row = session.execute(text("""
                INSERT INTO hosting_invoices (id, tenant_id, external_number, plan, amount_kopecks, period_start, period_end)
                VALUES (:id, :tenant, :number, 'pro', :amount, :start, :end)
                RETURNING external_number, plan, amount_kopecks, period_start, period_end, paid_at
            """), {**params, "id": uuid4()}).mappings().one()
        if row["plan"] != "pro" or (row["amount_kopecks"], row["period_start"], row["period_end"]) != (
            params["amount"], params["start"], params["end"],
        ):
            raise seller_error(409, "seller_pro_quote_changed")
        return {**row, "amount_kopecks": str(row["amount_kopecks"]),
                "period_status": hosting.hosting_period_status(row, now)}


@router.post("/{tenant_id}/hosting/ai-pack-invoices", response_model=ai_packs.PackInvoice, status_code=201,
             operation_id="createSellerAiPackInvoice")
def create_ai_pack_invoice(tenant_id: TenantId, user_id: SellerUser, invoice: ai_packs.CreatePackInvoice):
    with seller_session(tenant_id, user_id, "billing.manage", write=True, lock_hosting=True, owner_only=True) as session:
        return ai_packs.issue_invoice(session, tenant_id, invoice)


@router.post("/{tenant_id}/payment-profile/check")
def check_payment_profile(tenant_id: TenantId, user_id: SellerUser):
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        try:
            profile = resolve_checkout_payment(tenant_id, currency="RUB", session=session)
        except ValueError as exc:
            raise seller_error(409, "seller_test_payment_profile_unavailable") from exc
        return {"provider": profile.provider}
