import json
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from src.core.payments.checkout_config import reserved_payment_connector
from src.core.payments.connectors import get_connector
from checkout_legacy_test_support import YooKassaError, YooKassaTestConnector


# These transport tests exercise no database-backed entry points.
@pytest.fixture(scope="session", autouse=True)
def setup_test_database():
    pass


@pytest.fixture(autouse=True)
def clean_database():
    pass


API = "https://api.yookassa.ru/v3/"
RETURN_URL = "http://localhost:13000/account"
TERMS = {
    "payment_id": "pi_123",
    "order_id": "order_456",
    "amount": Decimal("90123456789012.03"),
    "currency": "RUB",
}
LINK = {"payment_id": "pi_123", "order_id": "order_456"}
REDIRECT = "https://yoomoney.ru/checkout/example"


def connector(handler):
    return YooKassaTestConnector(
        "123", "test_key", RETURN_URL, transport=httpx.MockTransport(handler)
    )


def payment(**overrides):
    return {
        "id": "provider-123",
        "amount": {"value": "90123456789012.03", "currency": "RUB"},
        "metadata": LINK,
        "test": True,
        "status": "pending",
        "payment_method": {"card": {"number": "private-card-data"}},
        **overrides,
    }


@pytest.mark.parametrize("env", ["dev", "development", "test", "production"])
def test_legacy_single_account_requires_trusted_port_development_and_configuration(monkeypatch, env):
    monkeypatch.setenv("ENV", env)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setenv("YOOKASSA_TEST_TENANT_ID", "default")
    monkeypatch.setenv("YOOKASSA_TEST_SHOP_ID", "123")
    monkeypatch.setenv("YOOKASSA_TEST_SECRET_KEY", "test_key")
    monkeypatch.setenv("YOOKASSA_TEST_RETURN_URL", RETURN_URL)
    reservation = SimpleNamespace(
        tenant_id="default", payment_provider="yookassa-test", payment_secret_ref=None, payment_shop_id="123",
    )
    with pytest.raises(ValueError, match="^payment_provider_unavailable$"):
        get_connector(reservation.payment_provider)
    with monkeypatch.context() as config:
        config.delenv("CHECKOUT_LEGACY_TRANSPORTS_V1_FILE")
        with pytest.raises(ValueError, match="^checkout_legacy_port_unavailable$"):
            reserved_payment_connector(reservation)
    if env == "production":
        with pytest.raises(ValueError, match="^payment_provider_unavailable$"):
            reserved_payment_connector(reservation)
        return

    assert reserved_payment_connector(reservation).shop_id == "123"
    for field, invalid in (
        ("SHOP_ID", "other-shop"),
        ("SECRET_KEY", ""),
        ("RETURN_URL", "http://remote.example/account"),
    ):
        with monkeypatch.context() as config:
            config.setenv(f"YOOKASSA_TEST_{field}", invalid)
            with pytest.raises(ValueError, match="^payment_provider_unavailable$"):
                reserved_payment_connector(reservation)

    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(ValueError, match="^payment_provider_unavailable$"):
        reserved_payment_connector(reservation)


@pytest.mark.parametrize("shop", [
    {"account_id": "123", "test": False},
    {"account_id": "123", "test": 1},
    {"account_id": "456", "test": True},
])
def test_create_blocks_unverified_shop(shop):
    requests = []

    def handler(request):
        requests.append((request.method, str(request.url)))
        return httpx.Response(200, json=shop)

    with pytest.raises(YooKassaError, match="yookassa_test_shop_required"):
        connector(handler).create_intent(**TERMS, metadata={})
    assert requests == [("GET", API + "me")]


def test_create_uses_exact_terms_idempotence_and_only_internal_metadata():
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Basic MTIzOnRlc3Rfa2V5"
        if request.method == "GET":
            assert str(request.url) == API + "me"
            return httpx.Response(200, json={"account_id": "123", "test": True})
        assert request.method == "POST"
        assert str(request.url) == API + "payments"
        assert request.headers["Idempotence-Key"] == TERMS["payment_id"]
        assert json.loads(request.content) == {
            "amount": {"value": "90123456789012.03", "currency": "RUB"},
            "capture": True,
            "confirmation": {"type": "redirect", "return_url": RETURN_URL},
            "metadata": LINK,
        }
        return httpx.Response(200, json=payment(
            confirmation={"type": "redirect", "confirmation_url": REDIRECT}
        ))

    client = connector(handler)
    for _ in range(2):
        result = client.create_intent(
            **TERMS, metadata={"email": "buyer@example.com", "return_url": "https://other.example"}
        )
        assert result.status == "requires_action"
        assert result.provider_intent_id == "provider-123"
        assert result.next_action == {"type": "redirect", "redirect_url": REDIRECT}
        assert result.provider_payload is None
        assert result.client_secret is None
    assert [request.method for request in requests] == ["GET", "POST", "GET", "POST"]


