"""Load only explicitly approved installed checkout adapters and validate their wire."""

import json
import os
import re
from importlib.metadata import entry_points
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, StringConstraints, model_validator

CONTRACT = "checkout-adapter/v1"
PAYMENT_MARKER = "checkout_adapter_v1"
PAYMENT_NOTIFICATION = "payment.notification-verify"
Kind = Literal["payment", "shipping"]
ID = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
Version = Annotated[str, StringConstraints(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+(?:[a-z0-9.-]{1,24})?$")]
Country = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
Money = Annotated[str, StringConstraints(pattern=r"^(?:0|[1-9][0-9]{0,9})(?:\.[0-9]{1,6})?$")]
Label = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Reference = Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"^[!-~]+$")]

METHODS = {
    "payment": {"payment.start": "start_payment", "payment.lookup": "lookup_payment"},
    "shipping": {"shipping.quote": "quote_shipping", "shipping.create": "create_shipment", "shipping.lookup": "lookup_shipment"},
}


OPTIONAL = {
    "payment": {
        "payment.minor-units": (), "payment.cancel": ("cancel_payment",),
        "payment.refund": ("start_refund", "lookup_refund"),
        "payment.partial-refund": (), "payment.refund.partial": (), "payment.receipt": (),
        "payment.fiscal-documents": ("fiscal_policy",),
        "payment.fiscal-settlement": ("issue_fiscal_document", "lookup_fiscal_document"),
        "payment.fiscal-delivery-observation": (),
        PAYMENT_NOTIFICATION: ("payment_notification_binding", "verify_payment_notification"),
    },
    "shipping": {
        "shipping.parcels": (), "shipping.eta": (), "shipping.split": (),
        "shipping.tracking": ("lookup_shipment",), "shipping.cancel": ("cancel_shipment",),
        "shipping.label": ("label",),
        "shipping.cancel-async": ("start_shipment_action", "lookup_shipment_action"),
        "shipping.label-async": ("start_shipment_action", "lookup_shipment_action", "label"),
    },
}
PARTIAL_REFUND = {"payment.partial-refund", "payment.refund.partial"}
MERCHANT_QUOTE = "shipping.merchant-quote"
FISCAL_DOCUMENTS = "payment.fiscal-documents"
FISCAL_SETTLEMENT = "payment.fiscal-settlement"
FISCAL_DELIVERY_OBSERVATION = "payment.fiscal-delivery-observation"


class AdapterError(ValueError):
    pass

def _configured_scales():
    try:
        values = json.loads(os.getenv("CHECKOUT_ADAPTERS_V1_CURRENCY_SCALES", "{}"))
    except (ValueError, RecursionError):
        return {}
    return values if isinstance(values, dict) else {}


def scale(currency):
    places = _configured_scales().get(currency)
    if type(places) is not int or not 0 <= places <= 2:
        raise AdapterError("checkout_adapter_currency_scale_unavailable")
    return places


def settings_currency_scales(manifests):
    declared = {currency for manifest in manifests for currency in manifest.currencies}
    return {currency: value for currency, value in _configured_scales().items()
            if currency in declared and type(value) is int and value in {0, 2}}


def money(value, places):
    precise = Decimal(value)
    rounded = precise.quantize(Decimal(1).scaleb(-places))
    if rounded != precise or isinstance(value, str) and f"{rounded:.{places}f}" != value:
        raise AdapterError("checkout_adapter_currency_mismatch")
    return f"{rounded:.{places}f}"



class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)


class MinorMoney(Wire):
    currency: Currency
    minor_units: Annotated[StrictInt, Field(ge=0, le=999_999_999_999)]


class ClientMoney(MinorMoney):
    scale: Annotated[StrictInt, Field(ge=0, le=2)]


def client_money(currency, minor, places):
    return ClientMoney(currency=currency, minor_units=minor, scale=places).model_dump()


def minor_amount(value, places):
    return int(Decimal(money(value, places)).scaleb(places))


def money_view(currency, minor):
    return MinorMoney(currency=currency, minor_units=minor).model_dump()


