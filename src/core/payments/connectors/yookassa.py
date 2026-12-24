from __future__ import annotations

import os
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Any, Callable, Literal, Mapping

import httpx

from .base import (
    ConnectorCancelResult,
    ConnectorIntentResult,
    ConnectorRefundResult,
    PaymentConnector,
    WebhookEvent,
)

YOOKASSA_TEST_PROVIDER_NAME = "yookassa-test"
IDEMPOTENCY_WINDOW = timedelta(hours=24)
_API_URL = "https://api.yookassa.ru/v3/"
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,64}")
_RUB_VALUE = re.compile(r"[0-9]+\.[0-9]{2}")


class YooKassaError(ValueError):
    """A safe error code suitable for callers of the payment service."""


class YooKassaReadMismatch(YooKassaError):
    """A response that could not be matched to the known operation being read."""

    def __init__(self, operation: Literal["payment", "refund"]) -> None:
        super().__init__("yookassa_invalid_response")
        self.operation = operation


@contextmanager
def _known_operation_read(operation: Literal["payment", "refund"]):
    try:
        yield
    except YooKassaError as exc:
        if str(exc) != "yookassa_invalid_response":
            raise
        raise YooKassaReadMismatch(operation) from None


def _is_web_url(value: object, *, allow_loopback_http: bool = False) -> bool:
    if not isinstance(value, str) or any(
        char.isspace() or ord(char) < 32 or char == "\\" for char in value
    ):
        return False
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        return False
    if not url.host or url.userinfo:
        return False
    return url.scheme == "https" or (
        allow_loopback_http
        and url.scheme == "http"
        and url.host in {"localhost", "127.0.0.1", "::1"}
    )


def _amount_value(amount: Decimal | float) -> str:
    try:
        value = Decimal(str(amount))
    except InvalidOperation:
        raise YooKassaError("yookassa_invalid_amount") from None
    if not value.is_finite() or value <= 0:
        raise YooKassaError("yookassa_invalid_amount")
    formatted = format(value, ".2f")
    if Decimal(formatted) != value:
        raise YooKassaError("yookassa_invalid_amount")
    return formatted


