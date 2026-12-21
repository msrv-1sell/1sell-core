from decimal import Decimal
from typing import Annotated
from urllib.parse import quote
from uuid import uuid4

from fastapi import HTTPException
from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, HttpUrl, StringConstraints, ValidationError, model_validator
from sqlalchemy import select, text

from ..table_metadata import reflected_tables
from sqlalchemy.dialects.postgresql import insert


Version = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
AddressText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
ORDER_ACCEPTANCE_HEADERS = {
    "X-Sale-Terms-Version": {
        "description": "Percent-encoded UTF-8 version recorded for this order, when available.",
        "schema": {"type": "string"},
    },
    "Cache-Control": {"schema": {"type": "string", "enum": ["private, no-store"]}},
}


def check_document_url(url: HttpUrl) -> HttpUrl:
    if url.scheme != "https" or url.username is not None or url.password is not None:
        raise ValueError("An HTTPS URL without credentials is required")
    return url


DocumentURL = Annotated[HttpUrl, AfterValidator(check_document_url)]


class SellerDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ShortText
    inn: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^(?:[0-9]{10}|[0-9]{12})$")]
    registrationNumber: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^(?:[0-9]{13}|[0-9]{15})$")]
    address: AddressText
    email: EmailStr


class SaleDocuments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offer: DocumentURL
    payment: DocumentURL
    delivery: DocumentURL
    returns: DocumentURL


class HomeDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fee: Decimal = Field(ge=0, max_digits=10, decimal_places=2)
    description: AddressText | None = None

    @model_validator(mode="after")
    def normalize_fee(self):
        self.fee = self.fee.quantize(Decimal("0.01"))
        return self


class FulfillmentSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    delivery: HomeDelivery | None = None
    pickup: AddressText | None = None

    @model_validator(mode="after")
    def require_method(self):
        if self.delivery is None and self.pickup is None:
            raise ValueError("Enable at least one fulfillment method")
        return self


class ShopSaleSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seller: SellerDetails
    documents: SaleDocuments
    shipping: FulfillmentSettings


def configured_sale_settings(terms) -> ShopSaleSettings | None:
    if terms is None or terms.settings is None:
        return None
    try:
        return ShopSaleSettings.model_validate(terms.settings)
    except ValidationError:
        return None


class SaleTermsAcceptance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Version
    tenant_id: str | None = Field(default=None, alias="tenantId", min_length=1)


class SaleTermsRepository:
    def __init__(self, session, tenant_id):
        self.session = session
        self.tenant_id = tenant_id

    def table(self, name):
        table, = reflected_tables(self.session, name)
        return table

    def lock_configuration(self, *, write=False):
        lock = "pg_advisory_xact_lock" if write else "pg_advisory_xact_lock_shared"
        self.session.execute(text(f"SELECT {lock}(hashtextextended(:key, 0))"), {
            "key": f"1sell:sale-terms:{self.tenant_id}",
        })

    def current(self, *, lock=True):
        if lock:
            self.lock_configuration()
        terms = self.table("store_sale_terms")
        query = select(terms).where(terms.c.tenant_id == self.tenant_id)
        if lock:
            query = query.with_for_update(read=True)
        return self.session.execute(query).mappings().one_or_none()

    def publish(self, configuration: ShopSaleSettings, expected_version: str | None):
        current = self.current(lock=False)
        settings = configuration.model_dump(mode="json")
        if current is not None and current.settings == settings:
            return current
        if (current.version if current else None) != expected_version:
            raise HTTPException(409, detail={"code": "seller_sale_terms_changed"})
        terms = self.table("store_sale_terms")
        values = {"version": uuid4().hex, "document_url": settings["documents"]["offer"], "settings": settings}
        return self.session.execute(insert(terms).values(
            tenant_id=self.tenant_id, **values,
        ).on_conflict_do_update(index_elements=[terms.c.tenant_id], set_=values).returning(terms)).mappings().one()

    def find(self, **subject):
        journal = self.table("sale_terms_acceptances")
        return self.session.execute(
            select(journal).filter_by(tenant_id=self.tenant_id, **subject)
        ).mappings().one_or_none()

    def validate(self, acceptance, terms):
        if acceptance is None and terms is None:
            return
        if (
            acceptance is None
            or terms is None
            or acceptance.tenant_id not in (None, self.tenant_id)
            or acceptance.version != terms.version
        ):
            raise HTTPException(409, detail={
                "code": "sale_terms_acceptance_required",
                "message": "Accept the applicable version of the shop's sale terms",
            })

    def record(self, terms, accepted_at, *, request_hash=None, **subject):
        journal = self.table("sale_terms_acceptances")
        self.session.execute(journal.insert().values(
            tenant_id=self.tenant_id, version=terms.version, document_url=terms.document_url,
            accepted_at=accepted_at, request_hash=request_hash, settings=terms.settings, **subject,
        ))


def set_acceptance_version(response, version):
    response.headers["X-Sale-Terms-Version"] = quote(version, safe="")
