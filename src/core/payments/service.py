from __future__ import annotations

import uuid
from functools import partial
from hashlib import sha256
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Mapping, Optional

from sqlalchemy import MetaData, Table, select, text, update
from sqlalchemy.orm import Session

from ..repositories import payment_discrepancies
from ..services.checkout_adapters import PAYMENT_MARKER
from ..repositories.agent_stock import AgentStockRepository, is_on_prem_checkout_hold
from ..repositories.payments import PaymentsRepository, apply_payment_order_status, managed_carrier_order, payment_order
from ..services.on_prem_manual_payment import snapshot_for_hold
from . import refund_receipts as fiscal
from .schemas import (
    NextAction,
    PaymentIntentCreateSchema,
    PaymentIntentSchema,
    PaymentStatus,
    PaymentRefundCreateSchema,
    PaymentRefundSchema,
)
from .checkout_config import (
    historic_payment, payment_port, reserved_payment_connector, single_account_reference,
)
from .connectors import get_connector
from .connectors.base import CheckoutPaymentClient
from .connectors.dev import DEV_PROVIDER_NAME
from .receipts import finish_pending_registration, has_pending_registration, load_receipt, record_registration


TERMINAL_STATUSES: set[PaymentStatus] = {"succeeded", "failed", "cancelled", "refunded"}


class RefundResponseMismatch(ValueError):
    pass


class InvalidRefundAmount(ValueError):
    def __init__(self):
        super().__init__("invalid_refund_amount")


class PaymentRetryWindowExpired(ValueError):
    def __init__(self):
        super().__init__("payment_retry_window_expired")


