"""Convert explicit catalog units and pack selected SKU into warehouse boxes."""

from decimal import Decimal, InvalidOperation
from typing import Annotated
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, model_validator
from sqlalchemy import literal_column, select, update
from sqlalchemy.dialects.postgresql import insert

from . import checkout_adapter_storage as storage, checkout_adapters as wire

Measure = Annotated[StrictInt, Field(ge=1, le=100_000_000)]
RULES = "checkout_packaging_rules"


class Size(wire.Wire):
    length_mm: Measure
    width_mm: Measure
    height_mm: Measure


class Metrics(Size):
    weight_g: Measure


class Box(wire.Wire):
    inner: Size
    outer: Size
    tare_g: Annotated[StrictInt, Field(ge=0, le=100_000_000)]
    max_gross_g: Measure

    @model_validator(mode="after")
    def dimensions(self):
        if (self.max_gross_g <= self.tare_g
                or any(getattr(self.inner, k) > getattr(self.outer, k) for k in Size.model_fields)):
            raise ValueError("Invalid packaging rule")
        return self


class Rules(wire.Wire):
    expected_version: UUID | None
    origin: Annotated[str, Field(min_length=1, max_length=255)]
    warehouse_id: wire.ID
    inner: Size | None = None
    outer: Size | None = None
    tare_g: Annotated[StrictInt, Field(ge=0, le=100_000_000)] | None = None
    max_gross_g: Measure | None = None
    boxes: list[Box] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def valid(self):
        if self.warehouse_id != "main" or not self.origin.isprintable():
            raise ValueError("Invalid warehouse")
        legacy = self.model_dump(include=set(Box.model_fields))
        if self.boxes:
            if any(value is not None for value in legacy.values()):
                raise ValueError("Use one packaging format")
        else:
            Box.model_validate(legacy)
        return self


def rule(session, tenant):
    table = storage.table(session, RULES)
    return session.execute(select(table).where(table.c.tenant_id == tenant)).mappings().one_or_none()


def save_rule(session, tenant, data):
    storage.lock(session, tenant, RULES)
    current = rule(session, tenant)
    if (current["version"] if current else None) != data.expected_version:
        raise wire.AdapterError("shipping_packaging_conflict")
    version = uuid4()
    contents = data.model_dump(mode="json", exclude={"expected_version"})
    table = storage.table(session, RULES)
    session.execute(insert(table).values(tenant_id=tenant, version=version, contents=contents).on_conflict_do_update(
        index_elements=[table.c.tenant_id], set_={"version":version,"contents":contents}))
    return {"version":version, **contents}


def offer_row(session, tenant, offer, *, locked=False, share=False):
    offers = storage.table(session, "offers")
    products = storage.table(session, "products")
    query = select(offers.c.weight, offers.c.dimensions, literal_column("offers.xmin::text").label("row_version")).select_from(offers.join(products, offers.c.product_id == products.c.id))
    query = query.where(offers.c.id == offer, products.c.tenant_id == tenant)
    if locked:
        query = query.with_for_update(of=offers, read=share)
    return session.execute(query).one_or_none()


def update_offer(session, tenant, offer, data):
    if offer_row(session, tenant, offer, locked=True) is None:
        raise wire.AdapterError("shipping_offer_not_found")
    offers = storage.table(session, "offers")
    session.execute(update(offers).where(offers.c.id == offer).values(weight=data.weight_g, dimensions={
        "length":data.length_mm,"width":data.width_mm,"height":data.height_mm,"unit":"mm","weight_unit":"g",
    }))
    return data


def _scaled(value, scale):
    if type(value) not in (int, float, str) or len(str(value)) > 32:
        raise ValueError("Invalid measure")
    normalized = Decimal(str(value)) * scale
    if not normalized.is_finite() or not 1 <= normalized <= 100_000_000 or normalized != normalized.to_integral_value():
        raise ValueError("Invalid measure")
    return int(normalized)


