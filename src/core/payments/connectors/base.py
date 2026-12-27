from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, Literal, Mapping, Optional, Protocol

from ..schemas import PaymentStatus, RefundStatus


@dataclass(slots=True)
class ConnectorIntentResult:
    status: PaymentStatus | Literal["processing"]
    provider_intent_id: str | None = None
    client_secret: str | None = None
    next_action: Dict[str, Any] | None = None
    provider_payload: Dict[str, Any] | None = None
    receipt_registration: str | None = None


@dataclass(slots=True)
class ConnectorCancelResult:
    status: PaymentStatus
    provider_payload: Dict[str, Any] | None = None


@dataclass(slots=True)
class ConnectorRefundResult:
    status: RefundStatus
    provider_refund_id: str | None = None
    payload: Dict[str, Any] | None = None
    receipt_registration: str | None = None


@dataclass(slots=True)
class WebhookEvent:
    provider: str
    provider_intent_id: str
    status: PaymentStatus
    event_type: str
    payload: Dict[str, Any]
    provider_event_id: str | None = None


class PaymentConnector(Protocol):
    name: str

    def create_intent(
        self,
        *,
        payment_id: str,
        order_id: str,
        amount: Decimal | float,
        currency: str,
        metadata: Dict[str, Any],
    ) -> ConnectorIntentResult:
        ...

    def cancel_intent(
        self,
        *,
        payment_id: str,
        provider_intent_id: Optional[str],
    ) -> ConnectorCancelResult:
        ...

    def create_refund(
        self,
        *,
        payment_id: str,
        provider_intent_id: Optional[str],
        amount: float,
        currency: str,
    ) -> ConnectorRefundResult:
        ...

    def parse_webhook(
        self,
        *,
        body: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> WebhookEvent:
        ...

    def verify_signature(self, *, body: bytes, headers: Mapping[str, str]) -> bool:
        ...



class CheckoutPaymentClient(PaymentConnector, Protocol):
    def fetch_payment(self, **terms: Any) -> ConnectorIntentResult: ...
    def cancel_test_payment(self, **terms: Any) -> ConnectorIntentResult: ...
    def dispatch_test_refund(self, **terms: Any) -> ConnectorRefundResult: ...