class PaymentService:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.repo = PaymentsRepository(session)
        md = MetaData()
        self._orders = Table("orders", md, autoload_with=session.connection())

    # -------------------------------------------------------------------------
    # Payment intents
    def create_intent(
        self,
        payload: PaymentIntentCreateSchema,
        *,
        provider: Optional[str] = None,
        payment_id: str | None = None,
    ) -> PaymentIntentSchema:
        order_row = self._get_order(payload.order_id)
        if not order_row:
            raise ValueError("order_not_found")

        stock = AgentStockRepository(self.session, order_row["tenant_id"])
        hold = stock.get(payload.order_id)
        if is_on_prem_checkout_hold(hold) or managed_carrier_order(self.session, order_row["tenant_id"], payload.order_id):
            raise ValueError("payment_provider_unavailable")
        storefront_hold = hold is not None and hold.currency is not None
        reservation = None
        if storefront_hold:
            AgentStockRepository.check_payment_scope(self.session, payload.order_id)
            order_row = self._get_order(payload.order_id, lock=True)
            if order_row is None:
                raise ValueError("order_not_found")
            hold = stock.get(payload.order_id)
            if hold.payment_id is not None:
                if payment_id != hold.payment_id or provider != hold.payment_provider:
                    raise ValueError("payment_already_exists")
                reservation = hold
            if hold.state != "held" or (hold.due and not (reservation and hold.dispatch_started)):
                raise ValueError("stock_reservation_unavailable")
            if self.repo.latest_id_for_order(payload.order_id) is not None:
                raise ValueError("payment_already_exists")
            if order_row["total"] <= 0:
                raise ValueError("invalid_payment_amount")

        normalized_provider = (provider or payload.provider or DEV_PROVIDER_NAME).lower()
        is_historic = historic_payment(normalized_provider)
        if order_row["channel"] == "agent":
            quotes = Table("agent_checkout_quotes", MetaData(), autoload_with=self.session.connection())
            reservation = self.session.execute(
                select(quotes).where(quotes.c.order_id == payload.order_id)
            ).mappings().one_or_none()
            if reservation is not None and (
                provider is None or payment_id != reservation.payment_id
                or normalized_provider != (reservation.payment_provider or DEV_PROVIDER_NAME)
            ):
                raise ValueError("agent_order_requires_checkout")

        dispatch_options = {}
        if is_historic:
            if reservation is None or reservation.tenant_id != order_row["tenant_id"]:
                raise ValueError("agent_order_requires_checkout")
            connector = reserved_payment_connector(reservation, session=self.session)
            if reservation.payment_reserved_at is None or reservation.payment_return_url is None:
                raise ValueError("payment_provider_unavailable")
            deadline = reservation.payment_reserved_at + payment_port(normalized_provider).retry_window()
            if datetime.now(timezone.utc) >= deadline:
                raise PaymentRetryWindowExpired()
            dispatch_options = {"retry_deadline": deadline, "return_url": reservation.payment_return_url}
            receipt = load_receipt(
                self.session, tenant_id=reservation.tenant_id,
                order_id=payload.order_id, payment_id=payment_id,
            )
            if receipt is not None:
                dispatch_options["receipt"] = receipt
            amount = Decimal(reservation.terms["total"])
            currency = reservation.terms["currency"]
        else:
            try:
                connector = get_connector(normalized_provider)
            except KeyError:
                raise ValueError("payment_provider_unavailable") from None
            amount = (
                hold.payment_amount if reservation is not None and storefront_hold
                else order_row["total"] if storefront_hold else float(payload.amount)
            )
            currency = hold.currency if storefront_hold else payload.currency.upper()

        payment_id = payment_id or f"pi_{uuid.uuid4().hex[:18]}"
        connector_result = connector.create_intent(
            payment_id=payment_id,
            order_id=payload.order_id,
            amount=amount,
            currency=currency,
            metadata={key: value for key, value in payload.metadata.items() if key != PAYMENT_MARKER},
            **dispatch_options,
        )

        next_action_payload = connector_result.next_action or None
        provider_payload = connector_result.provider_payload or {}
        # The connector distinguishes capture processing from other pending states.
        # Persistence and the public API represent both as pending.
        payment_status: PaymentStatus = (
            "pending" if connector_result.status == "processing" else connector_result.status
        )

        if is_historic:
            payment_status = payment_port(normalized_provider).status_after_create(connector_result.status)

        self.repo.create_intent(
            payment_id=payment_id,
            order_id=payload.order_id,
            amount=amount,
            currency=currency,
            provider=normalized_provider if is_historic else connector.name,
            status=payment_status,
            metadata={key: value for key, value in payload.metadata.items() if key != PAYMENT_MARKER},
            provider_payload=provider_payload,
            client_secret=connector_result.client_secret,
            provider_intent_id=connector_result.provider_intent_id,
            next_action=next_action_payload,
        )
        if is_historic:
            record_registration(
                self.session, tenant_id=reservation.tenant_id, order_id=payload.order_id,
                payment_id=payment_id, status=connector_result.receipt_registration, provider=normalized_provider,
            )
        self.repo.add_event(
            payment_id, "intent.created", {"payload": payload.model_dump()}, None
        )

        if payment_status in TERMINAL_STATUSES:
            self._apply_order_status(payload.order_id, payment_status)

        created_row = self.repo.get_by_id(payment_id)
        if not created_row:
            raise RuntimeError("payment_intent_not_persisted")
        return self._build_intent_model(created_row)

    def refresh_checkout_payment(
        self, quote, *, skip_locked: bool = False, read_only_connector: CheckoutPaymentClient | None = None,
    ) -> None:
        row = self.repo.get_by_id(quote.payment_id, lock=True, skip_locked=skip_locked)
        if (
            row is None or not historic_payment(row["provider"]) or row["provider"] != quote.payment_provider
            or row["status"] in TERMINAL_STATUSES or row["order_id"] != quote.order_id
            or row["tenant_id"] != quote.tenant_id
            or not row["provider_intent_id"]
        ):
            return

        try:
            connector = read_only_connector or reserved_payment_connector(quote, session=self.session)
            result = connector.fetch_payment(
                provider_intent_id=row["provider_intent_id"],
                payment_id=quote.payment_id,
                order_id=quote.order_id,
                amount=Decimal(quote.terms["total"]),
                currency=quote.terms["currency"],
                verify_shop=read_only_connector is not None,
            )
        except ValueError as exc:
            if payment_port(row["provider"]).read_failure(exc) == "payment_mismatch":
                payment_discrepancies.record_invalid_response(quote.tenant_id, quote.order_id, "payment", row["id"])
            return

        record_registration(
            self.session, tenant_id=quote.tenant_id, order_id=quote.order_id,
            payment_id=quote.payment_id, status=result.receipt_registration, provider=row["provider"],
        )
        status = "pending" if result.status == "processing" else result.status
        action = result.next_action or {}
        if status != row["status"] or action != (row["next_action"] or {}):
            self.repo.update_intent(quote.payment_id, status=status, next_action=action)
            self.repo.add_event(quote.payment_id, "intent.reconciled", {"status": status}, None)
            self._apply_order_status(quote.order_id, status)
        payment_discrepancies.resolve(self.session, quote.tenant_id, quote.order_id, "payment", row["id"])

    def refresh_pending_test_receipt(self, payment, connector: CheckoutPaymentClient) -> None:
        """Read registration on an already verified payment locked by the caller."""
        scope = {"tenant_id": payment["tenant_id"], "order_id": payment["order_id"], "payment_id": payment["id"]}
        # The source payment receipt can settle independently of a refund.
        if payment["status"] not in {"succeeded", "refunded"} or not has_pending_registration(self.session, **scope):
            return
        result = connector.fetch_payment(**self._test_payment_terms(payment), verify_shop=True)
        if result.status == "succeeded":
            finish_pending_registration(self.session, **scope, status=result.receipt_registration)

    def _expire_queued_adapter(self, row, hold):
        if not hold.dispatch_started:
            from ..services.checkout_adapter_flow import expire_queued_payment

            if expire_queued_payment(self.session, hold.tenant_id, hold.order_id, row["id"]):
                self.repo.update_intent(row["id"], status="cancelled", next_action={})
                self._apply_order_status(hold.order_id, "cancelled", stock_state="expired")

    def expire_agent_stock(self, quote, hold) -> None:
        """Called with the quote locked against payment dispatch."""
        if hold is None or hold.state != "held" or not hold.due:
            return

        row = self.repo.get_by_id(quote.payment_id, lock=True)
        if row is None:
            # A sandbox provider can have accepted a request whose response was lost.
            # Without its payment ID, a status lookup is unavailable.
            if not hold.dispatch_started:
                self._apply_order_status(quote.order_id, "cancelled", stock_state="expired")
            return

        if (row.get("metadata") or {}).get(PAYMENT_MARKER):
            self._expire_queued_adapter(row, hold)
            return
        status = row["status"]
        if row["order_id"] != quote.order_id:
            return
        if status in TERMINAL_STATUSES:
            self._apply_order_status(quote.order_id, status)
        elif historic_payment(row["provider"]):
            self.refresh_checkout_payment(quote)
        elif row["provider"] == DEV_PROVIDER_NAME:
            self.cancel_intent(quote.payment_id)

    def expire_storefront_stock(self, order_id: str, tenant_id: str) -> None:
        order = self._get_order(order_id, lock=True, skip_locked=True)
        if order is None or order["tenant_id"] != tenant_id:
            return

        stock = AgentStockRepository(self.session, tenant_id)
        hold = stock.get(order_id)
        if hold is None or hold.currency is None or hold.state != "held" or not hold.due:
            return
        if is_on_prem_checkout_hold(hold):
            snapshot = snapshot_for_hold(self.session, hold)
            if snapshot is not None and snapshot["confirmed_at"] is not None:
                return
            self.cancel_unpaid_storefront_order(order_id, stock, stock_state="expired")
            return

        payment_id = self.repo.latest_id_for_order(order_id)
        if payment_id is None:
            # An ambiguous provider attempt can still settle against this hold.
            if not hold.dispatch_started:
                self._apply_order_status(order_id, "cancelled", stock_state="expired")
            return

        # A payment callback takes the payment lock before updating the order.
        row = self.repo.get_by_id(payment_id, lock=True, skip_locked=True)
        if row is None:
            return
        if (row.get("metadata") or {}).get(PAYMENT_MARKER):
            self._expire_queued_adapter(row, hold)
            return
        if row["status"] in TERMINAL_STATUSES:
            self._apply_order_status(order_id, row["status"])
        elif row["provider"] == DEV_PROVIDER_NAME:
            self.cancel_intent(payment_id, stock_state="expired")
        elif historic_payment(row["provider"]) and hold.payment_id == payment_id:
            self.refresh_checkout_payment(hold, skip_locked=True)

    def get_intent(self, payment_id: str) -> PaymentIntentSchema:
        row = self.repo.get_by_id(payment_id)
        if not row:
            raise ValueError("payment_not_found")
        return self._build_intent_model(row)

    def cancel_unpaid_storefront_order(
        self, order_id: str, stock: AgentStockRepository, *, stock_state: str = "released",
    ) -> None:
        self.session.execute(
            update(self._orders)
            .where(self._orders.c.id == order_id, self._orders.c.tenant_id == stock.tenant_id)
            .values(status="cancelled", updated_at=datetime.now(timezone.utc))
        )
        stock.settle(order_id, stock_state)

    def cancel_intent(
        self, payment_id: str, *, stock_state: str | None = None,
    ) -> PaymentIntentSchema:
        row = self.repo.get_by_id(payment_id, lock=True)
        if not row:
            raise ValueError("payment_not_found")
        AgentStockRepository.check_payment_scope(self.session, row["order_id"])
        if (row.get("metadata") or {}).get(PAYMENT_MARKER):
            raise ValueError("payment_provider_unavailable")
        if historic_payment(row["provider"]):
            connector = self._reserved_test_connector(row)
            if row["status"] in TERMINAL_STATUSES:
                return self._build_intent_model(row)
            try:
                result = connector.cancel_test_payment(**self._test_payment_terms(row))
            except ValueError as exc:
                if payment_port(row["provider"]).read_failure(exc) == "payment_mismatch":
                    payment_discrepancies.record_invalid_response(row["tenant_id"], row["order_id"], "payment", row["id"])
                raise
            record_registration(
                self.session, tenant_id=row["tenant_id"], order_id=row["order_id"],
                payment_id=payment_id, status=result.receipt_registration, provider=row["provider"],
            )
            status = "pending" if result.status == "processing" else result.status
            action = result.next_action or {}
            if status != row["status"] or action != (row["next_action"] or {}):
                self.repo.update_intent(payment_id, status=status, next_action=action)
                self.repo.add_event(payment_id, "intent.reconciled", {"status": status}, None)
                self._apply_order_status(row["order_id"], status)
            payment_discrepancies.resolve(self.session, row["tenant_id"], row["order_id"], "payment", row["id"])
            return self._build_intent_model(self.repo.get_by_id(payment_id))
        if row["status"] in TERMINAL_STATUSES:
            return self._build_intent_model(row)

        try:
            connector = get_connector(row["provider"])
        except KeyError:
            raise ValueError("payment_provider_unavailable") from None
        result = connector.cancel_intent(
            payment_id=payment_id, provider_intent_id=row.get("provider_intent_id")
        )

        merged_payload = dict(row.get("provider_payload") or {})
        if result.provider_payload:
            merged_payload.update(result.provider_payload)

        self.repo.update_intent(
            payment_id,
            status=result.status,
            provider_payload=merged_payload,
            next_action=None,
        )
        self.repo.add_event(
            payment_id,
            "intent.cancelled",
            {"provider_payload": result.provider_payload},
            None,
        )
        self._apply_order_status(
            row["order_id"], result.status,
            stock_state=stock_state if result.status == "cancelled" else None,
        )
        updated = self.repo.get_by_id(payment_id)
        if not updated:
            raise RuntimeError("payment_not_found_after_cancel")
        return self._build_intent_model(updated)

    # -------------------------------------------------------------------------
    # Refunds
    def _reserved_test_connector(self, payment: dict[str, Any]) -> CheckoutPaymentClient:
        reservation = self._test_payment_reservation(payment)
        return reserved_payment_connector(reservation, session=self.session)

    def _test_payment_reservation(self, payment: dict[str, Any]):
        tenant_id = self.session.scalar(text("SELECT current_setting('app.tenant_id', true)"))
        order_id = payment["order_id"]
        order = self._get_order(order_id)
        if order is None or order["tenant_id"] != tenant_id or payment["tenant_id"] != tenant_id:
            raise ValueError("payment_not_found")

        if order["channel"] == "agent":
            quotes = Table("agent_checkout_quotes", MetaData(), autoload_with=self.session.connection())
            reservation = self.session.execute(select(quotes).where(
                quotes.c.payment_id == payment["id"],
                quotes.c.order_id == order_id,
                quotes.c.tenant_id == tenant_id,
            )).mappings().one_or_none()
        elif order["channel"] == "web":
            reservation = AgentStockRepository(self.session, tenant_id).get(order_id)
            if reservation is not None and single_account_reference(reservation.payment_provider, reservation.payment_secret_ref):
                # Storefront checkout always reserves an explicit shop profile.
                raise ValueError("payment_provider_unavailable")
        else:
            raise ValueError("payment_provider_unavailable")

        if (
            reservation is None or reservation.payment_id != payment["id"]
            or reservation.payment_provider != payment["provider"]
            or not historic_payment(payment["provider"]) or not payment["provider_intent_id"]
            or not isinstance(reservation.terms, dict)
            or reservation.terms.get("currency") != payment["currency"]
        ):
            raise ValueError("payment_provider_unavailable")
        try:
            expected_amount = Decimal(str(reservation.terms.get("total")))
        except InvalidOperation:
            raise ValueError("payment_provider_unavailable") from None
        if not expected_amount.is_finite() or expected_amount != payment["amount"]:
            raise ValueError("payment_provider_unavailable")
        return reservation

    @staticmethod
    def _test_payment_terms(payment: dict[str, Any]) -> dict[str, Any]:
        return {
            "payment_id": payment["id"],
            "order_id": payment["order_id"],
            "provider_intent_id": payment["provider_intent_id"],
            "amount": payment["amount"],
            "currency": payment["currency"],
        }

    def _reserve_test_refund(
        self, payment: dict[str, Any], amount: Decimal, request_key: str | None,
        *, allocation=None, owner_revision=None, recheck=None,
    ) -> dict[str, Any]:
        if not request_key or len(request_key) > 255:
            raise ValueError("refund_idempotency_key_required")
        key_hash = sha256(request_key.encode()).hexdigest()
        refunds = self.repo.list_refunds_for_payment(payment["id"])
        for refund in refunds:
            if refund["request_key_hash"] == key_hash:
                if refund["amount"] != amount or (refund["payload"] or {}).get(fiscal.ITEMIZED):
                    raise ValueError("refund_idempotency_conflict")
                return refund

        if payment["status"] != "succeeded":
            raise ValueError("payment_not_refundable")
        reserved = sum(refund["amount"] for refund in refunds if refund["status"] != "failed")
        remaining = payment["amount"] - reserved - amount
        port = payment_port(payment["provider"])
        if remaining < 0:
            raise InvalidRefundAmount()
        try:
            port.validate_refund_amount(amount, payment["amount"], remaining)
        except ValueError:
            raise InvalidRefundAmount() from None
        refund_id = f"pr_{uuid.uuid4().hex}"
        self.repo.create_refund(
            refund_id, payment["id"], amount, payment["currency"], "created",
            {fiscal.ITEMIZED: True} if allocation is not None else {},
            request_key_hash=key_hash,
            retry_deadline=datetime.now(timezone.utc) + port.retry_window() - timedelta(minutes=1),
        )
        if allocation is not None:
            fiscal.save_allocation(self.session, payment["tenant_id"], refund_id, owner_revision, allocation)
        self.session.commit()
        # The reservation survives a lost response. Retake the payment lock
        # before reading the dispatch state or applying a provider result.
        if recheck is not None:
            recheck()
        self.repo.get_by_id(payment["id"], lock=True)
        return self.repo.get_refund(refund_id)

    @staticmethod
    def _refund_receipt_pending(payment, refund) -> bool:
        payload = refund["payload"] or {}
        return (
            refund["status"] == "succeeded" and bool(refund["provider_refund_id"])
            and (
                (payload.get(fiscal.ITEMIZED) and payment["status"] in {"succeeded", "refunded"}
                 and payload.get("receipt_registration") in {None, "pending"})
                or (payment["status"] == "refunded" and payment["amount"] == refund["amount"]
                    and payload.get("receipt_registration") == "pending")
            )
        )

    def _dispatch_test_refund(
        self, payment: dict[str, Any], refund: dict[str, Any], connector: CheckoutPaymentClient,
        *, refresh: bool = False,
    ) -> PaymentRefundSchema:
        # Only an explicit read can refresh a completed refund. An idempotent
        # POST returns the committed result even if the receipt is still pending.
        receipt_only = refresh and self._refund_receipt_pending(payment, refund)
        if refund["status"] in {"succeeded", "failed"} and not receipt_only:
            return self._build_refund_model(refund)
        known_refund = receipt_only or (refund["status"] == "pending" and bool(refund["provider_refund_id"]))
        tenant_id, order_id, payment_id = payment["tenant_id"], payment["order_id"], payment["id"]
        on_source_verified = partial(
            payment_discrepancies.resolve_verified_source_payment, tenant_id, order_id, payment_id,
        )
        terms = self._test_payment_terms(payment)
        terms["payment_amount"] = terms.pop("amount")
        payload = refund["payload"] or {}
        if payload.get(fiscal.ITEMIZED) and not known_refund:
            terms["receipt"] = fiscal.provider_receipt(self.session, payment, refund)
        try:
            result = connector.dispatch_test_refund(
                **terms, amount=refund["amount"], refund_id=refund["id"],
                retry_deadline=refund["retry_deadline"], provider_refund_id=refund["provider_refund_id"],
                on_payment_verified=on_source_verified if known_refund else None,
            )
            if receipt_only and result.status != "succeeded":
                raise RefundResponseMismatch("refund_read_mismatch")
            refunds = self.repo.list_refunds_for_payment(payment_id)
            if any(
                other["id"] != refund["id"] and other["provider_refund_id"] == result.provider_refund_id
                for other in refunds
            ):
                raise RefundResponseMismatch("refund_read_mismatch")
        except ValueError as exc:
            failure = ("refund_mismatch" if isinstance(exc, RefundResponseMismatch)
                       else payment_port(payment["provider"]).read_failure(exc))
            if known_refund and failure in {"payment_mismatch", "refund_mismatch"}:
                operation = "payment" if failure == "payment_mismatch" else "refund"
                operation_id = payment_id if operation == "payment" else refund["id"]
                payment_discrepancies.record_invalid_response(tenant_id, order_id, operation, operation_id)
            raise
        # Do not copy the payment receipt or the provider's raw response.
        # The 0.1.0 connector does not expose a refund registration status.
        registration = payment_port(payment["provider"]).registration(getattr(result, "receipt_registration", None))
        if ((payload.get(fiscal.ITEMIZED) or refund["amount"] == payment["amount"])
                and registration is not None
                and payload.get("receipt_registration") not in ("succeeded", "canceled")):
            payload = {**payload, "receipt_registration": registration}
        if receipt_only:
            if payload != refund["payload"]:
                self.repo.update_refund(refund["id"], payload=payload)
        else:
            self.repo.update_refund(
                refund["id"], status=result.status, provider_refund_id=result.provider_refund_id, payload=payload,
            )
        if not receipt_only and result.status == "succeeded":
            refunded = refund["amount"] + sum(
                other["amount"] for other in refunds
                if other["id"] != refund["id"] and other["status"] == "succeeded"
            )
            if refunded == payment["amount"]:
                self.repo.update_intent(payment["id"], status="refunded", next_action={})
                self._apply_order_status(payment["order_id"], "refunded")
        if known_refund:
            payment_discrepancies.resolve(self.session, tenant_id, order_id, "refund", refund["id"])
        return self._build_refund_model(self.repo.get_refund(refund["id"]))

    def fiscal_refund_payment(self, tenant_id, order_id, payment_id=None):
        latest_id = self.repo.latest_id_for_order(order_id)
        payment = self.repo.get_by_id(latest_id, lock=payment_id is not None) if latest_id else None
        if (payment is None or payment["tenant_id"] != tenant_id or payment["order_id"] != order_id
                or not fiscal.enabled(payment["provider"])
                or (payment_id is not None and payment_id != latest_id)):
            raise ValueError("fiscal_refund_not_found")
        return payment

    def fiscal_refund_options(self, payment):
        snapshot = fiscal.original_receipt(self.session, payment)
        refunds = sorted(self.repo.list_refunds_for_payment(payment["id"]), key=lambda row: (row["created_at"], row["id"]))
        allocations = fiscal.load_allocations(self.session, payment)
        lines, blocked = fiscal.available_lines(snapshot.receipt if snapshot else None, refunds, allocations, payment["provider"])
        if payment["status"] != "succeeded":
            blocked = "fiscal_refund_payment_not_refundable"
        elif blocked is None and snapshot.registration_status != "succeeded":
            blocked = "fiscal_refund_receipt_not_registered"
        elif blocked is None and not any(Decimal(line["available_quantity"]) > 0 for line in lines):
            blocked = "fiscal_refund_line_unavailable"
        return lines, blocked, refunds, allocations

    def create_fiscal_refund(self, payment, requested, request_key, owner_revision, recheck):
        selected = fiscal.normalized_lines(requested)
        lines, blocked, refunds, allocations = self.fiscal_refund_options(payment)
        key_hash = sha256(request_key.encode()).hexdigest()
        refund = next((row for row in refunds if row["request_key_hash"] == key_hash), None)
        if refund is not None:
            saved = allocations.get(refund["id"], [])
            if selected != {line["line_id"]: Decimal(line["quantity"]) for line in saved}:
                raise ValueError("fiscal_refund_idempotency_conflict")
            if refund["status"] in {"failed", "succeeded"} or refund["provider_refund_id"]:
                return fiscal.result_view(refund, saved), False
            if fiscal.allocation_revision(self.session, payment["tenant_id"], refund["id"]) != owner_revision:
                raise ValueError("fiscal_refund_owner_changed")
            if datetime.now(timezone.utc) >= refund["retry_deadline"]:
                return fiscal.result_view(refund, saved), True
        elif blocked is not None:
            raise ValueError(blocked)

        try:
            connector = self._reserved_test_connector(payment)
        except ValueError:
            if refund is not None:
                return fiscal.result_view(refund, saved), True
            raise ValueError("fiscal_refund_provider_unavailable") from None
        if not fiscal.connector_accepts_receipt(connector):
            if refund is not None:
                return fiscal.result_view(refund, saved), True
            raise ValueError("fiscal_refund_provider_unavailable")
        if refund is None:
            saved = fiscal.allocate(lines, selected, payment["provider"])
            amount = sum(Decimal(line["amount"]) for line in saved)
            if amount >= payment["amount"]:
                raise ValueError("fiscal_refund_invalid_amount")
            try:
                refund = self._reserve_test_refund(
                    payment, amount, request_key, allocation=saved, owner_revision=owner_revision, recheck=recheck,
                )
            except InvalidRefundAmount:
                raise ValueError("fiscal_refund_invalid_amount") from None
        try:
            self._dispatch_test_refund(payment, refund, connector)
        except ValueError:
            if refund["status"] == "created":
                self.repo.update_refund(refund["id"], status="pending")
            result = self.repo.get_refund(refund["id"])
            return fiscal.result_view(result, saved), True
        return fiscal.result_view(self.repo.get_refund(refund["id"]), saved), False

    def create_refund(
        self,
        payload: PaymentRefundCreateSchema,
        *,
        provider: Optional[str] = None,
        request_key: str | None = None,
    ) -> PaymentRefundSchema:
        payment_row = self.repo.get_by_id(payload.payment_id, lock=True)
        if not payment_row:
            raise ValueError("payment_not_found")
        AgentStockRepository.check_payment_scope(self.session, payment_row["order_id"])
        if (payment_row.get("metadata") or {}).get(PAYMENT_MARKER):
            raise ValueError("fiscal_refund_lines_required")

        normalized_provider = payment_row["provider"]
        if historic_payment(normalized_provider):
            reservation = self._test_payment_reservation(payment_row)
            if fiscal.enabled(normalized_provider) and payload.amount != payment_row["amount"]:
                mode = fiscal.receipt_mode(self.session, payment_row, reservation)
                if mode != "disabled":
                    # Previously reserved operations can still report their outcome.
                    key_hash = sha256(request_key.encode()).hexdigest() if request_key else None
                    prior = next(
                        (row for row in self.repo.list_refunds_for_payment(payment_row["id"])
                         if key_hash and row["request_key_hash"] == key_hash and row["amount"] == payload.amount
                         and not (row["payload"] or {}).get(fiscal.ITEMIZED)),
                        None,
                    )
                    if prior is not None:
                        return self._build_refund_model(prior)
                    raise ValueError("fiscal_refund_lines_required" if mode == "with_payment"
                                     else "fiscal_refund_snapshot_unavailable")
            connector = reserved_payment_connector(reservation, session=self.session)
            refund = self._reserve_test_refund(payment_row, payload.amount, request_key)
            return self._dispatch_test_refund(payment_row, refund, connector)
        if provider and provider != normalized_provider:
            raise ValueError("payment_provider_unavailable")
        try:
            connector = get_connector(normalized_provider)
        except KeyError:
            raise ValueError("payment_provider_unavailable") from None

        amount = payload.amount
        currency = payment_row["currency"]
        refund_id = f"pr_{uuid.uuid4().hex[:18]}"

        connector_result = connector.create_refund(
            payment_id=payload.payment_id,
            provider_intent_id=payment_row.get("provider_intent_id"),
            amount=amount,
            currency=currency,
        )

        payload_dict = connector_result.payload or {}
        self.repo.create_refund(
            refund_id=refund_id,
            payment_id=payload.payment_id,
            amount=amount,
            currency=currency,
            status=connector_result.status,
            payload=payload_dict,
            provider_refund_id=connector_result.provider_refund_id,
        )

        self.repo.add_event(
            payload.payment_id,
            "refund.created",
            {"refund_id": refund_id, "payload": payload_dict},
            None,
        )

        if connector_result.status == "succeeded":
            self.repo.update_intent(
                payload.payment_id,
                status="refunded",
                provider_payload=_merge_payloads(
                    payment_row.get("provider_payload"), {"refund_id": refund_id}
                ),
                next_action=None,
            )
            self._apply_order_status(payment_row["order_id"], "refunded")

        refund_row = self.repo.get_refund(refund_id)
        if not refund_row:
            raise RuntimeError("refund_not_persisted")
        return self._build_refund_model(refund_row)

    def refresh_known_test_refund(self, payment, refund_id: str, connector: CheckoutPaymentClient) -> None:
        """Refresh a refund whose source payment is already locked by the caller."""
        row = self.repo.get_refund(refund_id)
        if (
            row is not None and row["payment_id"] == payment["id"]
            and row["currency"] == payment["currency"] and row["retry_deadline"] is not None
            and row["provider_refund_id"]
            and ((payment["status"] == "succeeded" and row["status"] == "pending")
                 or self._refund_receipt_pending(payment, row))
        ):
            self._dispatch_test_refund(payment, row, connector, refresh=True)

    def get_refund(self, refund_id: str) -> PaymentRefundSchema:
        row = self.repo.get_refund(refund_id)
        if not row:
            raise ValueError("refund_not_found")
        if row.get("retry_deadline") is not None:
            payment = self.repo.get_by_id(row["payment_id"], lock=True)
            if payment is None:
                raise ValueError("refund_not_found")
            connector = self._reserved_test_connector(payment)
            row = self.repo.get_refund(refund_id)
            if row["provider_refund_id"] and (row["status"] == "pending" or self._refund_receipt_pending(payment, row)):
                return self._dispatch_test_refund(payment, row, connector, refresh=True)
        return self._build_refund_model(row)

    # -------------------------------------------------------------------------
    # Webhooks
    def process_webhook(
        self,
        provider: str,
        *,
        raw_body: bytes,
        body: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> PaymentIntentSchema:
        connector = get_connector(provider)
        if not connector.verify_signature(body=raw_body, headers=headers):
            raise ValueError("invalid_signature")

        event = connector.parse_webhook(body=body, headers=headers)
        payment_row = None
        if event.provider_intent_id:
            payment_row = self.repo.get_by_provider_intent(
                connector.name, event.provider_intent_id
            )
        if not payment_row and "payment_id" in event.payload:
            payment_row = self.repo.get_by_id(str(event.payload["payment_id"]))

        if (not payment_row or payment_row["provider"] != connector.name
                or (payment_row.get("metadata") or {}).get(PAYMENT_MARKER)):
            raise ValueError("payment_not_found")

        payment_row = self.repo.get_by_id(payment_row["id"], lock=True)
        if (not payment_row or payment_row["provider"] != connector.name
                or (payment_row.get("metadata") or {}).get(PAYMENT_MARKER)):
            raise ValueError("payment_not_found")
        has_hold = AgentStockRepository.check_payment_scope(self.session, payment_row["order_id"])
        if has_hold and payment_row["status"] in TERMINAL_STATUSES:
            return self._build_intent_model(payment_row)

        merged_payload = _merge_payloads(payment_row.get("provider_payload"), event.payload)
        next_action = payment_row.get("next_action")
        if event.status in TERMINAL_STATUSES:
            next_action = {}

        self.repo.update_intent(
            payment_row["id"],
            status=event.status,
            provider_payload=merged_payload,
            next_action=next_action,
        )
        self.repo.add_event(
            payment_row["id"],
            event.event_type,
            event.payload,
            event.provider_event_id,
        )
        self._apply_order_status(payment_row["order_id"], event.status)

        updated = self.repo.get_by_id(payment_row["id"])
        if not updated:
            raise RuntimeError("payment_not_found_after_webhook")
        return self._build_intent_model(updated)

    # -------------------------------------------------------------------------
    # Helpers
    def _get_order(
        self, order_id: str, *, lock: bool = False, skip_locked: bool = False,
    ) -> Optional[Dict[str, Any]]:
        return payment_order(self.session, order_id, lock=lock, skip_locked=skip_locked)

    def _apply_order_status(
        self, order_id: str, payment_status: PaymentStatus, *, stock_state: str | None = None,
    ) -> None:
        apply_payment_order_status(self.session, order_id, payment_status, stock_state=stock_state)

    def _build_intent_model(self, row: Dict[str, Any]) -> PaymentIntentSchema:
        next_action_payload = row.get("next_action")
        next_action = None
        if isinstance(next_action_payload, dict) and next_action_payload:
            next_action = NextAction(**next_action_payload)

        metadata = dict(row.get("metadata") or {})

        return PaymentIntentSchema(
            id=row["id"],
            order_id=row["order_id"],
            amount=row["amount"],
            currency=row["currency"],
            provider=row["provider"],
            provider_intent_id=row.get("provider_intent_id"),
            status=row["status"],
            metadata=metadata,
            next_action=next_action,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _build_refund_model(self, row: Dict[str, Any]) -> PaymentRefundSchema:
        payload = dict(row["payload"] or {})
        if row.get("retry_deadline") is not None:
            payload.pop(fiscal.ITEMIZED, None)
        return PaymentRefundSchema(
            id=row["id"],
            payment_id=row["payment_id"],
            amount=row["amount"],
            currency=row["currency"],
            status=row["status"],
            provider_refund_id=row.get("provider_refund_id"),
            payload=payload,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


def _merge_payloads(
    original: Optional[Mapping[str, Any]], incoming: Optional[Mapping[str, Any]]
) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    if isinstance(original, Mapping):
        result.update(original)
    if isinstance(incoming, Mapping):
        result.update(incoming)
    return result