def payment_wire_result(raw, validator, expected, places):
    normalized = dict(raw)
    if "money" in expected:
        observed = MinorMoney.model_validate(normalized.pop("money")).model_dump()
        if {"amount", "currency"} & normalized.keys() or observed != expected["money"]:
            raise AdapterError("checkout_adapter_currency_mismatch")
        normalized["currency"] = observed["currency"]
        normalized["amount"] = format(Decimal(observed["minor_units"]).scaleb(-places), f".{places}f")
        marker = normalized.get("receipt_status")
        if marker not in {None, "pending", "registered", "failed"}:
            raise AdapterError("checkout_adapter_receipt_invalid")
        normalized["receipt_status"] = {"registered": "succeeded", "failed": "cancelled"}.get(marker, marker)
    return validator.model_validate(normalized)


class Setting(Wire):
    id: ID
    title: Label
    type: Literal["text", "secret", "integer", "boolean", "select"]
    required: StrictBool
    values: list[Label] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def valid_choices(self):
        if bool(self.values) != (self.type == "select") or len(set(self.values)) != len(self.values):
            raise ValueError("Invalid setting choices")
        return self


class Method(Wire):
    id: ID
    title: Label
    delivery_mode: Literal["pickup_point", "door"] | None = None


class Manifest(Wire):
    contract: Literal["checkout-adapter/v1"]
    kind: Kind
    adapter_id: ID
    adapter_version: Version
    title: Label
    mode: Literal["test"] = "test"
    capabilities: list[str] = Field(min_length=2, max_length=16)
    countries: list[Country] = Field(min_length=1, max_length=100)
    currencies: list[Currency] = Field(min_length=1, max_length=100)
    methods: list[Method] = Field(min_length=1, max_length=30)
    fields: list[Setting] = Field(max_length=32)
    redirect_hosts: list[Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]$")]] = Field(default_factory=list, max_length=25)

    @model_validator(mode="after")
    def consistent(self):
        flags = set(self.capabilities)
        required = set(METHODS[self.kind])
        supported = required | set(OPTIONAL[self.kind])
        if MERCHANT_QUOTE in flags:
            required = {"shipping.quote", MERCHANT_QUOTE}
            supported = required | {"shipping.eta"}
            if self.kind != "shipping" or len(self.methods) != 1 or (
                self.methods[0].id, self.methods[0].delivery_mode
            ) != ("door", "door"):
                raise ValueError("Invalid merchant delivery method")
        if (not required <= flags <= supported or len(flags) != len(self.capabilities)
                or len({method.id for method in self.methods}) != len(self.methods)
                or len({field.id for field in self.fields}) != len(self.fields)):
            raise ValueError("Invalid or unsupported capability set")
        if PARTIAL_REFUND.intersection(self.capabilities) and "payment.refund" not in self.capabilities:
            raise ValueError("Partial refunds require refund capability")
        if FISCAL_DOCUMENTS in flags and "payment.minor-units" not in flags:
            raise ValueError("Fiscal documents require minor-unit money")
        if flags.intersection({FISCAL_SETTLEMENT, FISCAL_DELIVERY_OBSERVATION}) and FISCAL_DOCUMENTS not in flags:
            raise ValueError("Fiscal settlement and delivery observation require fiscal documents")
        if self.kind == "payment" and any(method.delivery_mode is not None for method in self.methods):
            raise ValueError("Invalid method delivery mode")
        if "shipping.split" in self.capabilities and "shipping.parcels" not in self.capabilities:
            raise ValueError("Shipment splits require parcel capability")
        if self.redirect_hosts and (self.kind != "payment" or len(set(self.redirect_hosts)) != len(self.redirect_hosts)):
            raise ValueError("Invalid redirect hosts")
        if any(not label.isprintable() for label in [self.title, *(m.title for m in self.methods), *(f.title for f in self.fields)]):
            raise ValueError("Invalid display label")
        return self


ReceiptStatus = Literal["pending", "succeeded", "cancelled"]


class FiscalPolicy(Wire):
    mode: Literal["off", "sale", "prepayment_and_settlement"]


