"""Private seller access to itemized test refunds."""

from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import text

from ..db import session_scope
from ..payments import refund_receipts as fiscal
from ..payments.schemas import RefundStatus
from ..payments.service import PaymentService
from ..repositories.access_tokens import AccessTokensRepository
from ..repositories.users import UsersRepository
from ..services import seller_memberships as sellers
from .seller_memberships import Credentials, TenantId


def private_response(request: Request):
    request.state.seller_private = True


router = APIRouter(
    prefix="/internal/v1/seller/shops/{tenant_id}/orders/{order_id}/fiscal-refunds",
    include_in_schema=False,
    dependencies=[Depends(private_response)],
)


LineId = Annotated[str, StringConstraints(pattern=r"^receipt-(?:0|[1-7]?[0-9])$")]
ResourceId = Annotated[str, StringConstraints(min_length=1, max_length=64)]
Quantity = Annotated[
    str, StringConstraints(pattern=r"^(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,3})?$"),
]


class RefundLineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_id: LineId
    quantity: Quantity


class FiscalRefundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payment_id: ResourceId
    lines: Annotated[list[RefundLineRequest], Field(min_length=1, max_length=80)]

    @model_validator(mode="after")
    def unique_positive_lines(self):
        if len({line.line_id for line in self.lines}) != len(self.lines) or any(
            Decimal(line.quantity) <= 0 for line in self.lines
        ):
            raise ValueError("fiscal_refund_invalid_request")
        return self


class ReceiptLine(BaseModel):
    line_id: LineId
    kind: Literal["item", "delivery"]
    description: str
    paid_quantity: str
    available_quantity: str
    unit_amount: str


class RefundedLine(BaseModel):
    line_id: LineId
    quantity: str
    amount: str


class FiscalRefund(BaseModel):
    id: str
    payment_id: str
    amount: str
    currency: Literal["RUB"]
    status: RefundStatus
    receipt_registration: Literal["pending", "succeeded", "canceled"] | None
    lines: list[RefundedLine]


class FiscalRefundOptions(BaseModel):
    payment_id: str
    currency: Literal["RUB"]
    can_create: bool
    block_reason: Literal[
        "fiscal_refund_payment_not_refundable", "fiscal_refund_snapshot_unavailable",
        "fiscal_refund_receipt_not_registered", "fiscal_refund_history_unallocated",
        "fiscal_refund_line_unavailable", "fiscal_refund_provider_unavailable",
    ] | None
    lines: list[ReceiptLine]
    refunds: list[FiscalRefund]


def authorize(session, tenant_id, credentials, *, write=False):
    if not fiscal.enabled():
        raise sellers.seller_error(404, "fiscal_refund_not_found")
    token = credentials.credentials if credentials else ""
    grant = AccessTokensRepository(session).get_valid(token) if 0 < len(token) <= 512 else None
    user = UsersRepository(session).get_by_id(grant["user_id"]) if grant else None
    if not user or not user["is_confirmed"]:
        raise sellers.seller_error(401, "unauthorized")
    if write and not session.scalar(text("SELECT enabled FROM tenants WHERE id=:id FOR SHARE"), {"id": tenant_id}):
        raise sellers.seller_error(404, "fiscal_refund_not_found")
    try:
        membership = sellers.require_membership(session, tenant_id, user["id"])
    except HTTPException as error:
        if error.status_code != 403:
            raise
        raise sellers.seller_error(404, "fiscal_refund_not_found") from None
    role = membership["role"]
    if role != "owner" or (write and "orders.write" not in sellers.ROLE_OPERATIONS[role]):
        raise sellers.seller_error(403, "fiscal_refund_forbidden")


ERROR_STATUS = {
    "fiscal_refund_not_found": 404,
    "fiscal_refund_idempotency_conflict": 409,
    "fiscal_refund_owner_changed": 409,
    "fiscal_refund_payment_not_refundable": 409,
    "fiscal_refund_snapshot_unavailable": 409,
    "fiscal_refund_receipt_not_registered": 409,
    "fiscal_refund_history_unallocated": 409,
    "fiscal_refund_line_unavailable": 409,
    "fiscal_refund_invalid_amount": 409,
    "fiscal_refund_provider_unavailable": 503,
}


def public_error(error):
    code = str(error)
    if code not in ERROR_STATUS:
        code = "fiscal_refund_provider_unavailable"
    return sellers.seller_error(ERROR_STATUS[code], code)


@router.get("", response_model=FiscalRefundOptions)
def list_fiscal_refunds(tenant_id: TenantId, order_id: ResourceId, credentials: Credentials, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    with session_scope(tenant_id=tenant_id) as session:
        authorize(session, tenant_id, credentials)
        service = PaymentService(session)
        try:
            payment = service.fiscal_refund_payment(tenant_id, order_id)
            lines, blocked, refunds, allocations = service.fiscal_refund_options(payment)
            if blocked is None:
                try:
                    connector = service._reserved_test_connector(payment)
                    supported = fiscal.connector_accepts_receipt(connector)
                except ValueError:
                    supported = False
                if not supported:
                    blocked = "fiscal_refund_provider_unavailable"
        except ValueError as error:
            raise public_error(error) from None

        return {
            "payment_id": payment["id"], "currency": payment["currency"], "can_create": blocked is None,
            "block_reason": blocked, "lines": lines,
            "refunds": [fiscal.result_view(refund, allocations.get(refund["id"])) for refund in refunds],
        }


@router.post("", response_model=FiscalRefund, status_code=201)
def create_fiscal_refund(
    tenant_id: TenantId, order_id: ResourceId, payload: FiscalRefundRequest,
    credentials: Credentials, response: Response,
    request_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    response.headers["Cache-Control"] = "private, no-store"
    with session_scope(tenant_id=tenant_id) as session:
        def revision():
            return session.scalar(text("""
                SELECT revision FROM saas_connector_owner_revisions WHERE tenant_id=:tenant
            """), {"tenant": tenant_id})

        def lock_scope():
            authorize(session, tenant_id, credentials, write=True)
            if revision() != owner_revision:
                raise sellers.seller_error(409, "fiscal_refund_owner_changed")

        authorize(session, tenant_id, credentials, write=True)
        owner_revision = revision()
        if owner_revision is None:
            raise sellers.seller_error(409, "fiscal_refund_owner_changed")
        if not request_key or len(request_key) > 255 or any(not 33 <= ord(char) <= 126 for char in request_key):
            raise sellers.seller_error(422, "fiscal_refund_invalid_request")
        service = PaymentService(session)
        try:
            payment = service.fiscal_refund_payment(tenant_id, order_id, payload.payment_id)
            refund, unknown = service.create_fiscal_refund(
                payment, payload.lines, request_key, owner_revision, lock_scope,
            )
        except ValueError as error:
            raise public_error(error) from None
        if unknown:
            response.status_code = 202
        return refund
