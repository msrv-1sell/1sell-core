from pathlib import Path
from copy import deepcopy
import json
import re

import pytest
import yaml

from scripts.validate_openapi import CONTRACT_VERSION, CONTRACTS, ContractError, validate_contract
from src.core.api.cart import Cart
from src.core.api.orders_statuses_batch import BatchError, OrderStatusUpdate
from src.core.api.seller_memberships import ShopAccess
from src.core.app import create_app
from src.core.repositories.connector_jobs import MARKETPLACE_CHANNELS
from src.core.services import storefront_catalog


SHOP = "/seller/shops/{tenant_id}"
ASSISTANT = SHOP + "/assistant"
OPERATOR_USAGE = "/internal/v1/billing/tenants/{tenant_id}/ai-usage"
PAYMENT = "/orders/{order_id}/checkout/payment"


# Static contracts and FastAPI's route table can be checked without starting the app.
@pytest.fixture(scope="session", autouse=True)
def setup_test_database():
    pass


@pytest.fixture(autouse=True)
def clean_database():
    pass


@pytest.fixture(scope="module")
def contract():
    spec, checked = validate_contract(CONTRACTS / "http/core.openapi.yaml")
    assert spec["info"]["version"] == CONTRACT_VERSION
    assert set((CONTRACTS / "schemas/dto").rglob("*.yaml")) <= checked
    return spec


def operation(contract, path, method):
    return contract["paths"][path][method]


def response_schema(op, status="200"):
    return op["responses"][status]["content"]["application/json"]["schema"]


def schema_ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def test_storefront_catalog_openapi(contract):
    generated = create_app().openapi()
    api = generated["paths"]
    path = SHOP + "/appearance/storefronts"
    listing = operation(contract, path, "get")
    assert listing["operationId"] == api["/api/v1" + path]["get"]["operationId"] == "listSellerStorefronts"
    assert listing["security"] == [{"buyerBearer": []}]
    assert set(listing["responses"]) == {"200", "401", "403", "422", "503"}
    assert response_schema(listing) == schema_ref("StorefrontCatalog")
    for spec in (contract, generated):
        card = spec["components"]["schemas"]["StorefrontCard"]
        assert card["properties"]["selectable"]["type"] == "boolean"
        assert "selectable" not in card["required"]
    public = operation(contract, "/meta/appearance", "get")
    assert public["security"] == []
    assert public["operationId"] == api["/api/v1/meta/appearance"]["get"]["operationId"] == "getStorefrontAppearance"
    schema = response_schema(public)
    assert schema["required"] == ["version", "settings", "layout"]
    assert schema["properties"]["layout"]["enum"] == ["standard", "editorial"]
    assert schema["properties"]["settings"] == schema_ref("Appearance")


def test_storefront_policy_contract_is_separate_and_matches_runtime(contract):
    generated = create_app().openapi()
    path = SHOP + "/appearance/storefront-policies"
    listing = operation(contract, path, "get")
    runtime = operation(generated, "/api/v1" + path, "get")
    assert listing["operationId"] == runtime["operationId"] == "listSellerStorefrontPolicies"
    assert set(listing["responses"]) == set(runtime["responses"]) == {"200", "401", "403", "422", "503"}
    assert listing["security"] == [{"buyerBearer": []}]
    for op in (listing, runtime):
        assert response_schema(op) == schema_ref("StorefrontPolicies")
        assert op["responses"]["200"]["headers"]["Cache-Control"]["schema"]["enum"] == ["no-store"]
    pinned = storefront_catalog.policy_snapshot()
    for spec in (contract, generated):
        assert set(spec["components"]["schemas"]["StorefrontPolicy"]["required"]) == set(pinned["items"][0])
    assert all("/checkout-result" not in path for path in generated["paths"])


def test_runtime_openapi_version_matches_the_contract(contract):
    assert create_app().openapi()["info"]["version"] == contract["info"]["version"]


def test_seller_access_compatibility_is_additive_and_private(contract):
    legacy = {"tenant_id": "test-shop", "name": "Test Shop", "role": "owner", "operations": ["appearance.read"]}
    assert ShopAccess.model_validate(legacy).model_dump(mode="json", exclude_none=True) == legacy
    path = SHOP + "/access"
    assert path not in contract["paths"]
    generated = create_app().openapi()
    assert response_schema(generated["paths"]["/api/v1" + path]["get"]) == schema_ref("ShopAccess")
    assert "extension_compatibility" not in generated["components"]["schemas"]["ShopAccess"]["required"]