class FiscalObservation(Wire):
    document_id: UUID
    registration_status: Literal["unknown", "pending", "registered", "failed"]
    delivery_status: Literal["unknown", "pending", "delivered", "failed"]
    fiscal_external_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")] | None = None


class RefundResult(Wire):
    status: Literal["pending", "succeeded", "failed", "unknown"]
    amount: Money
    currency: Currency
    external_id: Reference | None = None
    receipt_status: ReceiptStatus | None = None


def payment_redirect_host(value):
    try:
        url = urlsplit(value)
        if (url.scheme == "https" and url.hostname and url.port in (None, 443) and not url.username and not url.password
                and not any(char.isspace() or ord(char) < 32 or char == "\\" for char in value)):
            return url.hostname
    except ValueError:
        pass
    return None


class PaymentResult(Wire):
    status: Literal["pending", "succeeded", "failed", "cancelled", "unknown"]
    amount: Money
    currency: Currency
    external_id: Reference | None = None
    redirect_url: Annotated[str, Field(max_length=2048)] | None = None
    receipt_status: ReceiptStatus | None = None

    @model_validator(mode="after")
    def consistent(self):
        if self.status not in {"unknown", "failed"} and self.external_id is None:
            raise ValueError("Missing external payment identifier")
        if self.redirect_url is not None and (self.status != "pending" or payment_redirect_host(self.redirect_url) is None):
            raise ValueError("Invalid checkout redirect")
        return self


class PickupPoint(Wire):
    id: Reference
    label: Label
    address: Annotated[str, Field(min_length=1, max_length=256)]


class ShipmentMass(Wire):
    parcel_id: ID
    gross_g: Annotated[StrictInt, Field(ge=1)]
    volumetric_g: Annotated[StrictInt, Field(ge=1)]
    chargeable_g: Annotated[StrictInt, Field(ge=1)]


class ShippingQuote(Wire):
    quote_ref: Reference
    amount: Money
    currency: Currency
    expires_at: AwareDatetime
    min_days: Annotated[StrictInt, Field(ge=0, le=365)]
    max_days: Annotated[StrictInt, Field(ge=0, le=365)]
    volumetric_g: dict[ID, Annotated[StrictInt, Field(ge=1, le=100_000_000)]] = Field(default_factory=dict, max_length=100)
    points: list[PickupPoint] = Field(default_factory=list, max_length=100)


def shipping_quote(raw, *, capabilities, currency, places, parcels):
    normalized = dict(raw)
    if "money" in normalized:
        reported = MinorMoney.model_validate(normalized.pop("money"))
        if {"amount", "currency"} & normalized.keys() or reported.currency != currency:
            raise AdapterError("checkout_adapter_currency_mismatch")
        normalized["amount"] = format(Decimal(reported.minor_units).scaleb(-places), f".{places}f")
        normalized["currency"] = currency
    masses = []
    if "shipping.eta" in capabilities:
        eta = normalized.pop("eta")
        if not isinstance(eta, dict) or set(eta) != {"min_days", "max_days"} or eta.keys() & normalized.keys():
            raise AdapterError("shipping_quote_invalid_result")
        normalized.update(eta)
    if "shipping.parcels" in capabilities:
        expected = {p["id"]: p["gross_weight_g"] for p in parcels}
        masses = [ShipmentMass.model_validate(mass) for mass in normalized.pop("masses", [])]
        if len(masses) != len(expected) or {m.parcel_id: m.gross_g for m in masses} != expected:
            raise AdapterError("shipping_quote_invalid_result")
        if any(m.chargeable_g < m.gross_g for m in masses) or "volumetric_g" in normalized:
            raise AdapterError("shipping_quote_invalid_result")
        normalized["volumetric_g"] = {m.parcel_id: m.volumetric_g for m in masses}
    return ShippingQuote.model_validate(normalized), [mass.model_dump() for mass in masses]


class ShipmentResult(Wire):
    status: Literal["pending", "created", "in_transit", "delivered", "failed", "cancelled", "unknown"]
    external_id: Reference | None = None
    tracking_number: Reference | None = None
    parcel_ids: list[ID] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def consistent(self):
        if self.status in {"created", "in_transit", "delivered"} and self.external_id is None:
            raise ValueError("Missing external shipment identifier")
        return self


