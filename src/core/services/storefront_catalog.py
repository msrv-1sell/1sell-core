"""Read the storefront catalog bundled from 1sell-registry."""

import json
from functools import lru_cache
from pathlib import Path
import re
import unicodedata
from typing import Literal

from jsonschema import Draft202012Validator

from ..db import session_scope
from ..versions import APPEARANCE_COMPATIBILITY
from . import storefront_entitlements as entitlements
from . import saas_extension_enrollment as hosted, saas_extension_verifier as verifier

DATA = Path(__file__).resolve().parents[1] / "data"
COMPATIBILITY = APPEARANCE_COMPATIBILITY
STOREFRONT_ID = r"^[a-z][a-z0-9-]{2,63}$"
STOREFRONT_VERSION = r"^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)$"
Layout = Literal["standard", "editorial"]
_POLICY_TEXT_FIELDS = ("additional_data", "on_switch", "on_expiry", "retention", "export_instructions")

# Keep the publisher's plain-text lint alongside the bundled schema.
_PUNCTUATION = frozenset(" .,!?'-+&\"·–—‑«»“”’")
_UNSAFE = re.compile(
    r"\b[\w-]+[.][^\W\d_]{2,}\b|\b(?:password|passwd|secret|token|bearer|api[-_ ]?key|пароль|токен)\b"
    r"|\b(?:sk|pk|ghp|github[-_]pat|xox[bp])[-_]|\b[A-Za-z0-9_-]{32,}\b",
    re.IGNORECASE,
)


class CatalogUnavailable(ValueError):
    pass


_UNCHECKED_STUDIO = object()


class _StudioGrantRequired(Exception):
    pass


def with_studio_grant(tenant_id: str, operation):
    """Retry a Studio operation after obtaining the grant outside its transaction.

    The operation must resolve the template before writing or storing media. The
    retry repeats membership and version checks under the original write locks.
    """
    try:
        with session_scope(tenant_id=tenant_id) as session:
            return operation(session, _UNCHECKED_STUDIO)
    except _StudioGrantRequired:
        grant = hosted.runtime_grant(tenant_id, hosted.STUDIO)
    with session_scope(tenant_id=tenant_id) as session:
        return operation(session, grant)


def _studio_allowed(session, tenant_id: str, grant) -> bool:
    if grant is _UNCHECKED_STUDIO:
        raise _StudioGrantRequired
    return hosted.runtime_allowed(session, tenant_id, hosted.STUDIO, grant)


def _unique_object(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise CatalogUnavailable("Duplicate member in storefront catalog JSON")
        values[key] = value
    return values


def _reject_constant(_value):
    raise CatalogUnavailable("Invalid number in storefront catalog JSON")


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)


def _safe_text(value: str) -> bool:
    normalized = unicodedata.normalize("NFKC", value)
    return (value.isprintable() and value == value.strip() and not _UNSAFE.search(normalized)
            and all(char in _PUNCTUATION or unicodedata.category(char)[0] in "LMN" for char in normalized))


def load_snapshot(path: Path) -> dict:
    try:
        return _validate_snapshot(_read_json(path))
    except (OSError, ValueError, RecursionError) as exc:
        if isinstance(exc, CatalogUnavailable):
            raise
        raise CatalogUnavailable("Cannot read bundled storefront catalog") from None


def _validate_snapshot(snapshot: dict) -> dict:
    schema = _read_json(DATA / "storefronts.schema.json")
    if not Draft202012Validator(schema).is_valid(snapshot) or type(snapshot["schema_version"]) is not int:
        raise CatalogUnavailable("Invalid storefront catalog schema")
    seen = set()
    for card in snapshot["items"]:
        if card["id"] in seen:
            raise CatalogUnavailable("Duplicate storefront catalog ID")
        seen.add(card["id"])
        if not (re.fullmatch(STOREFRONT_ID, card["id"]) and re.fullmatch(STOREFRONT_VERSION, card["version"])):
            raise CatalogUnavailable("Invalid storefront catalog ID or version")
        if card["preset"] is not None and len(card["preset"]["accent"]) != 7:
            raise CatalogUnavailable("Invalid storefront catalog accent")
        labels = [card["publisher"], card["license"], *card["name"].values(), *card["description"].values()]
        if not all(map(_safe_text, labels)):
            raise CatalogUnavailable("Invalid storefront catalog display text")
    return snapshot