def test_order_acceptance_headers_are_documented_only_for_successful_reads(contract):
    runtime = create_app().openapi()["paths"]
    for path in ("/orders/{order_id}", "/guest-orders/{order_id}", PAYMENT):
        response = operation(contract, path, "get")["responses"]
        headers = response["200"]["headers"]
        assert headers["X-Sale-Terms-Version"] == {"$ref": "#/components/headers/SaleTermsVersion"}
        assert headers["Cache-Control"] == {"$ref": "#/components/headers/PrivateNoStore"}
        assert "X-Sale-Terms-Version" in runtime[f"/api/v1{path}"]["get"]["responses"]["200"]["headers"]
        assert all("X-Sale-Terms-Version" not in item.get("headers", {})
                   for status, item in response.items() if status != "200")
    assert "X-Sale-Terms-Version" not in operation(contract, PAYMENT, "post")["responses"]["200"].get("headers", {})
    assert "X-Sale-Terms-Version" not in runtime[f"/api/v1{PAYMENT}"]["post"]["responses"]["200"].get("headers", {})
    appearance = contract["components"]["schemas"]["Appearance"]["properties"]
    assert appearance["storefront_id"]["nullable"] and appearance["storefront_version"]["nullable"]
    assert "layout" not in appearance


def test_purchase_read_and_test_refund_contract(contract):
    path = "/agent-checkout/quotes/{quote_id}/purchase"
    runtime = create_app().openapi()
    for spec, prefix, previous_name in ((contract, "", "AgentPurchase"), (runtime, "/api/v1", "PurchaseResponse")):
        read = operation(spec, prefix + path, "get")
        create = operation(spec, prefix + path, "post")
        assert response_schema(read) == schema_ref("PurchaseReadResponse")
        assert response_schema(create) == schema_ref(previous_name)
        headers = read["responses"]["200"]["headers"]
        assert headers["X-Sale-Terms-Version"]["required"] is False
        assert headers["Cache-Control"]["schema"]["enum"] == ["no-store"]
        assert all(not response.get("headers") for code, response in read["responses"].items() if code != "200")
        refund = operation(spec, prefix + "/payments/refunds", "post")
        assert all(code in refund["responses"]["409"]["description"] for code in (
            "fiscal_refund_lines_required", "fiscal_refund_snapshot_unavailable",
        ))
        assert all("/fiscal-refunds" not in path for path in spec["paths"])
    public_refund = operation(contract, "/payments/refunds", "post")
    runtime_refund = operation(runtime, "/api/v1/payments/refunds", "post")
    assert response_schema(public_refund, "409") == schema_ref("ErrorResponse")
    assert response_schema(runtime_refund, "409") == contract["components"]["schemas"]["ErrorResponse"]
    read_model = runtime["components"]["schemas"]["PurchaseReadResponse"]
    assert "pickup_address" in read_model["properties"] and "pickup_address" not in read_model["required"]
    previous_model = runtime["components"]["schemas"]["PurchaseResponse"]
    assert "pickup_address" not in previous_model["properties"]


def test_saas_tariffs_and_ai_pack_contract(contract):
    api = create_app().openapi()["paths"]
    base = SHOP + "/hosting"
    internal_receipt = "/internal/v1/billing/tenants/{tenant_id}/ai-pack-invoices/{invoice_id}/receipt"
    for path, verb, op_id, security, prefix in (
        (base, "get", "getSellerHostingSummary", None, "/api/v1"),
        (base + "/invoices", "post", "createSellerProInvoice", "buyerBearer", "/api/v1"),
        (base + "/ai-pack-invoices", "post", "createSellerAiPackInvoice", "buyerBearer", "/api/v1"),
        (internal_receipt, "post", "confirmOperatorAiPackReceipt", "billingAdminBearer", ""),
    ):
        op = operation(contract, path, verb)
        assert op["operationId"] == api[prefix + path][verb]["operationId"] == op_id
        if security:
            assert op["security"] == [{security: []}]
    schemas = contract["components"]["schemas"]
    hosting = schemas["SellerHostingSummary"]
    additions = {"pro_annual_quote", "assistant_details", "ai_pack_offers", "ai_pack_invoices"}
    assert additions <= hosting["properties"].keys() and additions.isdisjoint(hosting["required"])
    assert hosting["properties"]["pro_quote"] == hosting["properties"]["pro_annual_quote"]
    assert schemas["NullableProHostingQuote"]["nullable"]
    assert schemas["TariffCounter"]["type"] == "string"
    assert set(schemas["AssistantBudgetDetails"]["required"]) == {
        "included_limit", "included_remaining", "pack_remaining", "reservation_tokens", "estimate_tokens",
        "estimated_requests",
    }
    assert set(schemas["AiPackInvoice"]["required"]) == {
        "id", "external_number", "code", "tokens", "amount_kopecks", "status", "paid_at",
    }
    assert schemas["AiPackReceiptConfirmation"]["properties"]["amount_kopecks"]["type"] == "string"


