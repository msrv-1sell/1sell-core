"""Seller-managed sandbox adapters, with provider checks outside write locks."""

import os
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Body
from pydantic import ValidationError
from sqlalchemy import text

from ..mw.auth import SELLER_PREFIX
from ..payments.checkout_config import (
    _configured_yookassa,
    operator_storefront_yookassa,
    storefront_yookassa_status,
)
from ..payments.connectors.yookassa_backend import yookassa_connector_type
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
    CdekWrite,
    CheckStatus,
    Provider,
    ProviderCheck,
    ProviderChecked,
    ProviderSettings,
    VersionInput,
    YookassaWrite,
)
from ..services import checkout_shipping
from ..services.saas_legal import require_store_policy
from ..services.checkout_shipping import (
    build_cdek,
    cdek_configuration,
    cdek_signing_key,
    operator_cdek_configuration,
)
from ..services.seller_memberships import require_membership, seller_error
from .seller_memberships import SellerUser, TenantId
from .seller_operations import seller_session

router = APIRouter(prefix=SELLER_PREFIX + "/shops/{tenant_id}/checkout-providers", tags=["seller"])


def _check_installed(session, tenant_id, provider):
    if provider == "yookassa":
        if os.getenv("YOOKASSA_TEST_ENABLED") != "1":
            raise ValueError("provider_disabled")
        yookassa_connector_type()
        seller_return_url(session, tenant_id)
    else:
        if os.getenv("CDEK_TEST_ENABLED") != "1":
            raise ValueError("provider_disabled")
        checkout_shipping._cdek_package()
        cdek_signing_key()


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
    if provider == "yookassa":
        if row is not None:
            status = storefront_yookassa_status(tenant_id, session=session)
        else:
            status, config = operator_storefront_yookassa(tenant_id)
            if config is not None:
                settings = {"shop_id": config.shop_id}
                if config.receipt is not None:
                    settings["receipt"] = {key: value for key, value in vars(config.receipt).items() if value is not None}
                    settings["receipt"]["mode"] = "with_payment"
    else:
        if row is not None:
            status, _ = cdek_configuration(tenant_id, session=session)
        else:
            status, config = operator_cdek_configuration(tenant_id)
            if config is not None:
                settings = config.profile.model_dump(exclude={"client_id_ref", "client_secret_ref"}, exclude_none=True)
    source = "none" if status == "disabled" else "operator"
    if row is not None:
        source, settings = "seller", row.settings
    return ProviderSettings(provider=provider, status=status, source=source, version=row.version if row else None,
                            can_manage=_can_manage(session, tenant_id, provider), settings=settings)


def _parse_payload(provider, payload):
    try:
        model = YookassaWrite if provider == "yookassa" else CdekWrite
        return model.model_validate(payload)
    except ValidationError:
        raise seller_error(422, "checkout_provider_invalid_input") from None


def _validate_shop_offers(session, tenant_id, draft):
    if not isinstance(draft, CdekWrite):
        return
    count = session.scalar(text("""
        SELECT count(*) FROM offers f JOIN products p ON f.product_id = p.id
        WHERE p.tenant_id = :tenant AND f.id = ANY(:offers)
    """), {"tenant": tenant_id, "offers": list(draft.settings.packages)})
    if count != len(draft.settings.packages):
        raise seller_error(422, "checkout_provider_invalid_offers")


def _draft_checker(session, tenant_id, draft):
    if isinstance(draft, YookassaWrite):
        return yookassa_connector_type()(draft.settings.shop_id, draft.credentials.secret_key.get_secret_value(),
                                        seller_return_url(session, tenant_id))
    return build_cdek(tenant_id, draft.settings, draft.credentials.client_id.get_secret_value(),
                      draft.credentials.client_secret.get_secret_value())


def _saved_checker(session, tenant_id, provider):
    row = seller_profile(session, tenant_id, provider)
    if provider == "cdek":
        return cdek_configuration(tenant_id, session=session)[1]
    if row is None:
        _, config = operator_storefront_yookassa(tenant_id)
        return _configured_yookassa(config) if config is not None else None
    if row.settings is None:
        return None
    credentials = decrypt_credentials(row)
    return yookassa_connector_type()(row.settings["shop_id"], credentials["secret_key"], seller_return_url(session, tenant_id))


def _run_network_check(provider: Provider, checker) -> CheckStatus:
    try:
        if provider == "yookassa":
            checker.verify_shop()
        else:
            profile = checker.profile
            checker.client.quote(origin_city_code=profile.origin_city_code, destination_city_code=profile.cities[0].code,
                                 tariff_code=profile.tariff_code, packages=[next(iter(profile.packages.values())).model_dump()])
    except ValueError as exc:
        if str(exc) in {"yookassa_test_shop_required", "cdek_auth_error", "cdek_no_points", "cdek_no_tariff"}:
            return "rejected"
        return "unavailable"
    return "verified"


def _observe(tenant_id, user_id, provider, action, result, version):
    # Audit conflicts and failed probes outside the transaction that raises.
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        audit_profile(session, tenant_id, provider, user_id, action, result, version)


def _check_draft(tenant_id, user_id, provider, payload, action):
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        require_store_policy(tenant_id)
        _require_management(session, tenant_id, provider)
        draft = _parse_payload(provider, payload)
        current = seller_profile(session, tenant_id, provider)
        version = current.version if current else None
        if draft.expected_version == version:
            _validate_shop_offers(session, tenant_id, draft)
            try:
                checker = _draft_checker(session, tenant_id, draft)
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
    result = _run_network_check(provider, checker)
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
    result = _run_network_check(provider, checker)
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
