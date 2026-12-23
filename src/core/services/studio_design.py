"""Validate declarative Studio designs and store them alongside appearance history."""

import json
import os
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from fastapi import HTTPException
from jsonschema import Draft202012Validator
from sqlalchemy import text

from ..media_scope import managed_media_key, owns_media_key
from . import storefront_appearance as appearance, studio_release
from .seller_memberships import seller_error

_SCHEMA = Path(__file__).resolve().parents[1] / "data" / "studio-design-v1.schema.json"


def enabled() -> bool:
    return os.getenv("STUDIO_DESIGN_ENABLED") == "1"


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(_SCHEMA.read_text(encoding="utf-8")))


def validate(design: dict) -> dict:
    if not _validator().is_valid(design):
        raise seller_error(422, "studio_design_invalid")
    try:
        body = json.dumps(design, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    except ValueError:
        raise seller_error(422, "studio_design_invalid") from None
    if len(body) > 16_384:
        raise seller_error(422, "studio_design_invalid")
    collection_ids = {collection["id"] for collection in design["collections"]}
    if len(collection_ids) != len(design["collections"]):
        raise seller_error(422, "studio_design_invalid")
    return design


def _product(row, tenant_id: str) -> dict:
    image = None
    for candidate in row["images"] if isinstance(row["images"], list) else ():
        if not isinstance(candidate, str):
            continue
        try:
            target = urlsplit(candidate)
            key = managed_media_key(candidate)
        except ValueError:
            continue
        if (key and not target.query and not target.fragment and owns_media_key(key, tenant_id)
                and Path(key).suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".avif"}):
            image = "/media/" + quote(key, safe="/")
            break
    return {"id": row["id"], "title": row["title"], "primary_image_url": image}


def preview_products(session, tenant_id: str, design: dict) -> list[dict]:
    product_ids = list(dict.fromkeys([
        design["hero"]["product_id"], *design["catalog"]["featured_product_ids"],
        *(product for collection in design["collections"] for product in collection["product_ids"]),
    ]))
    products = session.execute(text("""
        SELECT id, title, images FROM products WHERE tenant_id=:tenant AND id=ANY(:ids)
    """), {"tenant": tenant_id, "ids": product_ids}).mappings().all()
    found = {row["id"]: _product(row, tenant_id) for row in products}
    if len(found) != len(product_ids):
        raise seller_error(422, "studio_design_product_unavailable")
    return [found[product] for product in product_ids]


def sample_products(session, tenant_id: str, limit: int) -> list[dict]:
    return [_product(row, tenant_id) for row in session.execute(text("""
        SELECT id, title, images FROM products WHERE tenant_id=:tenant ORDER BY id LIMIT :limit
    """), {"tenant": tenant_id, "limit": limit}).mappings()]


def read_draft(session, tenant_id: str):
    return session.execute(text("""
        SELECT version, design FROM storefront_studio_drafts WHERE tenant_id=:tenant
    """), {"tenant": tenant_id}).one_or_none()


def read_publication(session, tenant_id: str, version: UUID | None):
    if version is None or session.scalar(text("SELECT to_regclass('public.storefront_studio_designs')")) is None:
        return None
    return session.execute(text("""
        SELECT design, release_sha256, assignment_id, release_id
        FROM storefront_studio_designs WHERE tenant_id=:tenant AND version=:version
    """), {"tenant": tenant_id, "version": version}).one_or_none()


def publication_pin(trust, version, publication):
    pin = trust.pin(version) if trust and version is not None and publication is not None else None
    if pin is not None and (pin.release_id, pin.sha256) == (publication.release_id, publication.release_sha256):
        return pin
    return None


def editor_pin(trust, current, publication):
    if publication is not None:
        settings = current.published
        if settings is None or settings.storefront_id != "studio-pro":
            return None
        return publication_pin(trust, settings.storefront_version, publication)
    return trust.pin() if trust else None