def test_catalog_assistant_contract_keeps_preview_private_and_legacy_gallery(contract):
    actual = create_app().openapi()["paths"]
    endpoint = SHOP + "/catalog/assistant"
    for path, verb, op_id in (
        (endpoint, "get", "getSellerCatalogAssistant"),
        (endpoint + "/drafts", "post", "createSellerCatalogAiDraft"),
        (endpoint + "/drafts/{draft_id}/apply", "post", "applySellerCatalogAiDraft"),
    ):
        handler = operation(contract, path, verb)
        assert handler["operationId"] == actual["/api/v1" + path][verb]["operationId"] == op_id
        assert handler["security"] == [{"buyerBearer": []}]
    schemas = contract["components"]["schemas"]
    assert set(schemas["CatalogAiState"]["required"]) == {"version", "enabled", "actions", "photo_ids", "reservations"}
    assert schemas["CatalogAiDraft"]["properties"]["image_base64"]["nullable"]
    assert schemas["CatalogAiDraft"]["properties"]["tokens"]["type"] == "string"
    assert "429" in operation(contract, endpoint + "/drafts", "post")["responses"]
    gallery = yaml.safe_load((CONTRACTS / "schemas/dto/gallery_media.yaml").read_text())
    assert gallery["required"] == ["kind", "url"] and gallery["properties"]["alt"]["maxLength"] == 300


def test_bundled_storefront_snapshot(tmp_path):
    snapshot = storefront_catalog.snapshot()
    assert snapshot["schema_version"] == 1
    assert [(card["id"], card["distribution"], card["kind"]) for card in snapshot["items"]] == [
        ("starter-basic", "builtin", "template"), ("atelier-paper", "community", "template"),
        ("studio-pro", "commercial", "template"), ("independent-demo", "community", "standalone"),
    ]
    assert storefront_catalog.selectable_preset("atelier-paper", "1.0.0") == {
        "accent": "#9A3412", "theme": "soft", "layout": "editorial",
    }
    for storefront_id in ("studio-pro", "independent-demo", "unknown-theme"):
        assert storefront_catalog.selectable_preset(storefront_id, "1.0.0") is None
    assert storefront_catalog.selectable_preset("atelier-paper", "9.9.9") is None

    bad = tmp_path / "storefronts.json"
    for changes in ({"script": "run"}, {"publisher": "ab.example.org"}, {"publisher": "<img>"},
                    {"license": "API key example"}, {"countries": ["ZZ"]}, {"languages": ["en", "en"]},
                    {"preset": None}, {"version": "1.0.0\n"}, {"distribution": "unknown"}):
        broken = deepcopy(snapshot)
        broken["items"][0].update(changes)
        bad.write_text(json.dumps(broken), encoding="utf-8")
        with pytest.raises(storefront_catalog.CatalogUnavailable):
            storefront_catalog.load_snapshot(bad)
    duplicate = deepcopy(snapshot)
    duplicate["items"][1]["id"] = duplicate["items"][0]["id"]
    bad.write_text(json.dumps(duplicate), encoding="utf-8")
    with pytest.raises(storefront_catalog.CatalogUnavailable, match="Duplicate storefront catalog ID"):
        storefront_catalog.load_snapshot(bad)
    bad.write_text('{"schema_version":1,"schema_version":1,"items":[]}', encoding="utf-8")
    with pytest.raises(storefront_catalog.CatalogUnavailable, match="Duplicate member"):
        storefront_catalog.load_snapshot(bad)


