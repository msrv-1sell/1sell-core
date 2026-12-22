"""Versioned storefront presentation and publication checks."""

from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_serializer, model_validator
from sqlalchemy import text

from ..media_client import get_media_client
from ..media_scope import lock_media_store, managed_media_key, owns_media_key
from . import storefront_catalog as catalog
from .seller_memberships import seller_error

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
ImageURL = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]
TEMPLATE_FIELDS = {"storefront_id", "storefront_version"}


class NavigationLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
    target: Literal["home", "catalog", "account"]


class Appearance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    theme: Literal["classic", "soft"] = "classic"
    accent: Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")] = "#2563eb"
    brand: Label | None = None
    headline: Label | None = None
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=320)] | None = None
    logo_url: ImageURL | None = None
    cover_url: ImageURL | None = None
    navigation: list[NavigationLink] = Field(default_factory=list, max_length=3)
    storefront_id: Annotated[str, StringConstraints(pattern=catalog.STOREFRONT_ID)] | None = None
    storefront_version: Annotated[str, StringConstraints(pattern=catalog.STOREFRONT_VERSION)] | None = None

    @model_validator(mode="after")
    def unique_navigation(self):
        if len({link.target for link in self.navigation}) != len(self.navigation):
            raise ValueError("Navigation targets must be unique")
        present = self.model_fields_set & TEMPLATE_FIELDS
        if (present and present != TEMPLATE_FIELDS) or (self.storefront_id is None) != (self.storefront_version is None):
            raise ValueError("Storefront ID and version must be supplied together")
        return self

    @model_serializer(mode="wrap")
    def omit_empty_template(self, serialize):
        values = serialize(self)
        if self.storefront_id is None:
            for name in TEMPLATE_FIELDS:
                values.pop(name, None)
        return values


class DraftChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_draft_version: UUID | None
    settings: Appearance


class PublishDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft_version: UUID
    expected_published_version: UUID | None
    confirmed: Literal[True]


class RestoreAppearance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_published_version: UUID
    target_version: UUID | None
    confirmed: Literal[True]


class Publication(BaseModel):
    version: UUID
    published_at: datetime
    storefront_id: str | None
    storefront_version: str | None


class AppearanceState(BaseModel):
    draft_version: UUID | None = None
    draft: Appearance | None = None
    published_version: UUID | None = None
    published: Appearance | None = None
    history: list[Publication] = Field(default_factory=list)


class PublicAppearance(BaseModel):
    version: UUID | None = None
    settings: Appearance | None = None
    layout: catalog.Layout = "standard"


class StudioPublicAppearance(PublicAppearance):
    studio_design: dict


def configuration_lock(session, tenant_id: str) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": f"1sell:appearance:{tenant_id}"})


def _read_settings(settings: dict, storefront_id: str | None, version: str | None) -> Appearance:
    if storefront_id is not None:
        settings = {**settings, "storefront_id": storefront_id, "storefront_version": version}
    return Appearance.model_validate(settings)


def read_state(session, tenant_id: str) -> AppearanceState:
    row = session.execute(text("""
        SELECT a.draft_version, a.draft, a.published_version, p.settings AS published,
               draft.storefront_id AS draft_storefront, draft.storefront_version AS draft_release,
               published.storefront_id AS published_storefront, published.storefront_version AS published_release
        FROM storefront_appearance AS a
        LEFT JOIN storefront_appearance_publications AS p
          ON p.tenant_id = a.tenant_id AND p.version = a.published_version
        LEFT JOIN storefront_appearance_templates AS draft
          ON draft.tenant_id = a.tenant_id AND draft.version = a.draft_version AND draft.is_draft
        LEFT JOIN storefront_appearance_templates AS published
          ON published.tenant_id = p.tenant_id AND published.version = p.version AND NOT published.is_draft
        WHERE a.tenant_id = :tenant
    """), {"tenant": tenant_id}).mappings().one_or_none()
    if row is None:
        return AppearanceState()
    history = session.execute(text("""
        SELECT p.version, p.published_at, template.storefront_id, template.storefront_version
        FROM storefront_appearance_publications AS p
        LEFT JOIN storefront_appearance_templates AS template
          ON template.tenant_id = p.tenant_id AND template.version = p.version AND NOT template.is_draft
        WHERE p.tenant_id = :tenant ORDER BY p.published_at DESC, p.version LIMIT 20
    """), {"tenant": tenant_id}).mappings().all()
    return AppearanceState(
        draft_version=row["draft_version"],
        draft=(_read_settings(row["draft"], row["draft_storefront"], row["draft_release"])
               if row["draft"] is not None else None),
        published_version=row["published_version"],
        published=(_read_settings(row["published"], row["published_storefront"], row["published_release"])
                   if row["published"] is not None else None),
        history=[Publication(**entry) for entry in history],
    )


