"""Read the storefront catalog bundled from 1sell-registry."""

import json
from functools import lru_cache
from pathlib import Path
import re
import unicodedata
from typing import Literal

from jsonschema import Draft202012Validator

DATA = Path(__file__).resolve().parents[1] / "data"
COMPATIBILITY = "appearance-v1"
STOREFRONT_ID = r"^[a-z][a-z0-9-]{2,63}$"
STOREFRONT_VERSION = r"^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)$"
Layout = Literal["standard", "editorial"]

# Keep the publisher's plain-text lint alongside the bundled schema.
_PUNCTUATION = frozenset(" .,!?'-+&\"·–—‑«»“”’")
_UNSAFE = re.compile(
    r"\b[\w-]+[.][^\W\d_]{2,}\b|\b(?:password|passwd|secret|token|bearer|api[-_ ]?key|пароль|токен)\b"
    r"|\b(?:sk|pk|ghp|github[-_]pat|xox[bp])[-_]|\b[A-Za-z0-9_-]{32,}\b",
    re.IGNORECASE,
)


class CatalogUnavailable(ValueError):
    pass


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
        snapshot = _read_json(path)
        schema = _read_json(DATA / "storefronts.schema.json")
        if not Draft202012Validator(schema).is_valid(snapshot) or type(snapshot["schema_version"]) is not int:
            raise CatalogUnavailable("Invalid storefront catalog schema")
        seen = set()
        for card in snapshot["items"]:
            if card["id"] in seen:
                raise CatalogUnavailable("Duplicate storefront catalog ID")
            seen.add(card["id"])
            if not (re.fullmatch(STOREFRONT_ID, card["id"]) and
                    re.fullmatch(STOREFRONT_VERSION, card["version"])):
                raise CatalogUnavailable("Invalid storefront catalog ID or version")
            if card["preset"] is not None and len(card["preset"]["accent"]) != 7:
                raise CatalogUnavailable("Invalid storefront catalog accent")
            labels = [card["publisher"], card["license"], *card["name"].values(), *card["description"].values()]
            if not all(map(_safe_text, labels)):
                raise CatalogUnavailable("Invalid storefront catalog display text")
    except (OSError, ValueError, RecursionError) as exc:
        if isinstance(exc, CatalogUnavailable):
            raise
        raise CatalogUnavailable("Cannot read bundled storefront catalog") from None
    return snapshot


@lru_cache(maxsize=1)
def snapshot() -> dict:
    return load_snapshot(DATA / "storefronts.json")


def selectable_preset(storefront_id: str | None, version: str | None) -> dict | None:
    if storefront_id is None or version is None:
        return None
    for card in snapshot()["items"]:
        if (card["id"] == storefront_id and card["version"] == version
                and card["kind"] == "template" and card["compatibility"] == COMPATIBILITY
                and card["distribution"] in {"builtin", "community"}):
            return card["preset"]
    return None