def test_erp_delta_contract_and_legacy_export_path(contract):
    api = create_app().openapi()["paths"]
    delta = operation(contract, "/integrations/orders", "get")
    assert delta["operationId"] == api["/api/v1/integrations/orders"]["get"]["operationId"] == "listIntegrationOrders"
    assert delta["security"] == [{"bearerAuth": []}]
    assert delta["responses"].keys() == {"200", "400", "401", "403", "422", "503"}
    params = {param["name"]: param["schema"] for param in delta["parameters"]}
    assert set(params) == {"cursor", "updated_since", "limit"}
    assert params["limit"] == {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100}
    assert response_schema(delta) == schema_ref("IntegrationOrdersPage")
    schemas = contract["components"]["schemas"]
    page = schemas["IntegrationOrdersPage"]
    assert page["properties"]["next_cursor"]["nullable"]
    assert set(page["required"]) == {"orders", "next_cursor", "watermark"}
    order = schemas["IntegrationOrder"]
    assert set(order["required"]) == {"id", "updated_at", "channel", "status", "items", "total", "currency"}
    assert not order["additionalProperties"] and order["properties"]["currency"]["nullable"]
    assert not schemas["IntegrationOrderItem"]["additionalProperties"]
    assert set(schemas["IntegrationOrderItem"]["properties"]) == {"offer_id", "qty", "price"}

    legacy = operation(contract, "/orders/export", "get")
    assert legacy["operationId"] == "exportOrders"
    assert "/api/v1/orders/export" in api and "/exports/orders" not in contract["paths"]
    assert set(legacy["responses"]["200"]["headers"]) == {"X-Next-Cursor"}


def test_order_contract_keeps_refund_summary_optional_and_payment_scoped(contract):
    schema = contract["components"]["schemas"]
    for path, methods, model in (
        (PAYMENT, ("get", "post"), "StorefrontOrderPayment"),
        ("/agent-checkout/quotes/{quote_id}/purchase", ("post",), "AgentPurchase"),
        ("/orders/{order_id}", ("get",), "BuyerOrderDetail"),
        (SHOP + "/orders/detail", ("get",), "SellerOrderDetail"),
    ):
        for method in methods:
            assert response_schema(operation(contract, path, method)) == schema_ref(model)
        output = schema[model]["allOf"][-1] if model == "BuyerOrderDetail" else schema[model]
        assert "refund_summary" not in output["required"]
        assert output["properties"]["refund_summary"] == schema_ref("RefundSummary")

    purchase_read = operation(contract, "/agent-checkout/quotes/{quote_id}/purchase", "get")
    assert response_schema(purchase_read) == schema_ref("PurchaseReadResponse")
    assert schema["PurchaseReadResponse"]["allOf"][0] == schema_ref("AgentPurchase")

    summary = schema["RefundSummary"]
    assert summary["nullable"] and not summary["additionalProperties"]
    assert set(summary["required"]) == {"currency", "refunded_amount", "pending_amount"}
    for amount in ("refunded_amount", "pending_amount"):
        field = summary["properties"][amount]
        assert field["type"] == "string"
        assert re.fullmatch(field["pattern"], "250.25")
        assert not re.fullmatch(field["pattern"], "250.2")


