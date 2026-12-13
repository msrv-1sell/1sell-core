from uuid import uuid4

from fastapi.testclient import TestClient

from src.core.app import create_app


def test_imported_offers_prices_and_stocks_survive_restart_and_stay_in_shop(monkeypatch):
    monkeypatch.delenv("TEST_TENANT_ID", raising=False)
    monkeypatch.setenv("API_KEYS", "")
    marker = uuid4().hex
    shop_one = {"X-Tenant-Id": f"shop-one-{marker}"}
    shop_two = {"X-Tenant-Id": f"shop-two-{marker}"}
    key = {"Idempotency-Key": marker}
    first_product, second_product = f"p1-{marker}", f"p2-{marker}"
    first_offer, second_offer = f"o1-{marker}", f"o2-{marker}"
    payloads = {
        "/offers:batch": [
            {"id": first_offer, "product_id": first_product, "sku": "shared", "attributes": {"size": "M"}},
            {"product_id": second_product, "sku": "foreign"},
        ],
        "/prices:batch": [
            {"offer_id": first_offer, "price_type": "regular", "amount": 42.50, "currency": "EUR"},
            {"offer_id": second_offer, "price_type": "regular", "amount": 1},
        ],
        "/stocks:batch": [
            {"offer_id": first_offer, "warehouse_id": "main", "qty": 3},
            {"offer_id": second_offer, "warehouse_id": "main", "qty": 100},
        ],
    }
    prefix = "/api/v1"
    replays = {}

    with TestClient(create_app()) as client:
        for headers, product_id in [(shop_one, first_product), (shop_two, second_product)]:
            response = client.post(f"{prefix}/products:batch", headers=headers, json=[
                {"id": product_id, "external_id": marker, "title": f"Imported {marker}"},
            ])
            assert response.status_code == 200
            assert response.json()["succeeded"] == 1

        second_shop_payloads = {
            "/offers:batch": {"id": second_offer, "product_id": second_product, "sku": "shared"},
            "/prices:batch": {"offer_id": second_offer, "price_type": "regular", "amount": 90},
            "/stocks:batch": {"offer_id": second_offer, "warehouse_id": "main", "qty": 7},
        }
        for path, payload in second_shop_payloads.items():
            response = client.post(prefix + path, headers={**shop_two, **key}, json=[payload])
            assert response.status_code == 200
            assert response.json()["succeeded"] == 1

        for path, payload in payloads.items():
            response = client.post(prefix + path, headers={**shop_one, **key}, json=payload)
            assert response.status_code == 200
            result = response.json()
            assert (result["succeeded"], result["failed"]) == (1, 1)
            assert result["errors"][0]["index"] == 1
            replays[path] = result

    with TestClient(create_app()) as client:
        for path, payload in payloads.items():
            response = client.post(prefix + path, headers={**shop_one, **key}, json=payload)
            assert response.status_code == 200
            assert response.json() == replays[path]
            conflict = client.post(prefix + path, headers={**shop_one, **key}, json=payload[:1])
            assert conflict.status_code == 409

        shops = [
            (shop_one, first_product, first_offer, second_product, second_offer, 42.50, "EUR", 3),
            (shop_two, second_product, second_offer, first_product, first_offer, 90, "RUB", 7),
        ]
        for headers, product_id, offer_id, foreign_product, foreign_offer, amount, currency, qty in shops:
            catalog = client.get(f"{prefix}/catalog/products", headers=headers, params={"q": marker})
            assert catalog.status_code == 200
            assert [row["id"] for row in catalog.json()] == [product_id]
            assert catalog.json()[0]["min_price"] == {"amount": amount, "currency": currency}

            detail = client.get(f"{prefix}/catalog/products/{product_id}", headers=headers)
            assert detail.status_code == 200
            assert [row["id"] for row in detail.json()["offers"]] == [offer_id]
            assert detail.json()["offers"][0]["price"]["currency"] == currency
            assert detail.json()["min_price"] == {"amount": amount, "currency": currency}
            assert client.get(f"{prefix}/catalog/products/{foreign_product}", headers=headers).status_code == 404

            offers = client.get(f"{prefix}/catalog/offers", headers=headers)
            assert offers.status_code == 200
            assert [row["id"] for row in offers.json()] == [offer_id]
            assert offers.json()[0]["price"]["amount"] == amount

            export = client.get(f"{prefix}/products", headers=headers)
            assert export.status_code == 200
            assert [row["id"] for row in export.json()] == [product_id]

            cart = client.post(f"{prefix}/cart/items", headers=headers, json={
                "offer_id": foreign_offer, "qty": 1,
            })
            assert cart.status_code == 422
            assert cart.json()["error"]["code"] == "offer_not_found"

            order = client.post(f"{prefix}/orders", headers=headers, json={
                "items": [{"offer_id": offer_id, "qty": qty}],
            })
            assert order.status_code == 201
            assert order.json()["total"] == amount * qty
            assert order.json()["items"][0]["price"] == amount

            for requested_offer, requested_qty, code in [
                (offer_id, qty + 1, "insufficient_stock"),
                (foreign_offer, 1, "invalid_offers"),
            ]:
                response = client.post(f"{prefix}/orders", headers=headers, json={
                    "items": [{"offer_id": requested_offer, "qty": requested_qty}],
                })
                assert response.status_code == 422
                assert response.json()["error"]["code"] == code


def test_image_imports_keep_uploaded_catalog_videos(monkeypatch):
    monkeypatch.delenv("TEST_TENANT_ID", raising=False)
    monkeypatch.setenv("API_KEYS", "")
    marker = uuid4().hex
    headers = {"X-Tenant-Id": f"shop-{marker}"}
    product = {"id": marker, "external_id": marker, "title": f"Video {marker}"}
    offer = {"product_id": marker, "sku": "demo"}
    cover = "https://example.test/cover.png"
    replacement = "https://example.test/replacement.jpg"
    product_clip = f"/media/tenants/ab/seller-products/{'a' * 64}/gallery/{'b' * 64}.mp4"
    offer_clip = product_clip.replace("seller-products", "seller-variants")

    with TestClient(create_app()) as client:
        detail = f"/api/v1/catalog/products/{marker}"

        def import_images(product_images, offer_images):
            for kind, payload in (
                ("products", {**product, "images": product_images}),
                ("offers", {**offer, "images": offer_images}),
            ):
                response = client.post(f"/api/v1/{kind}:batch", headers=headers, json=[payload])
                assert response.status_code == 200 and response.json()["succeeded"] == 1, response.json()

        import_images([product_clip, cover], [offer_clip, cover])
        initial = client.get(detail, headers=headers).json()
        import_images([cover], [cover])
        unchanged = client.get(detail, headers=headers).json()
        assert unchanged["gallery"] == initial["gallery"]
        assert unchanged["offers"][0]["gallery"] == initial["offers"][0]["gallery"]
        assert unchanged["primary_image_url"] == cover

        import_images([replacement, product_clip], [replacement, offer_clip])
        echoed = client.get(detail, headers=headers).json()
        assert [item["url"] for item in echoed["gallery"]] == [replacement, product_clip]
        assert [item["url"] for item in echoed["offers"][0]["gallery"]] == [replacement, offer_clip]

        import_images([replacement], [])
        changed = client.get(detail, headers=headers).json()
        assert changed["gallery"] == [{"kind": "image", "url": replacement}, {"kind": "video", "url": product_clip}]
        assert changed["primary_image_url"] == replacement
        assert changed["offers"][0]["images"] == []
        assert changed["offers"][0]["videos"] == [offer_clip]
