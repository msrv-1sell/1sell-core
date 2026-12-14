from __future__ import annotations

import os
from typing import Dict

from .base import PaymentConnector
from .dev import DevPaymentConnector, DEV_PROVIDER_NAME
from .yookassa import YOOKASSA_TEST_PROVIDER_NAME
from .yookassa_backend import yookassa_connector_type

_REGISTRY: Dict[str, PaymentConnector] = {
    DEV_PROVIDER_NAME: DevPaymentConnector(),
}


def dev_payments_enabled() -> bool:
    return (
        os.getenv("ENV", "").lower() in {"dev", "development", "test"}
        and os.getenv("ENVIRONMENT", "").lower() in {"", "dev", "development", "test"}
    )


def get_connector(provider: str) -> PaymentConnector:
    normalized = provider.lower()
    if normalized == YOOKASSA_TEST_PROVIDER_NAME:
        if not dev_payments_enabled():
            raise ValueError("payment_provider_unavailable")
        return yookassa_connector_type().from_env()
    if normalized == DEV_PROVIDER_NAME and not dev_payments_enabled():
        raise ValueError("payment_provider_unavailable")
    if normalized not in _REGISTRY:
        raise KeyError(f"Unknown payment provider: {provider}")
    return _REGISTRY[normalized]


def register_connector(provider: str, connector: PaymentConnector) -> None:
    _REGISTRY[provider.lower()] = connector