def test_seller_sync_filters_and_retry_authorization(contract):
    schemas = contract["components"]["schemas"]
    assert set(schemas["MarketplaceChannel"]["enum"]) == set(MARKETPLACE_CHANNELS)
    detail = operation(contract, SHOP + "/synchronizations/detail", "get")
    filters = {param["name"]: param["schema"] for param in detail["parameters"] if param.get("in") == "query"}
    assert set(filters) == {"order_id", "sku", "channel", "limit"}
    assert filters["limit"] == {"type": "integer", "minimum": 1, "maximum": 20, "default": 10}
    assert filters["order_id"]["maxLength"] == 64 and filters["sku"]["maxLength"] == 128
    assert response_schema(detail) == schema_ref("SellerSyncDetail")

    report = operation(contract, ASSISTANT + "/report/sync", "post")
    assert report["requestBody"]["content"]["application/json"]["schema"]["oneOf"] == [
        schema_ref("SellerSyncSummaryQuery"), schema_ref("SellerSyncDetailQuery"),
    ]
    detail_query = schemas["SellerSyncDetailQuery"]
    for branch, (filter_name, other) in zip(detail_query["oneOf"], (("order_id", "sku"), ("sku", "order_id")), strict=True):
        assert branch["required"] == [filter_name]
        assert branch["properties"][filter_name]["type"] == "string"
        assert branch["properties"][other]["enum"] == [None]

    observation = schemas["SellerSyncDetail"]["properties"]["records"]["items"]
    assert set(observation["required"]) == {
        "order_id", "channel", "sku", "status", "observed_status", "observed_at", "outcome",
    }
    assert observation["properties"]["outcome"]["enum"] == ["updated", "unchanged", "stale", None]

    preview = operation(contract, ASSISTANT + "/sync-retries/preview", "post")
    confirm = operation(contract, ASSISTANT + "/sync-retries/{id}/confirm", "post")
    retry_log = operation(contract, ASSISTANT + "/sync-retries", "get")
    assert "requestBody" not in confirm
    assert {"200", "401", "403", "404", "409", "422"} <= confirm["responses"].keys()
    assert response_schema(preview) == response_schema(confirm) == schema_ref("SellerSyncRetry")
    assert response_schema(retry_log)["properties"]["records"]["maxItems"] == 20
    retry = schemas["SellerSyncRetry"]["properties"]
    assert retry["source"]["enum"] == ["cabinet", "mcp"]
    assert retry["state"]["enum"] == ["pending", "expired", "stale", "queued"]
    assert retry["confirmed_at"]["nullable"]
    assert "sync_retry" in schemas["SellerAssistantBlock"]["enum"]


def test_discrepancies_and_ai_usage_contracts(contract):
    schemas = contract["components"]["schemas"]
    journal = operation(contract, SHOP + "/payment-discrepancies", "get")
    params = {param["name"]: param["schema"] for param in journal["parameters"] if param.get("in") == "query"}
    assert params["state"]["enum"] == ["open", "resolved"]
    assert params["state"]["default"] == "open"
    assert (params["limit"]["minimum"], params["limit"]["default"], params["limit"]["maximum"]) == (1, 20, 50)
    assert response_schema(journal) == schema_ref("SellerPaymentDiscrepancies")
    record = schemas["SellerPaymentDiscrepancies"]["properties"]["records"]["items"]
    assert not record["additionalProperties"]
    assert set(record["required"]) == {"order_id", "operation", "reason", "first_seen_at", "last_seen_at", "resolved_at"}

    seller_usage = schemas["SellerHostingSummary"]["properties"]["ai_usage"]
    billing = contract["paths"][OPERATOR_USAGE]
    assert billing["servers"] == [{"url": "/"}]
    assert billing["get"]["security"] == [{"billingAdminBearer": []}]
    assert seller_usage == response_schema(billing["get"])["allOf"][0] == schema_ref("AiUsageTotals")
    usage = schemas["AiUsageTotals"]
    assert set(usage["required"]) == {"tokens", "cost_microrubles", "gitsell_credits", "unpriced_events"}
    for field in usage["properties"].values():
        assert field["type"] == "string"
        assert re.fullmatch(field["pattern"], "17500") and not re.fullmatch(field["pattern"], "-1")


def test_cart_current_response_and_conditional_clear(contract):
    get = operation(contract, "/cart", "get")
    clear = operation(contract, "/cart", "delete")
    current = contract["components"]["schemas"]["CurrentCart"]
    assert response_schema(get) == schema_ref("CurrentCart")
    assert set(current["properties"]) == set(Cart.model_fields)
    header = get["responses"]["200"]["headers"]["ETag"]["schema"]
    assert re.fullmatch(header["pattern"], 'W/"12"')
    assert clear["parameters"][0]["schema"] == header
    assert clear["parameters"][0]["name"] == "If-Match" and clear["parameters"][0]["required"]
    assert "requestBody" not in clear and "content" not in clear["responses"]["204"]
    assert {"204", "409", "428"} <= clear["responses"].keys()


