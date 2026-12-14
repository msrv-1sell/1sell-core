"""Project validation failures onto public error codes and schema paths."""

from collections.abc import Mapping, Sequence
from types import UnionType
from typing import Annotated, Union, get_args, get_origin

from pydantic import AliasChoices, BaseModel
from pydantic_core import ErrorType

_MESSAGES = {
    "missing": "Field required",
    "extra_forbidden": "Extra inputs are not permitted",
    "json_invalid": "Invalid JSON",
    "string_type": "Input should be a valid string",
    "string_too_short": "String is too short",
    "string_too_long": "String is too long",
    "string_pattern_mismatch": "String does not match the required format",
    "int_parsing": "Input should be a valid integer",
    "int_type": "Input should be a valid integer",
    "float_parsing": "Input should be a valid number",
    "float_type": "Input should be a valid number",
    "list_type": "Input should be a valid list",
    "dict_type": "Input should be a valid object",
    "literal_error": "Input is not an allowed value",
    "enum": "Input is not an allowed value",
    "invoice_datetime": "Send an ISO 8601 date and time with a timezone",
    "invoice_plan": "A hosting invoice requires a paid plan",
    "invoice_period": "period_start must precede period_end",
}
_TYPES = frozenset(get_args(ErrorType)) | _MESSAGES.keys()


def _next_part(schema, part):
    if isinstance(schema, dict):
        if part in schema:
            return part, schema[part]
        return None
    origin = get_origin(schema)
    args = get_args(schema)
    if origin is Annotated:
        return _next_part(args[0], part)
    if origin in (Union, UnionType):
        matches = [match for option in args if (match := _next_part(option, part)) is not None]
        return next((match for match in matches if match[0] != "*"), matches[0] if matches else None)
    if origin in (list, tuple, set, frozenset, Sequence) and type(part) is int and part >= 0:
        item = args[0] if args else None
        if origin is tuple and len(args) > 1 and args[-1] is not Ellipsis and part < len(args):
            item = args[part]
        return part, item
    if origin in (dict, Mapping):
        return "*", args[1] if args else None
    if isinstance(schema, type) and issubclass(schema, BaseModel):
        if schema.__pydantic_root_model__:
            return _next_part(schema.model_fields["root"].annotation, part)
        for name, field in schema.model_fields.items():
            alias = field.validation_alias
            aliases = alias.choices if isinstance(alias, AliasChoices) else (alias,)
            if part == name or part in aliases:
                return part, field.annotation
    return None


def _public_location(location, schema, error_type):
    # The integer for invalid JSON is a parser offset, not a value from the body.
    if error_type == "json_invalid" and len(location) == 2 and location[0] == "body" and type(location[1]) is int:
        return list(location)
    result = []
    for index, part in enumerate(location):
        if (type(part) not in (str, int)
                or (error_type == "extra_forbidden" and index == len(location) - 1)
                or (match := _next_part(schema, part)) is None):
            # Unrecognised input keys (including nested extra fields) are private.
            result.append("*")
            break
        label, schema = match
        result.append(label)
    return result


def public_validation_errors(errors, schema):
    result = []
    for error in errors:
        error_type = error.get("type")
        if not isinstance(error_type, str) or error_type not in _TYPES:
            error_type = "value_error"
        result.append({
            "type": error_type,
            "loc": _public_location(error.get("loc", ()), schema, error_type),
            "msg": _MESSAGES.get(error_type, "Invalid value"),
        })
    return result


def public_batch_replay(result, model):
    # Rows cached before this change may still contain the original validation input.
    for item in result.get("errors") or []:
        details = item.get("details")
        if details and "errors" in details:
            item["details"] = {"errors": public_validation_errors(details["errors"], model)}
    return result