def studio_history(session, tenant_id, current):
    versions = [item.version for item in current.history if item.storefront_id == "studio-pro"]
    if not versions:
        return {}
    rows = session.execute(text("""
        SELECT version, release_id, release_sha256, assignment_id
        FROM storefront_studio_designs WHERE tenant_id=:tenant AND version=ANY(:versions)
    """), {"tenant": tenant_id, "versions": versions}).all()
    return {row.version: row for row in rows}


def _right(session, tenant_id, trust, pin, permanent, assignment_id=None):
    from . import studio_release_onprem

    if pin is None:
        return None
    if permanent is not None:
        if permanent.release_id == pin.release_id and assignment_id in {None, permanent.scope.assignment_id}:
            return permanent
        return None
    if studio_release_onprem.enabled():
        try:
            shop, fixed, configured_pin = studio_release_onprem.slot(trust, tenant_id)
        except (*studio_release._BAD_INPUT, KeyError):
            return None
        if shop != tenant_id or configured_pin != pin or (fixed is not None and assignment_id not in {None, fixed}):
            return None
        assignment_id = assignment_id or fixed
    return studio_release.decision_for(session, tenant_id, trust, pin, assignment_id=assignment_id)


def state(session, tenant_id: str, *, is_owner: bool, peer_check: tuple[str, bool] | None = None) -> dict:
    from . import studio_release_continuity, studio_release_onprem, studio_release_peer
    from . import storefront_catalog as catalog

    current = appearance.read_state(session, tenant_id)
    draft = read_draft(session, tenant_id)
    published = read_publication(session, tenant_id, current.published_version)
    trust = studio_release.trust_configuration() if is_owner else None
    can_attach = trust is not None
    if trust and studio_release_onprem.registered_mode():
        try:
            shop, _, configured_pin = studio_release_onprem.slot(trust, tenant_id)
            can_attach = shop == tenant_id and configured_pin == trust.pin()
        except (*studio_release._BAD_INPUT, KeyError):
            can_attach = False
    latest = trust.pin() if trust else None
    permanent = studio_release_continuity.active(session, tenant_id, trust)
    publish_pin = editor_pin(trust, current, published)
    published_pin = publication_pin(trust, current.published.storefront_version if current.published else None, published)
    rights = {}

    def right(pin, assignment_id=None):
        if pin is None:
            return None
        key = (pin.release_id, assignment_id)
        if key not in rights:
            rights[key] = _right(session, tenant_id, trust, pin, permanent, assignment_id)
        return rights[key]

    def can_publish(pin, assignment_id=None):
        grant = right(pin, assignment_id)
        return bool(grant and grant.allows("publish", now=studio_release.wire.now()))

    allowed = can_publish(publish_pin)
    if peer_check is not None:
        version, checked = peer_check
        allowed = allowed and checked and publish_pin.storefront_version == version
    latest_right = right(latest)
    published_right = right(published_pin, published.assignment_id) if published else None
    studio_rows = studio_history(session, tenant_id, current)
    history = []
    for item in current.history:
        if item.version == current.published_version or not is_owner:
            restorable = False
        elif publication := studio_rows.get(item.version):
            pin = publication_pin(trust, item.storefront_version, publication)
            restorable = item.storefront_id == "studio-pro" and can_publish(pin, publication.assignment_id)
        else:
            try:
                restorable = item.storefront_id is None or catalog.selectable_preset(
                    item.storefront_id, item.storefront_version, tenant_id=tenant_id,
                ) is not None
            except catalog.CatalogUnavailable:
                restorable = False
        history.append({**item.model_dump(), "can_restore": restorable})
    return {
        "draft_version": draft.version if draft else None,
        "draft": draft.design if draft else None,
        "published_version": current.published_version,
        "published": published.design if published else None,
        "history": history,
        "can_publish": allowed,
        "can_restore_standard": is_owner and current.published_version is not None,
        "can_attach_license": permanent is None and can_attach and (
            not studio_release_peer.enabled() or studio_release_peer.configured(trust) is not None
        ),
        "license": latest_right.status_view() if latest_right else None,
        "current_release_version": latest.storefront_version if latest else None,
        "publish_release_version": publish_pin.storefront_version if allowed else None,
        "published_license": published_right.status_view() if published_right else None,
    }