def test_refund_keys_and_integration_cancellation_keep_operation_ids(contract):
    refund = operation(contract, "/payments/refunds", "post")
    get_refund = operation(contract, "/payments/refunds/{id}", "get")
    cancel = operation(contract, "/payments/intents/{id}", "post")
    assert [op["operationId"] for op in (refund, get_refund, cancel)] == [
        "createPaymentRefund", "getPaymentRefund", "cancelPaymentIntent",
    ]
    assert all(op["security"] == [{"bearerAuth": []}] for op in (refund, get_refund, cancel))
    assert refund["parameters"] == [{"$ref": "#/components/parameters/PaymentRefundIdempotencyKey"}]
    header = contract["components"]["parameters"]["PaymentRefundIdempotencyKey"]
    assert header["name"] == "Idempotency-Key" and not header["required"]
    assert "ЮKassa обязателен" in header["description"]
    assert all(param["name"] != "Idempotency-Key" for param in get_refund["parameters"])
    for op, success in ((refund, "201"), (get_refund, "200"), (cancel, "200")):
        assert {success, "400", "401", "403", "404"} <= op["responses"].keys()
    assert response_schema(refund, "201") == response_schema(get_refund) == schema_ref("PaymentRefund")
    assert response_schema(cancel) == schema_ref("PaymentIntent")


def test_documented_methods_exist_in_core_and_batch_statuses_use_patch(contract):
    runtime_paths = create_app().openapi()["paths"]
    for path, methods in (
        ("/cart", ("get", "delete")),
        ("/orders/statuses:batch", ("patch",)),
        ("/orders/marketplace-statuses:batch", ("patch",)),
        (PAYMENT, ("get", "post")),
        ("/orders/{order_id}", ("get",)),
        ("/agent-checkout/quotes/{quote_id}/purchase", ("get", "post")),
        ("/payments/refunds", ("post",)),
        ("/payments/refunds/{id}", ("get",)),
        ("/payments/intents/{id}", ("post",)),
        (SHOP + "/orders/detail", ("get",)),
        (SHOP + "/payment-discrepancies", ("get",)),
        (SHOP + "/synchronizations/detail", ("get",)),
        (ASSISTANT + "/report/sync", ("post",)),
        (ASSISTANT + "/sync-retries", ("get",)),
        (ASSISTANT + "/sync-retries/preview", ("post",)),
        (ASSISTANT + "/sync-retries/{id}/confirm", ("post",)),
        (SHOP + "/hosting", ("get",)),
        (OPERATOR_USAGE, ("get", "post")),
    ):
        normalized_path = re.sub(r"{\w+}", "{}", path)
        runtime = next(
            item for route, item in runtime_paths.items()
            if re.sub(r"{\w+}", "{}", route) == ("" if path.startswith("/internal/") else "/api/v1") + normalized_path
        )
        for method in methods:
            assert method in contract["paths"][path] and method in runtime

    batch_path = "/orders/statuses:batch"
    assert "post" not in contract["paths"][batch_path] and "post" not in runtime_paths["/api/v1" + batch_path]
    batch = operation(contract, batch_path, "patch")
    assert batch["operationId"] == "batchOrderStatuses"
    assert batch["requestBody"]["content"]["application/json"]["schema"]["items"] == schema_ref("OrderStatusUpdate")
    update_schema = contract["components"]["schemas"]["OrderStatusUpdate"]
    assert set(update_schema["properties"]) == set(OrderStatusUpdate.model_fields)
    assert update_schema["required"] == ["id", "status"] and update_schema["properties"]["tracking"]["nullable"]
    version = update_schema["properties"]["expected_updated_at"]
    assert version["format"] == "date-time" and not version.get("nullable", False)
    assert re.fullmatch(version["pattern"], "2025-01-02T03:04:05.123456Z")
    assert re.fullmatch(version["pattern"], "2025-01-02T03:04:05+00:00")
    assert not re.fullmatch(version["pattern"], "2025-01-02T03:04:05.1234567Z")
    assert "version_conflict" in batch["description"] and "422" in batch["responses"]
    errors = response_schema(batch)["properties"]["errors"]
    assert errors["nullable"] and errors["items"]["properties"]["details"]["nullable"]
    assert set(errors["items"]["properties"]) == set(BatchError.model_fields)


@pytest.mark.parametrize("reference", [
    "#/components/schemas/Missing",
    "../schemas/dto/sample.yaml#/properties/broken",
    "../schemas/dto/missing.yaml",
    "../../outside.yaml",
    "https://example.invalid/schema.yaml",
])
def test_validator_rejects_broken_internal_and_external_refs(tmp_path, reference):
    source = tmp_path / "http/core.openapi.yaml"
    source.parent.mkdir()
    dto = tmp_path / "schemas/dto/sample.yaml"
    dto.parent.mkdir(parents=True)
    dto.write_text("type: object\nproperties:\n  name: {type: string}\n")
    spec = {"openapi": "3.0.3", "info": {"version": CONTRACT_VERSION}, "paths": {},
            "components": {"schemas": {"Referenced": {"$ref": reference}}}}
    source.write_text(yaml.safe_dump(spec))
    with pytest.raises(ContractError, match="reference|pointer"):
        validate_contract(source)