class YooKassaTestConnector(PaymentConnector):
    name = YOOKASSA_TEST_PROVIDER_NAME

    def __init__(
        self,
        shop_id: str,
        secret_key: str,
        return_url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        read_deadline: float | None = None,
    ) -> None:
        if (
            not re.fullmatch(r"[1-9][0-9]*", shop_id)
            or not re.fullmatch(r"[!-~]+", secret_key)
            or not _is_web_url(return_url, allow_loopback_http=True)
        ):
            raise ValueError("payment_provider_unavailable")
        self.shop_id = shop_id
        self._auth = httpx.BasicAuth(shop_id, secret_key)
        self.return_url = return_url
        self._transport = transport
        self._read_deadline = read_deadline

    @classmethod
    def from_env(cls, *, transport: httpx.BaseTransport | None = None) -> YooKassaTestConnector:
        return cls(
            os.getenv("YOOKASSA_TEST_SHOP_ID", ""),
            os.getenv("YOOKASSA_TEST_SECRET_KEY", ""),
            os.getenv("YOOKASSA_TEST_RETURN_URL", ""),
            transport=transport,
        )

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=_API_URL,
            auth=self._auth,
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,
            timeout=10.0,
        )

    def _request(
        self, client: httpx.Client, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        if self._read_deadline is not None:
            if method != "GET":
                raise YooKassaError("yookassa_read_only")
            remaining = self._read_deadline - monotonic()
            if remaining <= 0:
                raise YooKassaError("yookassa_transport_error")
            kwargs["timeout"] = min(3.0, remaining)
        try:
            response = client.request(method, path, **kwargs)
        except httpx.HTTPError:
            pass
        else:
            if self._read_deadline is not None and monotonic() >= self._read_deadline:
                raise YooKassaError("yookassa_transport_error")
            if not response.is_success:
                raise YooKassaError("yookassa_http_error")
            try:
                payload = response.json()
            except ValueError:
                pass
            else:
                if isinstance(payload, dict):
                    return payload
            raise YooKassaError("yookassa_invalid_response")
        raise YooKassaError("yookassa_transport_error")

    def _verify_shop(self, client: httpx.Client) -> None:
        shop = self._request(client, "GET", "me")
        if shop.get("account_id") != self.shop_id or shop.get("test") is not True:
            raise YooKassaError("yookassa_test_shop_required")

    def verify_shop(self) -> None:
        with self._client() as client:
            self._verify_shop(client)

    def create_intent(
        self,
        *,
        payment_id: str,
        order_id: str,
        amount: Decimal | float,
        currency: str,
        metadata: dict[str, Any],
        retry_deadline: datetime | None = None,
        return_url: str | None = None,
        receipt: dict[str, Any] | None = None,
    ) -> ConnectorIntentResult:
        value, link = self._expected(payment_id, order_id, amount, currency)
        body: dict[str, Any] = {
            "amount": {"value": value, "currency": currency},
            "capture": True,
            "confirmation": {"type": "redirect", "return_url": return_url or self.return_url},
            "metadata": link,
        }
        if receipt is not None:
            body["receipt"] = receipt
        with self._client() as client:
            self._verify_shop(client)
            if retry_deadline is not None and datetime.now(timezone.utc) >= retry_deadline:
                raise YooKassaError("yookassa_retry_window_expired")
            payment = self._request(
                client, "POST", "payments",
                headers={"Idempotence-Key": payment_id},
                json=body,
            )
        return self._validate_payment(payment, value, link)

    def fetch_payment(
        self,
        *,
        provider_intent_id: str,
        payment_id: str,
        order_id: str,
        amount: Decimal | float,
        currency: str,
        verify_shop: bool = False,
    ) -> ConnectorIntentResult:
        """Read by provider ID, matching the caller's reserved IDs and confirmed terms.

        A YooKassaError leaves the caller without a new verified state. The
        caller retains its last verified state in that case.
        """
        value, link = self._expected(payment_id, order_id, amount, currency)
        if not _IDENTIFIER.fullmatch(provider_intent_id):
            raise YooKassaError("yookassa_invalid_payment_id")
        with self._client() as client:
            if verify_shop:
                self._verify_shop(client)
            return self._read_verified_payment(client, provider_intent_id, value, link)

    @staticmethod
    def _expected(
        payment_id: str, order_id: str, amount: Decimal | float, currency: str
    ) -> tuple[str, dict[str, str]]:
        if not _IDENTIFIER.fullmatch(payment_id) or not order_id or len(order_id) > 64:
            raise YooKassaError("yookassa_invalid_payment_id")
        if currency != "RUB":
            raise YooKassaError("yookassa_invalid_currency")
        return _amount_value(amount), {"payment_id": payment_id, "order_id": order_id}

    @staticmethod
    def _validate_payment(
        payment: dict[str, Any],
        value: str,
        link: dict[str, str],
        expected_id: str | None = None,
    ) -> ConnectorIntentResult:
        provider_id = payment.get("id")
        amount = payment.get("amount")
        metadata = payment.get("metadata")
        if (
            payment.get("test") is not True
            or not isinstance(provider_id, str)
            or not _IDENTIFIER.fullmatch(provider_id)
            or (expected_id is not None and provider_id != expected_id)
            or not isinstance(amount, dict)
            or amount.get("currency") != "RUB"
            or not isinstance(amount.get("value"), str)
            or not _RUB_VALUE.fullmatch(amount["value"])
            or Decimal(amount["value"]) != Decimal(value)
            or not isinstance(metadata, dict)
            or any(metadata.get(key) != expected for key, expected in link.items())
        ):
            raise YooKassaError("yookassa_invalid_response")

        status = payment.get("status")
        registration = payment.get("receipt_registration")
        result_fields = {
            "provider_intent_id": provider_id,
            "receipt_registration": registration if registration in ("pending", "succeeded", "canceled") else None,
        }
        if status == "pending":
            confirmation = payment.get("confirmation")
            if confirmation is None:
                return ConnectorIntentResult(status="pending", **result_fields)
            if (
                not isinstance(confirmation, dict)
                or confirmation.get("type") != "redirect"
                or not _is_web_url(confirmation.get("confirmation_url"))
            ):
                raise YooKassaError("yookassa_invalid_response")
            return ConnectorIntentResult(
                status="requires_action",
                **result_fields,
                next_action={"type": "redirect", "redirect_url": confirmation["confirmation_url"]},
            )
        if status == "waiting_for_capture":
            return ConnectorIntentResult(status="processing", **result_fields)
        if status == "succeeded":
            return ConnectorIntentResult(status="succeeded", **result_fields)
        if status == "canceled":
            return ConnectorIntentResult(status="cancelled", **result_fields)
        raise YooKassaError("yookassa_invalid_response")

    def _read_test_payment(
        self, client: httpx.Client, *, provider_intent_id: str, payment_id: str,
        order_id: str, amount: Decimal, currency: str,
    ) -> ConnectorIntentResult:
        value, link = self._expected(payment_id, order_id, amount, currency)
        if not _IDENTIFIER.fullmatch(provider_intent_id):
            raise YooKassaError("yookassa_invalid_payment_id")
        self._verify_shop(client)
        return self._read_verified_payment(client, provider_intent_id, value, link)

    def _read_verified_payment(
        self, client: httpx.Client, provider_intent_id: str, value: str, link: dict[str, str],
    ) -> ConnectorIntentResult:
        with _known_operation_read("payment"):
            payment = self._request(client, "GET", f"payments/{provider_intent_id}")
            return self._validate_payment(payment, value, link, provider_intent_id)

    def cancel_test_payment(
        self, *, provider_intent_id: str, payment_id: str,
        order_id: str, amount: Decimal, currency: str,
    ) -> ConnectorIntentResult:
        expected = dict(provider_intent_id=provider_intent_id, payment_id=payment_id,
                        order_id=order_id, amount=amount, currency=currency)
        with self._client() as client:
            current = self._read_test_payment(client, **expected)
            if current.status != "processing":
                return current
            try:
                payment = self._request(
                    client, "POST", f"payments/{provider_intent_id}/cancel",
                    headers={"Idempotence-Key": f"cancel-{payment_id}"}, json={},
                )
            except YooKassaError:
                current = self._read_test_payment(client, **expected)
                if current.status in {"succeeded", "cancelled"}:
                    return current
                raise
            value, link = self._expected(payment_id, order_id, amount, currency)
            return self._validate_payment(payment, value, link, provider_intent_id)

    def dispatch_test_refund(
        self, *, provider_intent_id: str, payment_id: str, order_id: str,
        payment_amount: Decimal, currency: str, amount: Decimal, refund_id: str,
        retry_deadline: datetime, provider_refund_id: str | None,
        on_payment_verified: Callable[[], None] | None = None,
        receipt: dict[str, Any] | None = None,
    ) -> ConnectorRefundResult:
        value = _amount_value(amount)
        with self._client() as client:
            payment = self._read_test_payment(
                client, provider_intent_id=provider_intent_id, payment_id=payment_id,
                order_id=order_id, amount=payment_amount, currency=currency,
            )
            if on_payment_verified is not None:
                on_payment_verified()
            if payment.status != "succeeded":
                raise YooKassaError("yookassa_payment_not_refundable")
            if provider_refund_id is not None:
                if not _IDENTIFIER.fullmatch(provider_refund_id):
                    raise YooKassaError("yookassa_invalid_refund_id")
                with _known_operation_read("refund"):
                    refund = self._request(client, "GET", f"refunds/{provider_refund_id}")
                    return self._validate_refund(refund, provider_intent_id, value, currency, provider_refund_id)
            if datetime.now(timezone.utc) >= retry_deadline:
                raise YooKassaError("yookassa_retry_window_expired")
            body = {"payment_id": provider_intent_id, "amount": {"value": value, "currency": currency}}
            if receipt is not None:
                body["receipt"] = receipt
            refund = self._request(
                client, "POST", "refunds", headers={"Idempotence-Key": refund_id},
                json=body,
            )
        return self._validate_refund(refund, provider_intent_id, value, currency, None)

    @staticmethod
    def _validate_refund(
        refund: dict[str, Any], provider_intent_id: str, value: str, currency: str, provider_refund_id: str | None,
    ) -> ConnectorRefundResult:
        # The refund object may omit test. The shop and source payment were
        # both authenticated and verified in the same provider session.
        refund_amount = refund.get("amount")
        result_id = refund.get("id")
        status = refund.get("status")
        if (
            refund.get("test", True) is not True
            or not isinstance(result_id, str)
            or not _IDENTIFIER.fullmatch(result_id)
            or (provider_refund_id is not None and result_id != provider_refund_id)
            or refund.get("payment_id") != provider_intent_id
            or not isinstance(refund_amount, dict)
            or refund_amount.get("currency") != currency
            or refund_amount.get("value") != value
            or status not in ("pending", "succeeded", "canceled")
        ):
            raise YooKassaError("yookassa_invalid_response")
        registration = refund.get("receipt_registration")
        return ConnectorRefundResult(
            status="failed" if status == "canceled" else status,
            provider_refund_id=result_id,
            receipt_registration=registration if registration in ("pending", "succeeded", "canceled") else None,
        )

    def cancel_intent(
        self, *, payment_id: str, provider_intent_id: str | None
    ) -> ConnectorCancelResult:
        raise YooKassaError("yookassa_operation_unsupported")

    def create_refund(
        self, *, payment_id: str, provider_intent_id: str | None, amount: float, currency: str
    ) -> ConnectorRefundResult:
        raise YooKassaError("yookassa_operation_unsupported")

    def parse_webhook(self, *, body: Mapping[str, Any], headers: Mapping[str, str]) -> WebhookEvent:
        raise YooKassaError("yookassa_webhook_untrusted")

    def verify_signature(self, *, body: bytes, headers: Mapping[str, str]) -> bool:
        return False