def read_published(session, tenant_id: str, *, studio_grant=None) -> PublicAppearance:
    from . import studio_design

    row = session.execute(text("""
        SELECT p.version, p.settings, template.storefront_id, template.storefront_version
        FROM storefront_appearance AS a
        JOIN storefront_appearance_publications AS p
          ON p.tenant_id = a.tenant_id AND p.version = a.published_version
        LEFT JOIN storefront_appearance_templates AS template
          ON template.tenant_id = p.tenant_id AND template.version = p.version AND NOT template.is_draft
        WHERE a.tenant_id = :tenant
    """), {"tenant": tenant_id}).mappings().one_or_none()
    if row is None:
        return PublicAppearance()
    settings = _read_settings(row["settings"], row["storefront_id"], row["storefront_version"])
    if settings.storefront_id == "studio-pro":
        publication = studio_design.read_publication(session, tenant_id, row["version"])
        if publication is not None:
            document = studio_design.published_design(session, tenant_id, publication, settings.storefront_version, row["version"])
            if document is not None:
                return StudioPublicAppearance(version=row["version"], settings=settings,
                                              layout="editorial", studio_design=document)
            settings = settings.model_copy(update={"storefront_id": None, "storefront_version": None})
            return PublicAppearance(version=row["version"], settings=None if settings == Appearance() else settings)
    try:
        preset = catalog.selectable_preset(settings.storefront_id, settings.storefront_version, tenant_id=tenant_id,
                                           session=session, studio_grant=studio_grant)
    except catalog.CatalogUnavailable:
        preset = None
    return PublicAppearance(version=row["version"], settings=None if settings == Appearance() else settings,
                            layout=preset["layout"] if preset else "standard")


def require_storefront(settings: Appearance, tenant_id: str, *, session=None, studio_grant=None) -> dict | None:
    try:
        preset = catalog.selectable_preset(settings.storefront_id, settings.storefront_version, tenant_id=tenant_id,
                                           session=session, studio_grant=studio_grant)
    except catalog.CatalogUnavailable:
        raise seller_error(503, "appearance_storefront_catalog_unavailable") from None
    if settings.storefront_id is not None and preset is None:
        raise seller_error(422, "appearance_storefront_unavailable")
    return preset


def _save_template(session, tenant_id: str, version: UUID, settings: Appearance, *, is_draft: bool) -> None:
    if is_draft:
        session.execute(text("DELETE FROM storefront_appearance_templates WHERE tenant_id = :tenant AND is_draft"),
                        {"tenant": tenant_id})
    if settings.storefront_id is not None:
        session.execute(text("""
            INSERT INTO storefront_appearance_templates (tenant_id, version, is_draft, storefront_id, storefront_version)
            VALUES (:tenant, :version, :is_draft, :storefront_id, :storefront_version)
        """), {"tenant": tenant_id, "version": version, "is_draft": is_draft,
                 "storefront_id": settings.storefront_id, "storefront_version": settings.storefront_version})


def normalize_media(tenant_id: str, url: str | None) -> str | None:
    if url is None:
        return None
    try:
        key = managed_media_key(url)
    except ValueError:
        raise seller_error(422, "appearance_image_unavailable") from None
    if (not key or not owns_media_key(key, tenant_id) or
            PurePosixPath(key).suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"} or
            not get_media_client().object_exists(key, tenant_id=tenant_id)):
        raise seller_error(422, "appearance_image_unavailable")
    return "/media/" + quote(key, safe="/")


