"""Response shapes for the historic checkout API."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints, model_validator

HISTORICAL_CARRIER = "cdek"
HISTORICAL_PAYMENT = "yookassa"

Provider = Literal["yookassa", "cdek"]
ProviderStatus = Literal["disabled", "test", "misconfigured"]
ProviderSource = Literal["none", "operator", "seller"]
CheckStatus = Literal["verified", "format_only", "rejected", "unavailable"]
PositiveInt = Annotated[StrictInt, Field(ge=1, le=2_147_483_647)]
Display = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]

class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ShippingCity(StrictModel):
    code: PositiveInt
    name: Display


class VersionInput(StrictModel):
    expected_version: UUID | None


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


PointCode = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]

class PickupPoint(BaseModel):
    code: PointCode
    address: Display


class CarrierQuote(BaseModel):
    fee: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,10}\.[0-9]{2}$")]
    currency: Literal["RUB"]
    min_days: Annotated[StrictInt, Field(ge=0, le=365)]
    max_days: Annotated[StrictInt, Field(ge=0, le=365)]
    points: list[PickupPoint]

    @model_validator(mode="after")
    def consistent_estimate(self):
        if self.min_days > self.max_days or len({point.code for point in self.points}) != len(self.points):
            raise ValueError("Invalid estimate")
        return self
