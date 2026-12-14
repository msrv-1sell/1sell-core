"""Private seller endpoints for the opt-in shipment service."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel

from ..mw.auth import SELLER_PREFIX
from ..services.cdek_shipments import ShipmentError, ShipmentService
from ..services.seller_memberships import seller_error
from .seller_memberships import SellerUser, TenantId


class SellerShipment(BaseModel):
    status: str
    cdek_number: str | None
    cancel_requested: bool
    label_requested: bool
    refund_review_required: bool = False


def _scope(
    tenant_id: TenantId,
    user_id: SellerUser,
    order_id: Annotated[str, Query(min_length=1, max_length=64)],
    response: Response,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return {"tenant_id": tenant_id, "order_id": order_id, "user_id": user_id}


Scope = Annotated[dict, Depends(_scope)]
_PENDING = {"Cache-Control": "private, no-store", "Retry-After": "3"}


def _run(method, scope, **kwargs):
    try:
        return method(**scope, **kwargs)
    except ShipmentError as exc:
        code = str(exc)
        if code == "shipment_not_found":
            status = 404
        elif code in {
            "shipment_provider_unavailable",
            "shipment_profile_unavailable",
            "shipment_label_delivery_failed",
        }:
            status = 503
        elif code in {"shipment_mismatch", "shipment_status_invalid", "shipment_invalid_pdf"}:
            status = 502
        else:
            status = 409
        raise seller_error(status, code) from None


def shipment_router(service: ShipmentService) -> APIRouter:
    router = APIRouter(prefix=SELLER_PREFIX + "/shops/{tenant_id}/orders/shipment", tags=["seller"])

    @router.get("", operation_id="getSellerShipment", response_model=SellerShipment)
    def get_shipment(scope: Scope):
        return _run(service.status, scope)

    @router.post("", operation_id="createSellerShipment", response_model=SellerShipment)
    def create_shipment(scope: Scope):
        return _run(service.create, scope)

    @router.post("/sync", operation_id="syncSellerShipment", response_model=SellerShipment)
    def sync_shipment(scope: Scope):
        return _run(service.reconcile, scope)

    @router.post("/cancel", operation_id="cancelSellerShipment", response_model=SellerShipment)
    def cancel_shipment(scope: Scope):
        return _run(service.cancel, scope)

    @router.post(
        "/label",
        operation_id="requestSellerShipmentLabel",
        response_class=Response,
        status_code=202,
    )
    def request_label(scope: Scope):
        _run(service.label, scope, mode="request", consume=lambda _: None)
        return Response(status_code=202, headers=_PENDING)

    @router.get(
        "/label",
        operation_id="getSellerShipmentLabel",
        response_class=Response,
        responses={
            200: {
                "content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}
            },
            202: {"description": "Label in progress"},
        },
    )
    def read_label(scope: Scope):
        data = []
        if not _run(service.label, scope, mode="read", consume=data.append):
            return Response(status_code=202, headers=_PENDING)
        return Response(
            data[0],
            media_type="application/pdf",
            headers={
                "Content-Disposition": 'attachment; filename="shipment-label.pdf"',
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
            },
        )

    return router