def test_validator_rejects_duplicate_operations(tmp_path):
    source = Path(tmp_path) / "core.openapi.yaml"
    source.write_text(yaml.safe_dump({
        "openapi": "3.0.3", "info": {"version": CONTRACT_VERSION}, "paths": {
            "/one": {"get": {"operationId": "reused"}},
            "/two": {"post": {"operationId": "reused"}},
        },
    }))
    with pytest.raises(ContractError, match="Duplicate operationId"):
        validate_contract(source)


def test_checkout_provider_contract_uses_public_storefront_and_existing_order_id(contract):
    runtime = create_app().openapi()["paths"]
    for path, method, operation_id, statuses, model in (
        ("/checkout/providers", "get", "getCheckoutProviders", {"200", "404"}, "CheckoutProviders"),
        ("/checkout/shipping/quote", "post", "quoteCheckoutShipping", {"200", "404", "422", "429", "503"},
         "CheckoutShippingQuote"),
        (SHOP + "/checkout-providers", "get", "getSellerCheckoutProviders", {"200", "401", "403"},
         "SellerCheckoutProviders"),
    ):
        spec = operation(contract, path, method)
        assert spec["operationId"] == runtime["/api/v1" + path][method]["operationId"] == operation_id
        assert set(spec["responses"]) == statuses
        assert response_schema(spec) == schema_ref(model)
        assert spec["responses"]["200"]["headers"]["Cache-Control"]["schema"]["enum"] == ["no-store"]
        assert spec["security"] == ([] if path.startswith("/checkout/") else [{"buyerBearer": []}])

    create = operation(contract, "/orders", "post")
    assert create["operationId"] == "createOrder" and "409" in create["responses"]
    schema = contract["components"]["schemas"]
    fields = schema["OrderCreateRequest"]["properties"]
    assert fields["fulfillment_method"]["enum"] == ["delivery", "pickup", "carrier"]
    assert {"shipping_quote_id", "pickup_point_code", "shipping", "shipping_address_id"} <= fields.keys()
    assert schema["CheckoutProviders"]["properties"]["payment"]["enum"] == ["yookassa-test", None]
    assert schema["CheckoutShippingQuote"]["properties"]["currency"]["enum"] == ["RUB"]
    assert {"provider", "pickup_point_code"} <= schema["SellerOrderDetail"]["properties"]["shipping"]["properties"].keys()


def test_checkout_provider_management_contract_and_optional_erp_shipping(contract):
    runtime = create_app().openapi()["paths"]
    base = SHOP + "/checkout-providers/{provider}"
    for path, method, operation_id in (
        (base, "get", "getSellerCheckoutProviderSettings"),
        (base, "put", "putSellerCheckoutProviderSettings"),
        (base + "/check", "post", "checkSellerCheckoutProviderSettings"),
        (base + "/disable", "post", "disableSellerCheckoutProvider"),
    ):
        spec = operation(contract, path, method)
        assert spec["operationId"] == runtime["/api/v1" + path][method]["operationId"] == operation_id
        assert spec["security"] == [{"buyerBearer": []}]
        assert set(spec["responses"]) >= {"200", "401", "403", "422"}
    check = operation(contract, base + "/check", "post")
    assert not check["requestBody"].get("required", False)
    models = contract["components"]["schemas"]
    settings = models["SellerCheckoutProviderSettings"]["properties"]["settings"]
    assert settings["anyOf"] == [schema_ref("SellerYookassaProviderSettings"), schema_ref("SellerCdekProviderSettings"),
                                 {"type": "string", "nullable": True, "enum": [None]}]
    for model in ("SellerYookassaProviderWrite", "SellerCdekProviderWrite"):
        properties = models[model]["properties"]["credentials"]["properties"]
        assert all(schema["writeOnly"] is True for schema in properties.values())
    assert "credentials" not in models["SellerCheckoutProviderSettings"]["properties"]
    assert "shipping_fee" not in models["IntegrationOrder"]["required"]
    assert models["IntegrationOrder"]["properties"]["shipping_fee"]["nullable"]