def _metrics(row):
    try:
        dims = row.dimensions
        factor = {"mm":1,"cm":10,"m":1000}[dims["unit"]]
        weight_factor = {"g":1,"kg":1000}[dims["weight_unit"]]
        return Metrics(weight_g=_scaled(row.weight, weight_factor), **{f"{name}_mm":_scaled(dims[name], factor)
                       for name in ("length","width","height")})
    except (AttributeError, KeyError, TypeError, InvalidOperation, ValueError):
        raise wire.AdapterError("shipping_logistics_unavailable") from None


def metrics_or_none(row):
    try:
        return _metrics(row)
    except wire.AdapterError:
        return None


def plan(session, tenant, cart, *, locked=False):
    if locked:
        storage.lock(session, tenant, RULES)
    configured = rule(session, tenant)
    if configured is None:
        raise wire.AdapterError("shipping_packaging_unavailable")
    settings = Rules(expected_version=None, **configured["contents"])
    if (not cart or any(type(qty) not in (int, Decimal) or not 1 <= qty <= 100 or qty != int(qty) for qty in cart.values())
            or sum(cart.values()) > 100):
        raise wire.AdapterError("shipping_cart_invalid")
    # Catalog units and dimensions are explicit. Unsupported old shapes need a seller edit.
    rows = {offer:offer_row(session, tenant, offer, locked=locked, share=True) for offer in sorted(cart)}
    metrics = {offer:_metrics(row) for offer, row in rows.items()}
    boxes = settings.boxes or [Box.model_validate(settings.model_dump(include=set(Box.model_fields)))]
    boxes = sorted(boxes, key=lambda box: (box.outer.length_mm * box.outer.width_mm * box.outer.height_mm,
                                           box.max_gross_g, box.tare_g))
    parts = []
    order = sorted(metrics, key=lambda offer: (-metrics[offer].weight_g, offer)) if settings.boxes else sorted(metrics)

    def fits(box, data, height=0, gross=None):
        return (data.length_mm <= box.inner.length_mm and data.width_mm <= box.inner.width_mm
                and height + data.height_mm <= box.inner.height_mm
                and (box.tare_g if gross is None else gross) + data.weight_g <= box.max_gross_g)

    for offer in order:
        data = metrics[offer]
        for _ in range(int(cart[offer])):
            part = next((p for p in parts if fits(p["box"], data, p["stack_mm"], p["gross_weight_g"])), None)
            if part is None:
                box = next((box for box in boxes if fits(box, data)), None)
                if box is None:
                    raise wire.AdapterError("shipping_packaging_limit")
                part = {"id":f"parcel-{len(parts)+1}","stack_mm":0,"gross_weight_g":box.tare_g,"contents":{},"box":box}
                parts.append(part)
            part["stack_mm"] += data.height_mm
            part["gross_weight_g"] += data.weight_g
            part["contents"][offer] = part["contents"].get(offer, 0) + 1
    parcels = [{k:v for k,v in part.items() if k not in {"stack_mm", "box"}}
               | {"dimensions_mm":part["box"].outer.model_dump()} for part in parts]
    return {"packaging_version":str(configured["version"]),"origin":settings.origin,"warehouse_id":settings.warehouse_id,
            "metrics":{key:value.model_dump() for key,value in metrics.items()},
            "catalog_versions":{key:row.row_version for key,row in rows.items()},"parcels":parcels}



class Destination(wire.Wire):
    locality: Annotated[str, Field(min_length=1, max_length=255)]
    address: Annotated[str, Field(min_length=1, max_length=255)]


def adapter_dispatch(planned, destination):
    destination = ({"locality": destination, "address": destination} if isinstance(destination, str)
                   else destination.model_dump())
    parcels = [
        {"parcel_id": parcel["id"],
         "outer_mm": {key.removesuffix("_mm"): value for key, value in parcel["dimensions_mm"].items()},
         "gross_g": parcel["gross_weight_g"],
         "contents": [{"line_id": key, "quantity": qty} for key, qty in sorted(parcel["contents"].items())]}
        for parcel in planned["parcels"]
    ]
    return {"origin": {"warehouse_id": planned["warehouse_id"], "locality": planned["origin"]},
            "destination": destination, "parcels": parcels}