def save_draft(session, tenant_id: str, change: DraftChange, *, studio_grant=None) -> AppearanceState:
    configuration_lock(session, tenant_id)
    state = read_state(session, tenant_id)
    if state.draft_version != change.expected_draft_version:
        raise seller_error(409, "appearance_draft_changed")
    baseline = state.draft or state.published or Appearance()
    settings = change.settings
    has_template_fields = "storefront_id" in settings.model_fields_set
    if not has_template_fields:
        settings = settings.model_copy(update={
            "storefront_id": baseline.storefront_id, "storefront_version": baseline.storefront_version,
        })
    preset = require_storefront(settings, tenant_id, session=session, studio_grant=studio_grant)
    if has_template_fields:
        defaults = {name: getattr(baseline, name) for name in Appearance.model_fields.keys() - settings.model_fields_set}
        new_pair = (settings.storefront_id, settings.storefront_version)
        prior_pair = (baseline.storefront_id, baseline.storefront_version)
        if preset is not None and new_pair != prior_pair:
            for name in {"theme", "accent"} & defaults.keys():
                defaults[name] = preset[name]
        settings = settings.model_copy(update=defaults)
    lock_media_store(session, tenant_id)
    settings = settings.model_copy(update={
        "accent": settings.accent.lower(),
        "logo_url": normalize_media(tenant_id, settings.logo_url),
        "cover_url": normalize_media(tenant_id, settings.cover_url),
    })
    if state.draft == settings:
        return state
    version = uuid4()
    session.execute(text("""
        INSERT INTO storefront_appearance (tenant_id, draft_version, draft)
        VALUES (:tenant, :version, CAST(:settings AS jsonb))
        ON CONFLICT (tenant_id) DO UPDATE SET draft_version = excluded.draft_version, draft = excluded.draft
    """), {"tenant": tenant_id, "version": version, "settings": settings.model_dump_json(exclude=TEMPLATE_FIELDS)})
    _save_template(session, tenant_id, version, settings, is_draft=True)
    return read_state(session, tenant_id)


def publish_settings(session, tenant_id: str, user_id: int, settings: Appearance) -> AppearanceState:
    """Append settings after the caller has locked and authorized the publication."""
    version = uuid4()
    session.execute(text("""
        INSERT INTO storefront_appearance_publications (tenant_id, version, settings, published_by)
        VALUES (:tenant, :version, CAST(:settings AS jsonb), :user)
    """), {"tenant": tenant_id, "version": version,
             "settings": settings.model_dump_json(exclude=TEMPLATE_FIELDS), "user": user_id})
    _save_template(session, tenant_id, version, settings, is_draft=False)
    session.execute(text("""
        INSERT INTO storefront_appearance (tenant_id, published_version) VALUES (:tenant, :version)
        ON CONFLICT (tenant_id) DO UPDATE SET published_version = excluded.published_version
    """), {"tenant": tenant_id, "version": version})
    return read_state(session, tenant_id)


def publish_draft(session, tenant_id: str, user_id: int, command: PublishDraft, *, studio_grant=None) -> AppearanceState:
    configuration_lock(session, tenant_id)
    state = read_state(session, tenant_id)
    if (state.draft_version != command.draft_version or state.published_version != command.expected_published_version
            or state.draft is None):
        raise seller_error(409, "appearance_version_changed")
    require_storefront(state.draft, tenant_id, session=session, studio_grant=studio_grant)
    return state if state.published == state.draft else publish_settings(session, tenant_id, user_id, state.draft)


def publication_settings(session, tenant_id: str, version: UUID) -> Appearance:
    snapshot = session.execute(text("""
            SELECT p.settings, template.storefront_id, template.storefront_version
            FROM storefront_appearance_publications AS p
            LEFT JOIN storefront_appearance_templates AS template
              ON template.tenant_id = p.tenant_id AND template.version = p.version AND NOT template.is_draft
            WHERE p.tenant_id = :tenant AND p.version = :version
        """), {"tenant": tenant_id, "version": version}).one_or_none()
    if snapshot is None:
        raise seller_error(404, "appearance_version_not_found")
    return _read_settings(*snapshot)


def restore(session, tenant_id: str, user_id: int, command: RestoreAppearance, *, studio_grant=None) -> AppearanceState:
    from . import studio_design

    configuration_lock(session, tenant_id)
    state = read_state(session, tenant_id)
    if state.published_version != command.expected_published_version:
        raise seller_error(409, "appearance_version_changed")
    settings = Appearance()
    if command.target_version is not None:
        settings = publication_settings(session, tenant_id, command.target_version)
        if settings.storefront_id == "studio-pro" and studio_design.read_publication(session, tenant_id, command.target_version):
            raise seller_error(422, "appearance_storefront_unavailable")
    require_storefront(settings, tenant_id, session=session, studio_grant=studio_grant)
    return state if command.target_version == state.published_version else publish_settings(session, tenant_id, user_id, settings)
