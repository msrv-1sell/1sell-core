"""Public price checkboxes use filters.price slugs on both storefront endpoints."""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core import db
from src.core.app import create_app

BOUNDARIES = ["0.00", "999.99", "1000.00", "2999.99", "3000.00", "4999.99", "5000.00", "9999.99", "10000.00"]


@pytest.fixture
def stores(monkeypatch):
    marker = uuid4().hex
    a, b = f"retail-{marker}", f"regular-{marker}"
    host_a, host_b = "retail.example.test", "regular.example.test"
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({host_a: a, host_b: b}))
    with db._engine.begin() as conn:
        for shop in (a, b):
            conn.execute(text("INSERT INTO tenants (id, name) VALUES (:id, :id)"), {"id": shop})
            conn.execute(text("SELECT set_config('app.tenant_id', :id, true)"), {"id": shop})
            for index, price in enumerate(BOUNDARIES):
                key = f"{shop}-{index}"
                conn.execute(text("""
                    INSERT INTO products (tenant_id, id, external_id, title) VALUES (:shop, :id, :id, :title)
                """), {"shop": shop, "id": key, "title": f"Bag {index}"})
                conn.execute(text("INSERT INTO offers (product_id, id, sku) VALUES (:id, :id, :id)"), {"id": key})
                prices = {"regular": price}
                if shop == a:
                    prices = {"retail": price}
                    if index != 0:
                        prices["regular"] = "7999.00" if index == 2 else price
                conn.execute(text("INSERT INTO stocks (offer_id, warehouse_id, qty) VALUES (:id, 'main', 3)"), {"id": key})
                for kind, amount in prices.items():
                    conn.execute(text("""
                        INSERT INTO prices (offer_id, price_type, amount) VALUES (:id, :kind, :amount)
                    """), {"id": key, "kind": kind, "amount": amount})
    try:
        # A conflicting tenant header cannot select the other shop on a public host.
        client = TestClient(create_app())

        def storefront(route, shop=a, selected=None, **params):
            if selected:
                params["filters"] = json.dumps({"price": selected})
            headers = {"Host": host_a if shop == a else host_b, "X-Tenant-Id": b if shop == a else a}
            response = client.get("/api/v1/catalog/" + route, headers=headers, params=params)
            assert response.status_code == 200, response.text
            assert response.headers["X-Tenant-Id"] == shop
            return response.json()

        def checkout(shop, offer, *, client_price):
            headers = {"Host": host_a if shop == a else host_b}
            created = client.post("/api/v1/orders", headers=headers, json={
                "items": [{"offer_id": offer, "qty": 1, "price": client_price}], "total": client_price,
            })
            if created.status_code != 201:
                return created, None
            order_id = created.json()["id"]
            payment = client.get(f"/api/v1/orders/{order_id}/checkout/payment", headers={
                **headers, "X-Guest-Order-Session": created.headers["X-Guest-Order-Session"],
            })
            return created, payment

        yield storefront, a, b, checkout
    finally:
        with db._engine.begin() as conn:
            for shop in (a, b):
                conn.execute(text("SELECT set_config('app.tenant_id', :id, true)"), {"id": shop})
                ids = [f"{shop}-{index}" for index in range(len(BOUNDARIES))]
                conn.execute(text("DELETE FROM order_items WHERE tenant_id=:id"), {"id": shop})
                conn.execute(text("DELETE FROM orders WHERE tenant_id=:id"), {"id": shop})
                conn.execute(text("DELETE FROM stocks WHERE offer_id=ANY(:ids)"), {"ids": ids})
                conn.execute(text("DELETE FROM prices WHERE offer_id=ANY(:ids)"), {"ids": ids})
                conn.execute(text("DELETE FROM offers WHERE id=ANY(:ids)"), {"ids": ids})
                conn.execute(text("DELETE FROM products WHERE tenant_id=:id"), {"id": shop})
                conn.execute(text("DELETE FROM tenants WHERE id=:id"), {"id": shop})


