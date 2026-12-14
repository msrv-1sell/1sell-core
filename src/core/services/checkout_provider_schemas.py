"""Shared configuration shape for test checkout adapters."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictInt, StringConstraints, field_validator, model_validator

Provider = Literal["yookassa", "cdek"]
ProviderStatus = Literal["disabled", "test", "misconfigured"]
ProviderSource = Literal["none", "operator", "seller"]
CheckStatus = Literal["verified", "format_only", "rejected", "unavailable"]
PositiveInt = Annotated[StrictInt, Field(ge=1, le=2_147_483_647)]
Display = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
OfferId = Annotated[str, StringConstraints(min_length=1, max_length=64)]
Credential = Annotated[SecretStr, Field(min_length=1, max_length=512)]
VatCode = Annotated[StrictInt, Field(ge=1, le=12)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ShippingCity(StrictModel):
    code: PositiveInt
    name: Display


class Package(StrictModel):
    weight: PositiveInt
    length: PositiveInt
    width: PositiveInt
    height: PositiveInt


class CdekSettings(StrictModel):
    origin_city_code: PositiveInt
    tariff_code: Literal[136, 137, 138, 139]
    shipment_point: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")] | None = None
    origin_address: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)] | None = None
    cities: list[ShippingCity] = Field(min_length=1)
    packages: dict[OfferId, Package] = Field(min_length=1)

    @property
    def delivery_mode(self) -> Literal["pickup_point", "door"] | None:
        if self.tariff_code in (137, 139):
            return "door"
        return "pickup_point" if self.shipment_point or self.origin_address else None

    @model_validator(mode="after")
    def unique_cities(self):
        if self.tariff_code in (136, 137):
            if self.origin_address or (self.tariff_code == 137 and not self.shipment_point):
                raise ValueError("Invalid warehouse origin")
        elif self.shipment_point or (self.tariff_code == 139 and not self.origin_address):
            raise ValueError("Invalid courier origin")
        if self.origin_address and not self.origin_address.isprintable():
            raise ValueError("Invalid origin address")
        if len({city.code for city in self.cities}) != len(self.cities):
            raise ValueError("Duplicate destination city")
        return self


class SellerCdekSettings(CdekSettings):
    cities: list[ShippingCity] = Field(min_length=1, max_length=100)
    packages: dict[OfferId, Package] = Field(min_length=1, max_length=4000)


class YookassaReceipt(StrictModel):
    mode: Literal["with_payment"]
    vat_code: VatCode
    payment_subject: Literal["commodity", "excise"]
    payment_mode: Literal["full_payment", "full_prepayment"]
    delivery_vat_code: VatCode | None = None


class SellerYookassaSettings(StrictModel):
    shop_id: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,31}$")]
    receipt: YookassaReceipt | None = None


class VersionInput(StrictModel):
    expected_version: UUID | None


class YookassaCredentials(StrictModel):
    secret_key: Credential

    @field_validator("secret_key")
    @classmethod
    def printable(cls, secret):
        return printable(secret)


class CdekCredentials(StrictModel):
    client_id: Credential
    client_secret: Credential

    @field_validator("client_id", "client_secret")
    @classmethod
    def printable(cls, secret):
        return printable(secret)


def printable(secret: SecretStr) -> SecretStr:
    if any(not 33 <= ord(char) <= 126 for char in secret.get_secret_value()):
        raise ValueError("Invalid credential format")
    return secret


class YookassaWrite(VersionInput):
    settings: SellerYookassaSettings
    credentials: YookassaCredentials


class CdekWrite(VersionInput):
    settings: SellerCdekSettings
    credentials: CdekCredentials


class ProviderSettings(BaseModel):
    provider: Provider
    status: ProviderStatus
    source: ProviderSource
    version: UUID | None
    can_manage: bool
    settings: dict | None


class ProviderCheck(BaseModel):
    status: CheckStatus


class ProviderChecked(ProviderSettings):
    check: ProviderCheck