def changes(session, tenant_id: str, design: dict) -> dict:
    version = appearance.read_state(session, tenant_id).published_version
    current = read_publication(session, tenant_id, version)
    before = current.design if current else {}
    return {"published_version": version, "changes": [
        {"field": key, "before": before.get(key), "after": design[key]}
        for key in sorted(design.keys() - {"schema"}) if before.get(key) != design[key]
    ]}


def save_draft(session, tenant_id: str, expected: UUID | None, design: dict) -> None:
    appearance.configuration_lock(session, tenant_id)
    current = read_draft(session, tenant_id)
    if (current.version if current else None) != expected:
        raise seller_error(409, "studio_draft_changed")
    preview_products(session, tenant_id, design)
    if current and current.design == design:
        return
    session.execute(text("""
        INSERT INTO storefront_studio_drafts (tenant_id, version, design)
        VALUES (:tenant, :version, CAST(:design AS jsonb))
        ON CONFLICT (tenant_id) DO UPDATE SET version=excluded.version, design=excluded.design
    """), {"tenant": tenant_id, "version": uuid4(), "design": json.dumps(design, ensure_ascii=False)})


def initial_design(product_ids: list[str]) -> dict | None:
    if not product_ids:
        return None
    return {
        "schema": "studio-design-v1", "preset": "home", "typography": "editorial", "motion": "quiet",
        "accent": "#456650",
        "hero": {"title": {"ru": "Добро пожаловать", "en": "Welcome"},
                 "description": {"ru": "Познакомьтесь с нашим ассортиментом.", "en": "Explore our catalog."},
                 "product_id": product_ids[0]},
        "catalog": {"density": "roomy", "featured_product_ids": product_ids},
        "collections": [{"id": "featured", "title": {"ru": "Избранное", "en": "Featured"},
                         "product_ids": product_ids}],
        "banner": {"title": {"ru": "Наш каталог", "en": "Our catalog"},
                   "description": {"ru": "Посмотрите все товары магазина.", "en": "Browse all products."}},
        "product": {"gallery": "thumbnails"},
    }


def save_publication(session, tenant_id: str, version: UUID, design: dict, scope: studio_release.Scope,
                     pin: studio_release.Pin) -> None:
    session.execute(text("""
        INSERT INTO storefront_studio_designs (tenant_id, version, design, release_sha256, assignment_id, release_id)
        VALUES (:tenant, :version, CAST(:design AS jsonb), :digest, :assignment, :release)
    """), {"tenant": tenant_id, "version": version, "design": json.dumps(design, ensure_ascii=False),
           "digest": pin.sha256, "assignment": scope.assignment_id, "release": pin.release_id})


def published_design(session, tenant_id: str, publication, version: str, publication_version: UUID) -> dict | None:
    from . import studio_release_continuity, studio_release_onprem, studio_release_peer

    if not enabled() or not studio_release.schema_ready(session):
        return None
    trust = studio_release.trust_configuration()
    if studio_release_peer.enabled() and studio_release_peer.configured(trust) is None:
        return None
    pin = trust.pin(version) if trust else None
    if pin is None or pin.release_id != publication.release_id or pin.sha256 != publication.release_sha256:
        return None
    permanent = studio_release_continuity.grant(session, tenant_id, trust, pin)
    if permanent is not None and permanent.scope.assignment_id == publication.assignment_id:
        try:
            return validate(publication.design)
        except HTTPException:
            return None
    decision = studio_release.decision_for(session, tenant_id, trust, pin, assignment_id=publication.assignment_id)
    if decision and decision.allows("display", now=studio_release.wire.now()):
        if (studio_release_onprem.enabled()
                and not studio_release_onprem.can_display(session, tenant_id, publication_version, trust, decision)):
            return None
        try:
            return validate(publication.design)
        except HTTPException:
            return None
    return None
