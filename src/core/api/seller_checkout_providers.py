"""Seller-managed sandbox adapters, with provider checks outside write locks."""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Body
from pydantic import ValidationError
from sqlalchemy import text

from ..mw.auth import SELLER_PREFIX
from ..payments.checkout_config import configured_payment, operator_payment_configuration, storefront_payment_status
from ..services.checkout_legacy_ports import kind_for, legacy_port
from ..services.checkout_provider_profiles import (
    append_profile,
    audit_profile,
    decrypt_credentials,
    last_credential_revision,
    profile_lock,
    provider_encryption_key,
    seller_profile,
    seller_provider_allowed,
    seller_return_url,
)
from ..services.checkout_provider_schemas import (
    CheckStatus,
    Provider,
    ProviderCheck,
    ProviderChecked,
    ProviderSettings,
    VersionInput,
)
from ..services.saas_legal import require_store_policy
from ..services.checkout_shipping import carrier_configuration, operator_carrier_configuration, shipping_signing_key
from ..services.seller_memberships import require_membership, seller_error
from .seller_memberships import SellerUser, TenantId
from .seller_operations import seller_session

router = APIRouter(prefix=SELLER_PREFIX + "/shops/{tenant_id}/checkout-providers", tags=["seller"])


def _port(provider):
    kind = kind_for(provider)
    if kind is None:
        raise ValueError("provider_disabled")
    return legacy_port(kind, provider)


def _check_installed(session, tenant_id, provider):
    port = _port(provider)
    if port.pin.env("enabled") != "1":
        raise ValueError("provider_disabled")
    if port.pin.kind == "payment":
        seller_return_url(session, tenant_id)
    else:
        shipping_signing_key()


def _can_manage(session, tenant_id, provider) -> bool:
    if not seller_provider_allowed(tenant_id, provider) or provider_encryption_key() is None:
        return False
    try:
        _check_installed(session, tenant_id, provider)
        last = last_credential_revision(session, tenant_id, provider)
        if last is not None:
            decrypt_credentials(last)
    except (ValueError, ImportError):
        return False
    return True


def _require_management(session, tenant_id, provider, *, require_adapter=True):
    if not seller_provider_allowed(tenant_id, provider):
        raise seller_error(403, "checkout_provider_management_forbidden")
    if provider_encryption_key() is None:
        raise seller_error(503, "checkout_provider_storage_unavailable")
    try:
        if require_adapter:
            _check_installed(session, tenant_id, provider)
        last = last_credential_revision(session, tenant_id, provider)
        if last is not None:
            decrypt_credentials(last)
    except (ValueError, ImportError):
        raise seller_error(503, "checkout_provider_unavailable") from None


def _settings(session, tenant_id, provider) -> ProviderSettings:
    row = seller_profile(session, tenant_id, provider)
    settings = None
    kind = kind_for(provider)
    if kind == "payment":
        if row is not None:
            status = storefront_payment_status(tenant_id, session=session, adapter_id=provider)
        else:
            status, config = operator_payment_configuration(tenant_id, provider)
            if config is not None:
                fields = {"shop_id": config.shop_id}
                if config.receipt is not None:
                    fields["receipt"] = {key: value for key, value in vars(config.receipt).items() if value is not None}
                    fields["receipt"]["mode"] = "with_payment"
                port = _port(provider)
                settings = port.adapter.public_settings(port.adapter.parse_settings(fields))
    elif kind == "shipping":
        if row is not None:
            status, _ = carrier_configuration(tenant_id, session=session, adapter_id=provider)
        else:
            status, config = operator_carrier_configuration(tenant_id, adapter_id=provider)
            if config is not None:
                settings = config.port.adapter.public_settings(config.profile)
    else:
        status = "disabled"
    source = "none" if status == "disabled" else "operator"
    if row is not None:
        source, settings = "seller", row.settings
    return ProviderSettings(provider=provider, status=status, source=source, version=row.version if row else None,
                            can_manage=_can_manage(session, tenant_id, provider), settings=settings)


def _parse_payload(port, payload):
    try:
        return port.adapter.parse_write(payload)
    except ValidationError:
        raise seller_error(422, "checkout_provider_invalid_input") from None


def _validate_shop_offers(session, tenant_id, port, settings):
    offers = set(port.adapter.offer_ids(settings))
    if not offers:
        return
    count = session.scalar(text("""
        SELECT count(*) FROM offers f JOIN products p ON p.id = f.product_id
        WHERE p.tenant_id = :tenant AND f.id = ANY(:offers)
    """), {"tenant": tenant_id, "offers": list(offers)})
    if count != len(offers):
        raise seller_error(422, "checkout_provider_invalid_offers")


def _make_checker(session, tenant_id, port, settings, credentials):
    return_url = seller_return_url(session, tenant_id) if port.pin.kind == "payment" else None
    return port, settings, port.adapter.make_client(settings, credentials, return_url=return_url)


def _draft_checker(session, tenant_id, port, draft):
    return _make_checker(session, tenant_id, port, draft.settings, draft.credentials)


