from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Literal

from pydantic import BaseModel, Field, ConfigDict, field_serializer


PaymentStatus = Literal[
    "created", "pending", "requires_action", "succeeded", "failed", "cancelled", "refunded"
]
RefundStatus = Literal["created", "pending", "succeeded", "failed"]
NextActionType = Literal["redirect", "client_secret"]


class PaymentIntentCreateSchema(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    amount: Decimal = Field(gt=Decimal("0"))
    currency: str = Field(min_length=3, max_length=3)
    provider: str | None = Field(default=None, max_length=64)
    metadata: Dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(extra="forbid")


class NextAction(BaseModel):
    type: NextActionType
    redirect_url: str | None = None
    client_secret: str | None = None

    model_config = ConfigDict(extra="forbid")


class PaymentIntentSchema(BaseModel):
    id: str
    order_id: str
    amount: Decimal
    currency: str
    provider: str
    provider_intent_id: str | None = None
    status: PaymentStatus
    metadata: Dict[str, Any] = Field(default_factory=dict)
    next_action: NextAction | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @field_serializer("amount")
    def _serialize_amount(self, value: Decimal) -> float:
        return float(value)


class PaymentRefundCreateSchema(BaseModel):
    payment_id: str = Field(min_length=1, max_length=64)
    amount: Decimal = Field(gt=Decimal("0"))

    model_config = ConfigDict(extra="forbid")


class RefundSummary(BaseModel):
    currency: str
    refunded_amount: str
    pending_amount: str

    model_config = ConfigDict(extra="forbid")


class PaymentRefundSchema(BaseModel):
    id: str
    payment_id: str
    amount: Decimal
    currency: str
    status: RefundStatus
    provider_refund_id: str | None = None
    payload: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(extra="forbid")

    @field_serializer("amount")
    def _serialize_amount(self, value: Decimal) -> float:
        return float(value)