@lru_cache(maxsize=1)
def snapshot() -> dict:
    return load_snapshot(DATA / "storefronts.json")


def load_policy_snapshot(path: Path) -> dict:
    try:
        policy = _read_json(path)
        schema = _read_json(DATA / "storefront-policies.schema.json")
        if not Draft202012Validator(schema).is_valid(policy) or type(policy["schema_version"]) is not int:
            raise CatalogUnavailable("Invalid storefront policy schema")
        identities = {(item["id"], item["version"]) for item in policy["items"]}
        if len(identities) != len(policy["items"]):
            raise CatalogUnavailable("Duplicate storefront policy identity")
        if any(not _safe_text(value) for item in policy["items"]
               for field in _POLICY_TEXT_FIELDS for value in item[field].values()):
            raise CatalogUnavailable("Invalid storefront policy display text")
        return policy
    except (OSError, ValueError, RecursionError):
        raise CatalogUnavailable("Cannot read bundled storefront policies") from None


@lru_cache(maxsize=1)
def policy_snapshot() -> dict:
    return load_policy_snapshot(DATA / "storefront-policies.json")


def installed_commercial_card() -> dict | None:
    if not entitlements.configured():
        return None
    studio = next((card for card in snapshot()["items"] if card["id"] == entitlements.STOREFRONT_ID
                   and card["kind"] == "template" and card["distribution"] == "commercial"), None)
    if studio is None:
        return None
    try:
        contents = entitlements.configured_card()
        if contents is None:
            return studio
        card = json.loads(contents.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        _validate_snapshot({"schema_version": 1, "items": [card]})
        if (card["publisher"] not in {studio["publisher"], entitlements.LEGACY_CARD_PUBLISHER}
                or any(card[field] != studio[field] for field in ("id", "distribution", "kind", "compatibility"))):
            return None
        if card == studio or (entitlements.card_digest(card) == entitlements.LEGACY_1_0_0_CARD
                              and entitlements.card_digest(studio) == entitlements.PREVIEW_1_0_0_CARD):
            return studio
        if tuple(map(int, card["version"].split("."))) > tuple(map(int, studio["version"].split("."))):
            return card
    except (OSError, ValueError, RecursionError):
        pass
    return None


def seller_snapshot(tenant_id: str, *, session=None, studio_grant=None) -> dict:
    bundled = snapshot()
    if session is not None and verifier.enabled():
        return {**bundled, "items": [
            {**card, "selectable": _studio_allowed(session, tenant_id, studio_grant)}
            if card["id"] == entitlements.STOREFRONT_ID and card["version"] == "1.0.0" else card
            for card in bundled["items"]
        ]}
    if not entitlements.configured():
        return bundled
    installed = installed_commercial_card()
    cards = []
    for card in bundled["items"]:
        if card["kind"] == "template" and card["distribution"] == "commercial":
            candidate = installed if card["id"] == entitlements.STOREFRONT_ID else None
            card = {**(candidate or card), "selectable": candidate is not None and entitlements.allows(tenant_id, candidate)}
        cards.append(card)
    return {**bundled, "items": cards}


def selectable_preset(
    storefront_id: str | None, version: str | None, *, tenant_id: str | None = None, session=None, studio_grant=None,
) -> dict | None:
    if storefront_id is None or version is None:
        return None
    for card in snapshot()["items"]:
        if (card["id"] == storefront_id and card["version"] == version
                and card["kind"] == "template" and card["compatibility"] == COMPATIBILITY
                and card["distribution"] in {"builtin", "community"}):
            return card["preset"]
    if tenant_id is not None and storefront_id == entitlements.STOREFRONT_ID:
        if session is not None and verifier.enabled() and version == "1.0.0":
            card = next((card for card in snapshot()["items"] if card["id"] == storefront_id
                         and card["version"] == version and card["kind"] == "template"
                         and card["distribution"] == "commercial"), None)
            if card is not None and _studio_allowed(session, tenant_id, studio_grant):
                return card["preset"]
        card = installed_commercial_card()
        if card is not None and card["version"] == version and entitlements.allows(tenant_id, card):
            return card["preset"]
    return None