@pytest.mark.parametrize(("remote", "local"), [
    ("pending", "pending"),
    ("waiting_for_capture", "processing"),
    ("succeeded", "succeeded"),
    ("canceled", "cancelled"),
])
def test_fetch_maps_verified_status(remote, local):
    def handler(request):
        assert request.method == "GET"
        assert str(request.url) == API + "payments/provider-123"
        assert request.headers["Authorization"] == "Basic MTIzOnRlc3Rfa2V5"
        return httpx.Response(200, json=payment(status=remote))

    result = connector(handler).fetch_payment(provider_intent_id="provider-123", **TERMS)
    assert result.status == local
    assert result.provider_intent_id == "provider-123"
    assert result.next_action is None
    assert result.provider_payload is None


@pytest.mark.parametrize("overrides", [
    {"id": "different-id"},
    {"id": "../me"},
    {"test": False},
    {"test": "true"},
    {"amount": {"value": "90123456789012.04", "currency": "RUB"}},
    {"amount": {"value": "90123456789012.03", "currency": "USD"}},
    {"metadata": {**LINK, "order_id": "different-order"}},
    {"metadata": {**LINK, "payment_id": "different-payment"}},
    {"status": "unknown"},
    {"confirmation": {"type": "redirect", "confirmation_url": "javascript:alert(1)"}},
])
def test_fetch_rejects_mismatched_response(overrides):
    client = connector(lambda request: httpx.Response(200, json=payment(**overrides)))
    with pytest.raises(YooKassaError, match="^yookassa_invalid_response$"):
        client.fetch_payment(provider_intent_id="provider-123", **TERMS)


@pytest.mark.parametrize("overrides", [
    {"id": ""},
    {"test": False},
    {"amount": {"value": "1.00", "currency": "RUB"}},
    {"metadata": {}},
])
def test_create_rejects_unverified_payment(overrides):
    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"account_id": "123", "test": True})
        return httpx.Response(200, json=payment(**overrides))

    with pytest.raises(YooKassaError, match="^yookassa_invalid_response$"):
        connector(handler).create_intent(**TERMS, metadata={})


@pytest.mark.parametrize(("status_code", "error"), [
    (302, "yookassa_http_error"),
    (400, "yookassa_http_error"),
    (500, "yookassa_http_error"),
    (200, "yookassa_invalid_response"),
])
def test_http_errors_are_sanitized_and_redirects_are_not_followed(status_code, error):
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(
            status_code, text="private-provider-data",
            headers={"Location": "https://other.example/path"},
        )

    with pytest.raises(YooKassaError, match=f"^{error}$") as exc:
        connector(handler).create_intent(**TERMS, metadata={})
    assert exc.value.__context__ is None
    assert requests == [API + "me"]


def test_transport_errors_are_sanitized():
    def handler(request):
        raise httpx.ReadTimeout("private-provider-data", request=request)

    with pytest.raises(YooKassaError, match="^yookassa_transport_error$") as exc:
        connector(handler).fetch_payment(provider_intent_id="provider-123", **TERMS)
    assert exc.value.__context__ is None


def test_invalid_input_and_unsupported_operations_make_no_requests():
    def handler(request):
        pytest.fail("unexpected request")

    client = connector(handler)
    with pytest.raises(YooKassaError, match="yookassa_invalid_amount"):
        client.create_intent(**{**TERMS, "amount": Decimal("1.001")}, metadata={})
    with pytest.raises(YooKassaError, match="yookassa_invalid_payment_id"):
        client.fetch_payment(provider_intent_id="../me", **TERMS)
    ids = {"payment_id": "pi_123", "provider_intent_id": "provider-123"}
    with pytest.raises(YooKassaError, match="yookassa_operation_unsupported"):
        client.cancel_intent(**ids)
    with pytest.raises(YooKassaError, match="yookassa_operation_unsupported"):
        client.create_refund(**ids, amount=1.0, currency="RUB")
    assert client.verify_signature(body=b"{}", headers={}) is False
    with pytest.raises(YooKassaError, match="yookassa_webhook_untrusted"):
        client.parse_webhook(body={"status": "succeeded"}, headers={})
