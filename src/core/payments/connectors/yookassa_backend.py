"""Select the explicitly enabled sandbox transport, keeping Core's error contract."""

import os
from functools import cache, wraps

from .yookassa import YooKassaError, YooKassaReadMismatch, YooKassaTestConnector


@cache
def _external_connector():
    from onesell_connector_yookassa.yookassa import (
        YooKassaError as ExternalError,
        YooKassaReadMismatch as ExternalReadMismatch,
        YooKassaTestConnector as ExternalConnector,
    )

    def translate_errors(method):
        @wraps(method)
        def translated(*args, **kwargs):
            try:
                return method(*args, **kwargs)
            except ExternalReadMismatch as exc:
                raise YooKassaReadMismatch(exc.operation) from None
            except ExternalError as exc:
                raise YooKassaError(str(exc)) from None
        return translated

    class ExternalYooKassaAdapter(ExternalConnector):
        verify_shop = translate_errors(ExternalConnector.verify_shop)
        create_intent = translate_errors(ExternalConnector.create_intent)
        fetch_payment = translate_errors(ExternalConnector.fetch_payment)
        cancel_test_payment = translate_errors(ExternalConnector.cancel_test_payment)
        dispatch_test_refund = translate_errors(ExternalConnector.dispatch_test_refund)
        cancel_intent = translate_errors(ExternalConnector.cancel_intent)
        create_refund = translate_errors(ExternalConnector.create_refund)
        parse_webhook = translate_errors(ExternalConnector.parse_webhook)
        verify_signature = translate_errors(ExternalConnector.verify_signature)

    return ExternalYooKassaAdapter


def yookassa_connector_type():
    backend = os.getenv("YOOKASSA_TEST_CONNECTOR", "builtin") or "builtin"
    if backend == "builtin":
        return YooKassaTestConnector
    if backend == "external":
        try:
            return _external_connector()
        except ImportError:
            raise ValueError("payment_provider_unavailable") from None
    raise ValueError("payment_provider_unavailable")
