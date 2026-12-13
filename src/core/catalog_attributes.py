import json

from sqlalchemy import Text, case, cast, func, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from .utils.slug import create_canonical_attribute

ATTRIBUTE_STORAGE_COLUMNS = {"seller_attribute_overrides", "attribute_import_snapshot"}


def catalog_attributes(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def display_scalar(value):
    if isinstance(value, dict):
        for field in ("value_label_ru", "value", "value_slug"):
            label = value.get(field)
            if isinstance(label, (str, int, float)) and label != "":
                return label
    elif isinstance(value, (str, int, float)) and value != "":
        return value
    return None


def display_attribute(value):
    if isinstance(value, list):
        return [label for item in value if (label := display_scalar(item)) is not None] or None
    return display_scalar(value)


def catalog_specifications(attributes):
    return {name: label for name, value in attributes.items() if (label := display_attribute(value)) is not None}


def edited_attribute(previous, value):
    if type(display_attribute(previous)) is type(value) and display_attribute(previous) == value:
        return previous
    if not isinstance(value, str):
        return value
    canonical = create_canonical_attribute(value)
    if not canonical["value_slug"]:
        return value
    if isinstance(previous, dict) and display_scalar(previous) is not None:
        canonical = {**previous, **canonical}
        if "value" in previous:
            canonical["value"] = value
    return canonical


def imported_attributes(incoming, overrides):
    """Apply seller values to the incoming snapshot. JSON null marks a deleted key."""
    incoming_json = cast(incoming, JSONB)
    empty = cast({}, JSONB)
    source = case((func.jsonb_typeof(incoming_json) == "object", incoming_json), else_=empty)
    entries = func.jsonb_each(overrides).table_valued("key", "value")
    deleted = (
        select(func.array_agg(entries.c.key))
        .where(func.jsonb_typeof(entries.c.value) == "null")
        .scalar_subquery()
    )
    merged = source.op("||")(overrides).self_group().op("-")(func.coalesce(deleted, cast([], ARRAY(Text))))
    return case((overrides == empty, incoming), else_=cast(merged, incoming.type))
