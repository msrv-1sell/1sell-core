import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core import db
from src.core.app import create_app

from test_seller_memberships import seller_shops as seller_shops


@pytest.mark.parametrize("entity", ("product", "variant"))
def test_catalog_import_preserves_seller_edits_and_refreshes_other_fields(entity, seller_shops, monkeypatch):
    (shop, _), accounts = seller_shops
    integration_token = uuid4().hex
    product, variant, other_variant = (uuid4().hex for _ in range(3))
    owner = accounts["owner_a"][2]
    with db.session_scope(tenant_id=shop) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(
            f"GRANT SELECT, INSERT, UPDATE ON products, offers, prices, stocks, idempotency TO {role}"
        )
        conn.exec_driver_sql(f"GRANT USAGE ON SEQUENCE prices_id_seq, stocks_id_seq TO {role}")
        conn.exec_driver_sql(
            f"GRANT SELECT ON api_keys, categories, tenant_hosting_plans, hosting_invoices, "
            f"agent_stock_reservations, agent_stock_reservation_items TO {role}"
        )
        conn.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:shop, :owner, 'owner')
        """), {"shop": shop, "owner": accounts["owner_a"][1]})
        conn.execute(text("""
            INSERT INTO api_keys (key, role, tenant_id, enabled) VALUES (:key, 'readwrite', :shop, true)
        """), {"key": integration_token, "shop": shop})
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({"shop.example.test": shop}))

    client = TestClient(create_app())
    catalog = f"/api/v1/seller/shops/{shop}/catalog"
    integration = {"Authorization": f"Bearer {integration_token}"}
    product_key = {"id": product, "external_id": product, "title": "Original title"}
    variant_key = {"id": variant, "product_id": product, "sku": "EDITED-SKU"}
    initial = {"material": "Хлопок", "old_label": "Удаляется продавцом", "origin": "Россия", "legacy": "Убрано из выгрузки"}
    replacement = {
        "material": "Полиэстер", "old_label": "Импорт вернул удалённое поле", "origin": "Беларусь",
        "finish": "Новое поле импорта", "care": "Конфликт с ручным добавлением",
    }

    def batch(kind, headers=integration, **payload):
        response = client.post(f"/api/v1/{kind}:batch", headers=headers, json=[payload])
        assert response.status_code == 200 and response.json()["succeeded"] == 1, response.text
        return response.json()

    def view():
        response = client.get(f"/api/v1/catalog/products/{product}", headers={"Host": "shop.example.test"})
        assert response.status_code == 200, response.text
        return response.json()

    def specification_state():
        detail = client.get(catalog + "/detail", params={"external_id": product}, headers=owner).json()
        if entity == "product":
            return detail["specifications"]
        return next(item["specifications"] for item in detail["variants"] if item["id"] == variant)

    def specification(operation, name, value=None, *, version=None, status=200):
        route, query = "/specifications", {"external_id": product}
        if entity == "variant":
            route, query = "/variant/specifications", {**query, "offer_id": variant}
        response = client.patch(catalog + route, headers=owner, params=query, json={
            "expected_version": version or specification_state()["version"], "operation": operation, "name": name, "value": value,
        })
        assert response.status_code == status, response.text
        return response.json()

    try:
        old_image = "https://cdn.example.test/original.webp"
        batch("products", **product_key, attributes=initial, description="Старое описание", images=[old_image])
        batch("offers", **variant_key, attributes={**initial, "цвет": "Белый", "size": "XL"},
              description_md="Старое описание SKU", barcode="87654321", images=[old_image])
        batch("offers", id=other_variant, product_id=product, sku="OTHER-SKU", attributes=initial)
        if entity == "variant":
            batch("prices", offer_id=variant, price_type="regular", amount=1200)
            batch("stocks", offer_id=variant, warehouse_id="main", qty=4)
        specification("edit", "material", "Лён 70%, хлопок 30%")
        specification("add", "care", ["Стирать при 30 °C", "Сушить в тени"])
        specification("remove", "old_label")
        # A seller can also explicitly retain an imported value without changing it.
        specification("edit", "origin", "Россия")
        image = f"https://cdn.example.test/{entity}.webp"
        manual_values = {"material": "Лён 70%, хлопок 30%", "care": ["Стирать при 30 °C", "Сушить в тени"], "origin": "Россия"}
        if entity == "product":
            updated = {**product_key, "title": "New title", "description": "Новое описание", "images": [image]}
            key = {**integration, "Idempotency-Key": uuid4().hex}
            result = batch("products", key, **updated, attributes=replacement)
            assert batch("products", key, **updated, attributes=replacement) == result
            public = view()
            assert public["title"] == "New title"
            assert public["description_md"] == "Новое описание"
            assert public["images"] == [image]
            assert public["specifications"] == {**manual_values, "finish": "Новое поле импорта"}
            exported = client.get("/api/v1/products", headers=integration).json()
            assert {"seller_attribute_overrides", "attribute_import_snapshot"}.isdisjoint(exported[0])
            batch("products", **updated, attributes=None)
            assert view()["specifications"] == manual_values
        else:
            axes = client.patch(catalog + "/variant/attributes", headers=owner, params={
                "external_id": product, "offer_id": variant,
            }, json={"color": "Синий", "size": None})
            assert axes.status_code == 200, axes.text
            updated = {**variant_key, "description_md": "Новое описание SKU", "images": [image], "barcode": "12345678"}
            batch("offers", **updated, attributes={
                **replacement, "color": "Красный", "цвет": "Красный", "size": "XXL", "размер": "XXL",
            })
            batch("offers", id=other_variant, product_id=product, sku="OTHER-SKU", attributes=replacement)
            batch("prices", offer_id=variant, price_type="regular", amount=1470)
            batch("stocks", offer_id=variant, warehouse_id="main", qty=8)
            offers = {item["id"]: item for item in view()["offers"]}
            assert offers[variant]["description_md"] == "Новое описание SKU"
            assert offers[variant]["images"] == [image]
            assert offers[variant]["price"]["amount"] == 1470
            assert offers[variant]["available_quantity"] == 8
            assert offers[variant]["specifications"] == {**manual_values, "finish": "Новое поле импорта", "color": "Синий"}
            assert offers[other_variant]["specifications"] == replacement
            assert {"seller_attribute_overrides", "attribute_import_snapshot"}.isdisjoint(offers[variant])
            with db.session_scope(tenant_id=shop) as session:
                assert session.scalar(text("SELECT barcode FROM offers WHERE id = :id"), {"id": variant}) == "12345678"
            # A partial import leaves the merged attributes alone. An explicit clear removes only imported keys.
            batch("offers", **updated)
            assert next(item for item in view()["offers"] if item["id"] == variant)["specifications"] == offers[variant]["specifications"]
            batch("offers", **updated, attributes=None)
            assert next(item for item in view()["offers"] if item["id"] == variant)["specifications"] == {
                **manual_values, "color": "Синий",
            }

        assert specification_state()["manual"]["material"]["import_state"] == "missing"
        specification("add", "seller_only", "Указано продавцом")
        kind = "products" if entity == "product" else "offers"
        incoming = {**replacement, "material": "Последний материал"}
        if entity == "variant":
            incoming.update({"цвет": "Графитовый", "размер": "XS"})
        batch(kind, **updated, attributes=incoming)
        before = specification_state()
        assert before["manual"]["material"] == {
            "value": manual_values["material"], "removed": False,
            "import_state": "available", "imported_value": "Последний материал",
        }
        assert before["manual"]["old_label"]["removed"] is True
        assert before["manual"]["seller_only"]["import_state"] == "missing"
        if entity == "variant":
            assert before["manual"]["color"]["imported_value"] == "Графитовый"
            assert before["manual"]["size"]["removed"] is True

        batch(kind, **updated, attributes={**incoming, "material": "Новейший материал"})
        assert specification_state()["values"] == before["values"]
        specification("restore", "material", version=before["version"], status=409)
        batch(kind, **updated)
        restored = specification("restore", "material")
        assert restored["values"]["material"] == "Новейший материал"
        assert "material" not in restored["manual"]
        restored = specification("restore", "old_label")
        assert restored["values"]["old_label"] == replacement["old_label"]
        restored = specification("restore", "seller_only")
        assert "seller_only" not in restored["values"] and "seller_only" not in restored["manual"]
        if entity == "variant":
            specification("restore", "color")
            restored = specification("restore", "size")
            assert {"color", "size"}.isdisjoint(restored["manual"])

        final_feed = {**incoming, "material": "Обновление после возврата", "old_label": "Новое название"}
        batch(kind, **updated, attributes=final_feed)
        public = view()
        values = public["specifications"] if entity == "product" else next(
            item["specifications"] for item in public["offers"] if item["id"] == variant
        )
        assert values["material"] == "Обновление после возврата"
        assert values["old_label"] == "Новое название"
        assert values["origin"] == "Россия"
        if entity == "variant":
            assert values["цвет"] == "Графитовый"
            assert values["размер"] == "XS"
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("DELETE FROM api_keys WHERE key = :key"), {"key": integration_token})
            conn.execute(text("DELETE FROM idempotency WHERE tenant_id = :shop"), {"shop": shop})
            conn.execute(text("DELETE FROM prices WHERE offer_id = :id"), {"id": variant})
            conn.execute(text("DELETE FROM stocks WHERE offer_id = :id"), {"id": variant})
            conn.execute(text("DELETE FROM offers WHERE product_id = :id"), {"id": product})
            conn.execute(text("DELETE FROM products WHERE id = :id"), {"id": product})