def _saved_checker(session, tenant_id, provider):
    port = _port(provider)
    row = seller_profile(session, tenant_id, provider)
    if row is not None:
        if row.settings is None:
            return None
        return _make_checker(session, tenant_id, port, port.adapter.parse_settings(row.settings),
                             decrypt_credentials(row))
    if port.pin.kind == "shipping":
        _, config = operator_carrier_configuration(tenant_id, adapter_id=provider)
        return (port, config.profile, config.client) if config is not None else None
    _, config = operator_payment_configuration(tenant_id, provider)
    if config is None:
        return None
    return port, port.adapter.parse_settings({"shop_id": config.shop_id}), configured_payment(config)


def _run_network_check(checker) -> CheckStatus:
    port, settings, client = checker
    return port.adapter.check(client, settings)


def _observe(tenant_id, user_id, provider, action, result, version):
    # Audit conflicts and failed probes outside the transaction that raises.
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        audit_profile(session, tenant_id, provider, user_id, action, result, version)


def _check_draft(tenant_id, user_id, provider, payload, action):
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        require_store_policy(tenant_id)
        _require_management(session, tenant_id, provider)
        port = _port(provider)
        draft = _parse_payload(port, payload)
        current = seller_profile(session, tenant_id, provider)
        version = current.version if current else None
        if draft.expected_version == version:
            _validate_shop_offers(session, tenant_id, port, draft.settings)
            try:
                checker = _draft_checker(session, tenant_id, port, draft)
            except (ValueError, ImportError):
                raise seller_error(503, "checkout_provider_unavailable") from None
            return draft, checker
    _observe(tenant_id, user_id, provider, action, "conflict", version)
    raise seller_error(409, "checkout_provider_version_conflict")


@router.get("/{provider}", operation_id="getSellerCheckoutProviderSettings", response_model=ProviderSettings)
def get_provider_settings(tenant_id: TenantId, provider: Provider, user_id: SellerUser):
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        return _settings(session, tenant_id, provider)


@router.put("/{provider}", operation_id="putSellerCheckoutProviderSettings", response_model=ProviderSettings)
def put_provider_settings(tenant_id: TenantId, provider: Provider, user_id: SellerUser, payload: Any = Body(...)):
    draft, checker = _check_draft(tenant_id, user_id, provider, payload, "put")
    result = _run_network_check(checker)
    if result != "verified":
        _observe(tenant_id, user_id, provider, "put", result, draft.expected_version)
        raise seller_error(422 if result == "rejected" else 503, "checkout_provider_" + result)
    settings = draft.settings.model_dump(mode="json", exclude_none=True)
    credentials = {name: getattr(draft.credentials, name).get_secret_value()
                   for name in type(draft.credentials).model_fields}
    return _change_provider(tenant_id, user_id, provider, "put", draft.expected_version, settings, credentials)


@router.post("/{provider}/check", operation_id="checkSellerCheckoutProviderSettings", response_model=ProviderChecked)
def check_provider_settings(tenant_id: TenantId, provider: Provider, user_id: SellerUser, payload: Any = Body(None)):
    version = None
    if payload is not None:
        draft, checker = _check_draft(tenant_id, user_id, provider, payload, "check")
        version = draft.expected_version
    else:
        with seller_session(tenant_id, user_id, "integrations.manage") as session:
            require_store_policy(tenant_id)
            _require_management(session, tenant_id, provider)
            current = seller_profile(session, tenant_id, provider)
            version = current.version if current else None
            checker = _saved_checker(session, tenant_id, provider)
        if checker is None:
            _observe(tenant_id, user_id, provider, "check", "conflict", version)
            raise seller_error(409, "checkout_provider_settings_unavailable")
    result = _run_network_check(checker)
    with seller_session(tenant_id, user_id, "integrations.manage", write=True) as session:
        _require_management(session, tenant_id, provider)
        state = _settings(session, tenant_id, provider)
        if state.version == version:
            audit_profile(session, tenant_id, provider, user_id, "check", result, version)
            return ProviderChecked(**state.model_dump(), check=ProviderCheck(status=result))
    _observe(tenant_id, user_id, provider, "check", "conflict", state.version)
    raise seller_error(409, "checkout_provider_version_conflict")


def _change_provider(tenant_id, user_id, provider, action, expected: UUID | None, settings, credentials):
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        profile_lock(session, tenant_id, provider, write=True)
        require_membership(session, tenant_id, user_id, "integrations.manage")
        if action == "put":
            require_store_policy(tenant_id)
        _require_management(session, tenant_id, provider, require_adapter=action == "put")
        current = seller_profile(session, tenant_id, provider)
        version = current.version if current else None
        if version == expected:
            if action != "disable" or current is None or current.settings is not None:
                version = append_profile(session, tenant_id, provider, settings, credentials)
            audit_profile(session, tenant_id, provider, user_id, action, "saved" if action == "put" else "disabled", version)
            return _settings(session, tenant_id, provider)
    _observe(tenant_id, user_id, provider, action, "conflict", version)
    raise seller_error(409, "checkout_provider_version_conflict")


@router.post("/{provider}/disable", operation_id="disableSellerCheckoutProvider", response_model=ProviderSettings)
def disable_provider(tenant_id: TenantId, provider: Provider, user_id: SellerUser, payload: Any = Body(...)):
    with seller_session(tenant_id, user_id, "integrations.manage"):
        try:
            change = VersionInput.model_validate(payload)
        except ValidationError:
            raise seller_error(422, "checkout_provider_invalid_input") from None
    return _change_provider(tenant_id, user_id, provider, "disable", change.expected_version, None, None)
