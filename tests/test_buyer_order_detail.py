import pytest

from test_agent_checkout import checkout, headers
from test_agent_purchase import purchase


@pytest.fixture
def buyer_order(purchase):
    client, shop, offer, marker, buyer, agent, url = purchase
    confirmed = client.post(f"{url}/confirm", headers=buyer)
    assert confirmed.status_code == 200, confirmed.text
    purchased = client.post(
        f"{url}/purchase", headers={**agent, "Idempotency-Key": "buyer-order"},
    )
    assert purchased.status_code == 200, purchased.text
    return client, shop, offer, marker, buyer, agent, purchased.json()


def test_buyer_reads_order_and_payment_after_agent_purchase(buyer_order):
    client, shop, offer, _, buyer, _, purchase_result = buyer_order
    order_id = purchase_result["order_id"]
    detail_url = f"/api/v1/orders/{order_id}"
    pending = client.get(detail_url, headers=buyer)
    assert pending.status_code == 200, pending.text
    assert pending.json()["payment_status"] == "requires_action"

    paid = client.post(
        "/api/v1/payments/webhook/dev",
        headers=headers(shop, "integration-key"),
        json={"payment_id": purchase_result["payment_id"], "status": "succeeded"},
    )
    assert paid.status_code == 200, paid.text

    detail = client.get(detail_url, headers={**buyer, "X-User-Id": "456"})
    assert detail.status_code == 200, detail.text
    assert detail.headers["Cache-Control"] == "private, no-store"
    order = detail.json()
    assert order["id"] == order_id
    assert order["status"] == "paid"
    assert order["payment_status"] == "succeeded"
    assert order["total"] == 39.98
    assert order["currency"] == "EUR"
    assert order["refund_summary"] is None
    assert order["items"] == [{"offer_id": offer, "qty": 2, "price": 19.99}]

    listed = client.get("/api/v1/account/orders", headers=buyer, params={"limit": 1})
    assert listed.status_code == 200, listed.text
    assert listed.json() == [{key: value for key, value in order.items() if key not in {"items", "refund_summary"}}]
    assert client.get("/api/v1/account/orders", headers=buyer, params={"limit": 101}).status_code == 422


def test_buyer_order_scope_and_integration_export(buyer_order):
    client, shop, _, marker, buyer, agent, purchase_result = buyer_order
    order_id = purchase_result["order_id"]
    detail_url = f"/api/v1/orders/{order_id}"
    list_url = "/api/v1/account/orders"
    integration = headers(shop, "integration-key")
    for rejected in (
        {"X-Tenant-Id": shop, "X-User-Id": "123"},
        agent,
        integration,
        headers(shop, f"expired-{marker}"),
    ):
        assert client.get(detail_url, headers=rejected).status_code == 401
        assert client.get(list_url, headers=rejected).status_code == 401

    for out_of_scope in (
        {**headers(shop, f"buyer-456-{marker}"), "X-User-Id": "123"},
        {**buyer, "X-Tenant-Id": f"other-{shop}"},
    ):
        assert client.get(detail_url, headers=out_of_scope).status_code == 404
        listed = client.get(list_url, headers=out_of_scope, params={"user_id": "123"})
        assert listed.status_code == 200, listed.text
        assert listed.json() == []

    export_url = "/api/v1/orders/export"
    assert client.get(export_url, headers=buyer).status_code == 401
    exported = client.get(export_url, headers=integration)
    assert exported.status_code == 200, exported.text
    assert order_id in {row["id"] for row in exported.json()}
