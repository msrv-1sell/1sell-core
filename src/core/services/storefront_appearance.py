"""Versioned storefront presentation and publication checks."""

from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import text

from ..media_client import get_media_client
from ..media_scope import lock_media_store, managed_media_key, owns_media_key
from .seller_memberships import seller_error

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
ImageURL = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]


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

    @model_validator(mode="after")
    def unique_navigation(self):
        if len({link.target for link in self.navigation}) != len(self.navigation):
            raise ValueError("Navigation targets must be unique")
        return self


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


class AppearanceState(BaseModel):
    draft_version: UUID | None = None
    draft: Appearance | None = None
    published_version: UUID | None = None
    published: Appearance | None = None
    history: list[Publication] = Field(default_factory=list)


class PublicAppearance(BaseModel):
    version: UUID | None = None
    settings: Appearance | None = None


def configuration_lock(session, tenant_id: str) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": f"1sell:appearance:{tenant_id}"})


def read_state(session, tenant_id: str) -> AppearanceState:
    row = session.execute(text("""
        SELECT a.draft_version, a.draft, a.published_version, p.settings AS published
        FROM storefront_appearance AS a
        LEFT JOIN storefront_appearance_publications AS p
          ON p.tenant_id = a.tenant_id AND p.version = a.published_version
        WHERE a.tenant_id = :tenant
    """), {"tenant": tenant_id}).mappings().one_or_none()
    if row is None:
        return AppearanceState()
    history = session.execute(text("""
        SELECT version, published_at FROM storefront_appearance_publications
        WHERE tenant_id = :tenant ORDER BY published_at DESC, version LIMIT 20
    """), {"tenant": tenant_id}).mappings().all()
    return AppearanceState(**row, history=[Publication(**entry) for entry in history])


def read_published(session, tenant_id: str) -> PublicAppearance:
    row = session.execute(text("""
        SELECT p.version, p.settings FROM storefront_appearance AS a
        JOIN storefront_appearance_publications AS p ON p.tenant_id = a.tenant_id AND p.version = a.published_version
        WHERE a.tenant_id = :tenant
    """), {"tenant": tenant_id}).mappings().one_or_none()
    published = PublicAppearance(**row) if row else PublicAppearance()
    if published.settings == Appearance():
        published.settings = None
    return published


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


def save_draft(session, tenant_id: str, change: DraftChange) -> AppearanceState:
    configuration_lock(session, tenant_id)
    state = read_state(session, tenant_id)
    if state.draft_version != change.expected_draft_version:
        raise seller_error(409, "appearance_draft_changed")
    lock_media_store(session, tenant_id)
    settings = change.settings.model_copy(update={
        "accent": change.settings.accent.lower(),
        "logo_url": normalize_media(tenant_id, change.settings.logo_url),
        "cover_url": normalize_media(tenant_id, change.settings.cover_url),
    })
    if state.draft == settings:
        return state
    session.execute(text("""
        INSERT INTO storefront_appearance (tenant_id, draft_version, draft)
        VALUES (:tenant, :version, CAST(:settings AS jsonb))
        ON CONFLICT (tenant_id) DO UPDATE SET draft_version = excluded.draft_version, draft = excluded.draft
    """), {"tenant": tenant_id, "version": uuid4(), "settings": settings.model_dump_json()})
    return read_state(session, tenant_id)


def _publish(session, tenant_id: str, user_id: int, settings: Appearance) -> AppearanceState:
    version = uuid4()
    session.execute(text("""
        INSERT INTO storefront_appearance_publications (tenant_id, version, settings, published_by)
        VALUES (:tenant, :version, CAST(:settings AS jsonb), :user)
    """), {"tenant": tenant_id, "version": version, "settings": settings.model_dump_json(), "user": user_id})
    session.execute(text("""
        UPDATE storefront_appearance SET published_version = :version WHERE tenant_id = :tenant
    """), {"tenant": tenant_id, "version": version})
    return read_state(session, tenant_id)


def publish_draft(session, tenant_id: str, user_id: int, command: PublishDraft) -> AppearanceState:
    configuration_lock(session, tenant_id)
    state = read_state(session, tenant_id)
    if (state.draft_version != command.draft_version or state.published_version != command.expected_published_version
            or state.draft is None):
        raise seller_error(409, "appearance_version_changed")
    return state if state.published == state.draft else _publish(session, tenant_id, user_id, state.draft)


def restore(session, tenant_id: str, user_id: int, command: RestoreAppearance) -> AppearanceState:
    configuration_lock(session, tenant_id)
    state = read_state(session, tenant_id)
    if state.published_version != command.expected_published_version:
        raise seller_error(409, "appearance_version_changed")
    if command.target_version == state.published_version:
        return state
    settings = Appearance()
    if command.target_version is not None:
        snapshot = session.scalar(text("""
            SELECT settings FROM storefront_appearance_publications WHERE tenant_id = :tenant AND version = :version
        """), {"tenant": tenant_id, "version": command.target_version})
        if snapshot is None:
            raise seller_error(404, "appearance_version_not_found")
        settings = Appearance.model_validate(snapshot)
    return _publish(session, tenant_id, user_id, settings)