def test_retail_boundaries_slug_roundtrip_and_merchants(stores):
    get, shop, regular, _ = stores
    result = get("facets")
    assert result["total_offers"] == 9
    ranges = [
        ("do-1000", "до 1000", (0, 1)),
        ("1000-3000", "1000-3000", (2, 3)),
        ("3000-5000", "3000-5000", (4, 5)),
        ("5000-10000", "5000-10000", (6, 7)),
        ("ot-10000", "от 10000", (8,)),
    ]
    assert result["facets"]["price"] == [
        {"value_slug": slug, "value_label_ru": f"Прайс retail · {label}", "count": len(ids)} for slug, label, ids in ranges
    ]
    for bucket, (_, _, indexes) in zip(result["facets"]["price"], ranges, strict=True):
        selected = [bucket["value_slug"]]
        filtered = get("facets", selected=selected)
        assert filtered["facets"]["price"] == [bucket] and filtered["total_offers"] == len(indexes)
        assert {product["id"] for product in get("products", selected=selected)} == {
            f"{shop}-{index}" for index in indexes
        }
    assert "price" not in get("facets", regular)["facets"]
    assert get("products", regular, ["do-1000"]) == []
    assert get("facets", regular, ["do-1000"])["total_offers"] == 0


def test_retail_range_and_numeric_bounds_do_not_duplicate_or_replace_regular(stores):
    get, shop, _, _ = stores
    selected = ["1000-3000", "ot-10000"]
    assert get("facets", selected=selected)["total_offers"] == 3
    assert len(get("products", selected=selected)) == 3
    limited = {"selected": selected, "price_min": "7999", "price_max": "7999"}
    assert get("facets", **limited)["total_offers"] == 1
    product, = get("products", **limited)
    assert product["id"] == f"{shop}-2" and product["min_price"]["amount"] == 7999
    # Numeric price filters remain inclusive and apply to regular prices.
    for amount, expected in (("1000", 0), ("3000", 1), ("10000", 1)):
        params = {"price_min": amount, "price_max": amount}
        assert get("facets", **params)["total_offers"] == len(get("products", **params)) == expected
    assert get("facets", selected=["not-a-range"])["total_offers"] == 0
    assert get("products", selected=["not-a-range"]) == []


def test_retail_range_and_numeric_bounds_must_match_same_variant(stores):
    get, shop, _, _ = stores
    with db._engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :id, true)"), {"id": shop})
        conn.execute(text("UPDATE offers SET product_id=:product WHERE id=:offer"), {
            "product": f"{shop}-2", "offer": f"{shop}-4",
        })
    # One variant matches the retail checkbox, another matches the numeric bounds.
    params = {"selected": ["1000-3000"], "price_min": "3000", "price_max": "3000"}
    assert get("facets", **params)["total_offers"] == 0
    assert get("products", **params) == []


def test_retail_filter_preserves_actual_order_and_payment_price(stores):
    get, shop, _, checkout = stores
    selected = ["1000-3000"]
    price_buckets = get("facets", selected=selected)["facets"]["price"]
    assert price_buckets[0]["value_label_ru"] == "Прайс retail · 1000-3000"
    product = next(product for product in get("products", selected=selected) if product["id"] == f"{shop}-2")
    assert product["min_price"]["amount"] == 7999
    created, payment = checkout(shop, product["id"], client_price=1000)
    assert created.status_code == 201 and payment.status_code == 200
    assert created.json()["total"] == 7999 and created.json()["items"][0]["price"] == 7999
    assert payment.json()["amount"] == "7999.00" and payment.json()["payment_status"] == "unavailable"
    retail_only = next(product for product in get("products", selected=["do-1000"]) if product["id"] == f"{shop}-0")
    assert retail_only["min_price"] is None
    declined, no_payment = checkout(shop, retail_only["id"], client_price=0)
    assert declined.status_code == 422 and no_payment is None
