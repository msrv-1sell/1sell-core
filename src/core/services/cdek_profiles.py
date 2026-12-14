"""Resolve a current or exact historical CDEK identity, never an arbitrary fallback."""

import os

from ..mw.tenant import integration_access_mode
from .cdek_shipments import Profile, ShipmentService
from .checkout_provider_profiles import (
    decrypt_credentials,
    profile_lock,
    seller_profile,
    seller_provider_allowed,
)
from .checkout_provider_schemas import CdekSettings
from .checkout_shipping import (
    build_cdek,
    cdek_configuration,
    operator_cdek_configuration,
)


def current(session, tenant_id):
    profile_lock(session, tenant_id, "cdek")
    _, config = cdek_configuration(tenant_id, session=session)
    if config is None or not config.profile.delivery_mode:
        return None
    return Profile(tenant_id, config.fingerprint, config.client, config.version)


def historical(session, tenant_id, version, fingerprint):
    if integration_access_mode() != "saas" or os.getenv("CDEK_TEST_ENABLED") != "1":
        return None
    profile_lock(session, tenant_id, "cdek")
    if version is None:
        _, config = operator_cdek_configuration(tenant_id)
    else:
        if not seller_provider_allowed(tenant_id, "cdek"):
            return None
        row = seller_profile(session, tenant_id, "cdek", version=version)
        if row is None or row.settings is None:
            return None
        config = build_cdek(
            tenant_id,
            CdekSettings.model_validate(row.settings),
            **decrypt_credentials(row),
            version=row.version,
        )
    if config is None or config.fingerprint != fingerprint or not config.profile.delivery_mode:
        return None
    return Profile(tenant_id, config.fingerprint, config.client, config.version)


def shipment_service():
    return ShipmentService(current, historical)
