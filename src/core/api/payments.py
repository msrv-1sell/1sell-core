from __future__ import annotations

import json
from typing import Any, Mapping, Optional, cast

from fastapi import APIRouter, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder

from ..db import session_scope
from ..repositories.idempotency import IdempotencyRepository
from ..payments.connectors.dev import DEV_PROVIDER_NAME
from ..services.checkout_adapters import PAYMENT_MARKER
from ..payments.schemas import (
    PaymentIntentCreateSchema,
    PaymentIntentSchema,
    PaymentRefundCreateSchema,
    PaymentRefundSchema,
)
from ..payments.service import PaymentService


_HISTORICAL_ERROR_MESSAGES = {
    "refund_idempotency_key_required": "yookassa_refund_idempotency_key_required",
    "refund_idempotency_conflict": "yookassa_refund_idempotency_conflict",
    "payment_not_refundable": "yookassa_payment_not_refundable",
    "invalid_refund_amount": "yookassa_invalid_refund_amount",
    "refund_read_mismatch": "yookassa_invalid_response",
}


router = APIRouter(tags=["payments-intents"])


def _json_response(data: Any, status_code: int) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=jsonable_encoder(data))


def _handle_service_error(exc: ValueError) -> HTTPException:
    message = str(exc)
    if message == "order_not_found":
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "order_not_found", "message": "Order not found"},
        )
    if message == "payment_not_found":
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "payment_not_found", "message": "Payment not found"},
        )
    if message == "refund_not_found":
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "refund_not_found", "message": "Refund not found"},
        )
    if message in {"fiscal_refund_lines_required", "fiscal_refund_snapshot_unavailable"}:
        return HTTPException(status_code=409, detail={"code": message})
    if message == "invalid_signature":
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_signature", "message": "Invalid webhook signature"},
        )
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"code": "payment_error", "message": _HISTORICAL_ERROR_MESSAGES.get(message, message)},
    )


def _require_historical_payment_access(service: PaymentService, request: Request, payment_id: str) -> bool:
    row = service.repo.get_by_id(payment_id)
    if row is None or row["provider"] == DEV_PROVIDER_NAME or (row.get("metadata") or {}).get(PAYMENT_MARKER):
        return False
    if not getattr(request.state, "integration_authorized", False):
        raise HTTPException(status_code=401, detail={"code": "unauthorized"})
    return True


