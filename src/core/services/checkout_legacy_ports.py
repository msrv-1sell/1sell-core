"""Resolve historic checkout ports from an operator-installed deployment manifest."""

from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import entry_points, version
import json
import os
from pathlib import Path
import re
import stat

from pydantic import BaseModel, ConfigDict, Field, model_validator


CONTRACT = "checkout-legacy/v1"
CONFIG_ENV = "CHECKOUT_LEGACY_TRANSPORTS_V1_FILE"
MAX_MANIFEST_BYTES = 16_384
ROLES = {"payment", "shipping"}
COMMON_METHODS = ("parse_write", "parse_settings", "parse_operator_settings",
                  "make_client", "offer_ids", "public_settings", "check")
ROLE_METHODS = {
    "payment": ("receipt_config", "format_payment_receipt", "project_receipt_lines",
                "format_refund_receipt", "registration", "retry_window", "status_after_create", "read_failure",
                "accepts_currency", "validate_refund_amount", "allocate_refund"),
    "shipping": ("packages", "quote", "format_dispatch", "prepare_order", "pickup_selection",
                 "observe_shipment", "stage_advances", "is_terminal", "can_cancel", "can_label",
                 "cancellation_complete", "project_order_shipping"),
}
ENV_KEYS = {"enabled", "operator_settings", "single_tenant", "single_shop", "single_secret",
            "single_return_url", "reconcile", "itemized", "transport_mode"}


class LegacyPortUnavailable(ValueError):
    def __init__(self):
        super().__init__("checkout_legacy_port_unavailable")


class PortPin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str = Field(pattern=r"^(payment|shipping)$")
    adapter_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    persisted_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    distribution: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+(?:[a-z0-9.-]{1,24})?$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    native_distribution: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    native_version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+(?:[a-z0-9.-]{1,24})?$")
    environment: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_environment(self):
        if self.environment.keys() - ENV_KEYS or any(
            not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", name) for name in self.environment.values()
        ):
            raise ValueError("Invalid checkout environment binding")
        return self

    def env(self, name, default=""):
        variable = self.environment.get(name)
        return os.getenv(variable, default) if variable else default


class _Deployment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    contract: str = Field(pattern=r"^checkout-legacy/v1$")
    ports: list[PortPin] = Field(max_length=32)
    defaults: dict[str, str]

    @model_validator(mode="after")
    def validate_routes(self):
        by_adapter = {(pin.kind, pin.adapter_id) for pin in self.ports}
        by_record = {(pin.kind, pin.persisted_id) for pin in self.ports}
        if (len(by_adapter) != len(self.ports) or len(by_record) != len(self.ports)
                or self.defaults.keys() - ROLES or not self.defaults.items() <= by_adapter):
            raise ValueError("Ambiguous historical checkout route")
        if any(current.kind == other.kind and current.adapter_id == other.persisted_id
               and current != other for current in self.ports for other in self.ports):
            raise ValueError("Ambiguous historical checkout identifier")
        return self


@dataclass(frozen=True)
class LoadedPort:
    pin: PortPin
    adapter: object


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate manifest property")
        result[key] = value
    return result


@lru_cache(maxsize=32)
def _parse(content):
    return _Deployment.model_validate(json.loads(content, object_pairs_hook=_unique_pairs))


def deployment():
    configured = os.getenv(CONFIG_ENV)
    if not configured:
        return None
    path = Path(configured)
    if not path.is_absolute():
        raise LegacyPortUnavailable()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            props = os.fstat(fd)
            if (not stat.S_ISREG(props.st_mode) or props.st_mode & 0o022 or props.st_uid not in {0, os.geteuid()}
                    or not 1 <= props.st_size <= MAX_MANIFEST_BYTES):
                raise ValueError("Manifest permissions invalid")
            content = stream.read(MAX_MANIFEST_BYTES + 1)
        if len(content) > MAX_MANIFEST_BYTES:
            raise ValueError("Manifest too large")
        return _parse(content)
    except (OSError, ValueError, RecursionError):
        raise LegacyPortUnavailable() from None


def configured_pins(kind):
    config = deployment()
    return tuple(pin for pin in config.ports if pin.kind == kind) if config is not None else ()


def pin_for(kind, identifier=None, *, persisted=False):
    config = deployment()
    if config is None:
        return None
    if identifier is None:
        if persisted:
            return None
        identifier = config.defaults.get(kind)
    return next((pin for pin in config.ports if pin.kind == kind and
                 identifier == (pin.persisted_id if persisted else pin.adapter_id)), None)


def kind_for(identifier):
    config = deployment()
    if config is None:
        return None
    matches = {pin.kind for pin in config.ports if pin.adapter_id == identifier}
    return next(iter(matches)) if len(matches) == 1 else None


def _distribution(name):
    return re.sub(r"[-_.]+", "-", name).lower()


@lru_cache(maxsize=32)
def _load(serialized):
    pin = PortPin.model_validate_json(serialized)
    try:
        group = f"onesell.checkout.legacy.{pin.kind}.v1"
        matches = [point for point in entry_points(group=group, name=pin.adapter_id)
                   if point.dist is not None and point.dist.version == pin.version
                   and _distribution(point.dist.metadata["Name"]) == _distribution(pin.distribution)]
        if len(matches) != 1 or version(pin.native_distribution) != pin.native_version:
            raise ValueError("Missing or ambiguous legacy port")
        adapter = matches[0].load()()
        manifest = adapter.manifest()
        expected = {"contract": CONTRACT, "kind": pin.kind, "adapter_id": pin.adapter_id,
                    "adapter_version": pin.version, "native_distribution": pin.native_distribution,
                    "native_version": pin.native_version, "revision": "0.1.47"}
        if any(manifest.get(key) != value for key, value in expected.items()) or not all(
            callable(getattr(adapter, method, None)) for method in (*COMMON_METHODS, *ROLE_METHODS[pin.kind])
        ):
            raise ValueError("Legacy port does not implement pinned interface")
    except Exception:
        raise LegacyPortUnavailable() from None
    return LoadedPort(pin, adapter)


def legacy_port(kind, identifier=None, *, persisted=False):
    pin = pin_for(kind, identifier, persisted=persisted)
    if pin is None or pin.env("transport_mode", "external") != "external":
        raise LegacyPortUnavailable()
    return _load(pin.model_dump_json())
