"""Resolve a current or exact historical carrier identity."""

from ..mw.tenant import integration_access_mode
from .cdek_shipments import Profile, ShipmentService
from .checkout_legacy_ports import legacy_port, pin_for
from .checkout_provider_profiles import decrypt_credentials, profile_lock, seller_profile, seller_provider_allowed
from .checkout_shipping import build_carrier, carrier_configuration, operator_carrier_configuration


def current(session, tenant_id, provider):
    pin = pin_for("shipping", provider, persisted=True)
    if pin is None:
        return None
    profile_lock(session, tenant_id, pin.adapter_id)
    _, config = carrier_configuration(tenant_id, session=session, adapter_id=pin.adapter_id)
    if config is None or not config.profile.delivery_mode:
        return None
    return Profile(tenant_id, config.fingerprint, config.client, config.version)


def historical(session, tenant_id, provider, version, fingerprint):
    pin = pin_for("shipping", provider, persisted=True)
    if pin is None or integration_access_mode() != "saas" or pin.env("enabled") != "1":
        return None
    profile_lock(session, tenant_id, pin.adapter_id)
    if version is None:
        _, config = operator_carrier_configuration(tenant_id, adapter_id=pin.adapter_id)
    else:
        if not seller_provider_allowed(tenant_id, pin.adapter_id):
            return None
        row = seller_profile(session, tenant_id, pin.adapter_id, version=version)
        if row is None or row.settings is None:
            return None
        port = legacy_port("shipping", pin.adapter_id)
        config = build_carrier(tenant_id, port.adapter.parse_settings(row.settings),
                               decrypt_credentials(row), port=port, version=row.version)
    if config is None or config.fingerprint != fingerprint or not config.profile.delivery_mode:
        return None
    return Profile(tenant_id, config.fingerprint, config.client, config.version)


def shipment_service():
    return ShipmentService(current, historical)