@router.post(
    "/payments/intents",
    response_model=PaymentIntentSchema,
    status_code=status.HTTP_201_CREATED,
    summary="Create payment intent",
)
def create_payment_intent(
    payload: PaymentIntentCreateSchema,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    with session_scope() as s:
        service = PaymentService(s)
        idempotency_repo = IdempotencyRepository(s)

        if idempotency_key:
            cached = idempotency_repo.get_valid(
                idempotency_key,
                "POST /payments/intents",
                None,
                payload.model_dump(),
            )
            if cached:
                return _json_response(cached["response_data"], cached["status_code"])

        try:
            intent = service.create_intent(payload)
        except ValueError as exc:
            raise _handle_service_error(exc)

        response_data = intent.model_dump()
        if idempotency_key:
            idempotency_repo.create(
                idempotency_key,
                "POST /payments/intents",
                None,
                payload.model_dump(),
                response_data,
                status.HTTP_201_CREATED,
            )
        return _json_response(response_data, status.HTTP_201_CREATED)


@router.get(
    "/payments/intents/{payment_id}",
    response_model=PaymentIntentSchema,
    summary="Get payment intent",
)
def get_payment_intent(payment_id: str):
    with session_scope() as s:
        service = PaymentService(s)
        try:
            intent = service.get_intent(payment_id)
        except ValueError as exc:
            raise _handle_service_error(exc)
        return intent


@router.post(
    "/payments/intents/{payment_id}",
    response_model=PaymentIntentSchema,
    summary="Cancel payment intent",
)
def cancel_payment_intent(
    payment_id: str,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    with session_scope() as s:
        service = PaymentService(s)
        idempotency_repo = IdempotencyRepository(s)

        if _require_historical_payment_access(service, request, payment_id):
            try:
                return service.cancel_intent(payment_id)
            except ValueError as exc:
                raise _handle_service_error(exc) from exc

        cache_key_payload = {"id": payment_id}
        if idempotency_key:
            cached = idempotency_repo.get_valid(
                idempotency_key,
                "POST /payments/intents/{id}",
                None,
                cache_key_payload,
            )
            if cached:
                return _json_response(cached["response_data"], cached["status_code"])

        try:
            intent = service.cancel_intent(payment_id)
        except ValueError as exc:
            raise _handle_service_error(exc)

        response_data = intent.model_dump()
        if idempotency_key:
            idempotency_repo.create(
                idempotency_key,
                "POST /payments/intents/{id}",
                None,
                cache_key_payload,
                response_data,
                status.HTTP_200_OK,
            )
        return _json_response(response_data, status.HTTP_200_OK)


@router.post(
    "/payments/refunds",
    response_model=PaymentRefundSchema,
    status_code=status.HTTP_201_CREATED,
    summary="Create payment refund",
    responses={409: {
        "description": (
            "When test itemized refunds are enabled: fiscal_refund_lines_required or fiscal_refund_snapshot_unavailable."
        ),
        "content": {"application/json": {"schema": {
            "type": "object",
            "properties": {"error": {"type": "object", "properties": {
                "code": {"type": "string"}, "message": {"type": "string"},
                "details": {"type": "object", "additionalProperties": True}, "trace_id": {"type": "string"},
            }}},
        }}},
    }},
)
def create_payment_refund(
    payload: PaymentRefundCreateSchema,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    with session_scope() as s:
        service = PaymentService(s)
        idempotency_repo = IdempotencyRepository(s)

        if _require_historical_payment_access(service, request, payload.payment_id):
            try:
                return service.create_refund(payload, request_key=idempotency_key)
            except ValueError as exc:
                raise _handle_service_error(exc) from exc

        if idempotency_key:
            cached = idempotency_repo.get_valid(
                idempotency_key,
                "POST /payments/refunds",
                None,
                payload.model_dump(),
            )
            if cached:
                return _json_response(cached["response_data"], cached["status_code"])

        try:
            refund = service.create_refund(payload)
        except ValueError as exc:
            raise _handle_service_error(exc)

        response_data = refund.model_dump()
        if idempotency_key:
            idempotency_repo.create(
                idempotency_key,
                "POST /payments/refunds",
                None,
                payload.model_dump(),
                response_data,
                status.HTTP_201_CREATED,
            )

        return _json_response(response_data, status.HTTP_201_CREATED)


@router.get(
    "/payments/refunds/{refund_id}",
    response_model=PaymentRefundSchema,
    summary="Get payment refund",
)
def get_payment_refund(refund_id: str, request: Request):
    with session_scope() as s:
        service = PaymentService(s)
        row = service.repo.get_refund(refund_id)
        if row is not None and row.get("retry_deadline") is not None:
            _require_historical_payment_access(service, request, row["payment_id"])
        try:
            refund = service.get_refund(refund_id)
        except ValueError as exc:
            raise _handle_service_error(exc)
        return refund


@router.post(
    "/payments/webhook/{provider}",
    summary="Handle payment provider webhook",
    status_code=status.HTTP_200_OK,
)
async def payments_webhook(
    provider: str,
    request: Request,
):
    raw_body = await request.body()
    try:
        parsed = json.loads(raw_body.decode("utf-8") or "{}")
        if not isinstance(parsed, Mapping):
            raise ValueError("invalid_json")
        json_body = cast(Mapping[str, Any], parsed)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_payload", "message": "Webhook body must be JSON"},
        )

    headers = {k: v for k, v in request.headers.items()}

    with session_scope() as s:
        service = PaymentService(s)
        try:
            intent = service.process_webhook(
                provider,
                raw_body=raw_body,
                body=json_body,
                headers=headers,
            )
        except ValueError as exc:
            raise _handle_service_error(exc)

        s.commit()
        return intent