ShipmentAction = Literal["cancel", "label"]
ShipmentActionStatus = Literal["pending", "succeeded", "failed", "unknown"]


class ShipmentActionResult(Wire):
    operation_id: UUID
    status: ShipmentActionStatus
    action_ref: Reference | None = None


def enabled():
    return os.getenv("CHECKOUT_ADAPTERS_V1") == "1"


class AgentChoice(Wire):
    profile_id: UUID
    profile_version: UUID
    method_id: ID


def agent_choice(tenant, currency):
    if not enabled():
        return None
    raw = os.getenv("CHECKOUT_ADAPTERS_V1_AGENT_CHOICES", "")
    if not raw:
        return None
    try:
        by_tenant = json.loads(raw)
        if not isinstance(by_tenant, dict):
            raise ValueError("Invalid agent profile settings")
        if tenant not in by_tenant:
            return None
        return AgentChoice.model_validate(by_tenant[tenant][currency])
    except (ValueError, KeyError, TypeError, RecursionError):
        raise AdapterError("checkout_adapter_profile_unavailable") from None


def _allowlist():
    raw = os.getenv("CHECKOUT_ADAPTERS_V1_INSTALLED", "")
    if len(raw) > 16384:
        return set()
    return {entry.strip() for entry in raw.split(",") if entry.strip()}


def installed(kind: Kind, adapter_id: str, version: str):
    if not enabled() or f"{kind}:{adapter_id}@{version}" not in _allowlist():
        raise AdapterError("checkout_adapter_unavailable")
    matches = [ep for ep in entry_points(group=f"onesell.checkout.{kind}.v1", name=adapter_id)
               if ep.dist is not None and ep.dist.version == version]
    if len(matches) != 1:
        raise AdapterError("checkout_adapter_unavailable")
    try:
        adapter = matches[0].load()()
        manifest = Manifest.model_validate(adapter.manifest())
        optional = (method for flag, names in OPTIONAL[kind].items() if flag in manifest.capabilities for method in names)
        required = ("quote_shipping",) if MERCHANT_QUOTE in manifest.capabilities else METHODS[kind].values()
        if ((manifest.kind, manifest.adapter_id, manifest.adapter_version) != (kind, adapter_id, version)
                or not all(callable(getattr(adapter, method, None)) for method in ("check", *required, *optional))):
            raise ValueError("Invalid adapter entry point")
    except Exception:
        raise AdapterError("checkout_adapter_unavailable") from None
    return adapter, manifest


def allowed(tenant: str, kind: Kind, adapter_id: str):
    try:
        data = json.loads(os.getenv("CHECKOUT_ADAPTERS_V1_SHOPS", "{}"))
        permits = data.get(tenant, []) if isinstance(data, dict) else []
    except (ValueError, RecursionError):
        return False
    return isinstance(permits, list) and f"{kind}:{adapter_id}" in permits


def manifests(tenant: str):
    out = []
    for key in sorted(_allowlist()):
        match = re.fullmatch(r"(payment|shipping):([a-z][a-z0-9-]{0,62})@([0-9a-z.-]{1,48})", key)
        if match and allowed(tenant, match[1], match[2]):
            try:
                out.append(installed(*match.groups())[1])
            except AdapterError:
                continue
    return out


def check_fields(manifest, settings, secrets):
    for values, secret in ((settings, False), (secrets, True)):
        fields = {field.id: field for field in manifest.fields if (field.type == "secret") == secret}
        if values.keys() - fields.keys() or any(field.required and field.id not in values for field in fields.values()):
            raise AdapterError("checkout_adapter_invalid_settings")
        for name, value in values.items():
            field = fields[name]
            if field.type in {"secret", "text", "select"}:
                valid = isinstance(value, str) and 0 < len(value) <= 512 and value.isprintable()
                if field.type == "select":
                    valid &= value in field.values
            elif field.type == "integer":
                valid = type(value) is int and -2**31 <= value < 2**31
            else:
                valid = type(value) is bool
            if not valid:
                raise AdapterError("checkout_adapter_invalid_settings")
