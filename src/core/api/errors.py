from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import FastAPI, Request
from fastapi.dependencies.utils import get_flat_params
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.status import (
    HTTP_422_UNPROCESSABLE_ENTITY,
    HTTP_500_INTERNAL_SERVER_ERROR,
)

from ..logging import get_trace_id, request_path_template
from ..mw.tenant import is_sensitive_checkout_profile_path
from .validation_errors import public_validation_errors


def _error_response(
    status_code: int,
    code: str,
    message: str,
    details: Dict[str, Any] | None = None,
    *,
    trace_id: str | None = None,
) -> JSONResponse:
    payload: Dict[str, Any] = {
        "error": {
            "code": code,
            "message": message,
            "trace_id": get_trace_id() if trace_id is None else trace_id,
        }
    }
    if details is not None:
        payload["error"]["details"] = details
    return JSONResponse(status_code=status_code, content=payload)


def _request_schema(request: Request) -> dict:
    route = request.scope.get("route")
    schema: dict = {"body": None, "path": {}, "query": {}, "header": {}, "cookie": {}}
    body = getattr(route, "body_field", None)
    if body is not None:
        schema["body"] = body.field_info.annotation
    dependant = getattr(route, "dependant", None)
    if dependant is not None:
        for field in get_flat_params(dependant):
            # Fields flattened from a parameter model may lose the original location.
            location = getattr(field.field_info, "in_", None)
            groups = (location.value,) if location is not None else ("query", "header", "cookie")
            for group in groups:
                schema[group][field.alias] = field.field_info.annotation
    return schema


def register_error_handlers(app: FastAPI) -> None:
    logger = logging.getLogger("app.http")

    @app.exception_handler(StarletteHTTPException)
    async def http_exc_handler(request: Request, exc: StarletteHTTPException):  # type: ignore[override]
        logger.warning(
            "http_error",
            extra={
                "trace_id": get_trace_id(),
                "path": request_path_template(request),
                "method": request.method,
                "status": exc.status_code,
            },
        )
        # Деталь может быть str или dict с {code, message, details}
        if isinstance(exc.detail, dict):
            code = exc.detail.get("code", "http_error")
            message = exc.detail.get("message", "http_error")
            details = exc.detail.get("details")
            return _error_response(
                status_code=exc.status_code, code=code, message=message, details=details
            )
        else:
            message = str(exc.detail)
            response = _error_response(
                status_code=exc.status_code, code="http_error", message=message
            )
            if getattr(request.state, "operator_panel", False) and exc.headers:
                response.headers.update(exc.headers)
            return response

    @app.exception_handler(RequestValidationError)
    async def validation_exc_handler(request: Request, exc: RequestValidationError):  # type: ignore[override]
        logger.info(
            "validation_error",
            extra={
                "trace_id": get_trace_id(),
                "path": request_path_template(request),
                "method": request.method,
                "status": HTTP_422_UNPROCESSABLE_ENTITY,
            },
        )
        trace_id = get_trace_id()
        if request.url.path.startswith("/api/v1/seller/shops/") and "/catalog/assistant" in request.url.path:
            return _error_response(status_code=422, code="catalog_ai_invalid_input",
                                   message="Invalid catalog assistant input", trace_id=trace_id)
        if is_sensitive_checkout_profile_path(request.url.path):
            return _error_response(status_code=422, code="checkout_provider_invalid_input",
                                   message="Invalid checkout profile", trace_id=trace_id)
        if request.url.path.rstrip("/") == "/api/v1/orders" and request.method == "POST" and (
            not isinstance(exc.body, dict) or any(field in exc.body for field in (
                "recipient_name", "recipient_phone", "recipient_address"
            ))
        ):
            return _error_response(status_code=422, code="validation_error",
                                   message="Invalid order data", trace_id=trace_id)
        errors = public_validation_errors(exc.errors(), _request_schema(request))
        return JSONResponse(
            status_code=HTTP_422_UNPROCESSABLE_ENTITY,
            content={
                "detail": errors,
                "error": {
                    "code": "validation_error",
                    "message": "Request validation failed",
                    "trace_id": trace_id,
                    "details": {"errors": errors},
                },
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_exc_handler(request: Request, exc: Exception):  # type: ignore[override]
        trace_id = getattr(request.state, "trace_id", get_trace_id())
        logger.error(
            "internal_error",
            extra={
                "trace_id": trace_id,
                "path": request_path_template(request),
                "method": request.method,
                "status": HTTP_500_INTERNAL_SERVER_ERROR,
            },
        )
        return _error_response(
            HTTP_500_INTERNAL_SERVER_ERROR,
            code="internal_error",
            message="Internal Server Error",
            trace_id=trace_id,
        )
