import json
from datetime import datetime, timedelta, timezone
from io import BytesIO
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import text

from src.core import db
from src.core.app import create_app
from src.core.media_config import media_config
from src.core.services.hosting import HostingPlan, SKU_LIMITS
from src.core.services.markdown import markdown_renderer, seller_markdown_renderer
from src.core.services.seller_memberships import ROLE_OPERATIONS
from src.core.tasks.cleanup import cleanup_orphaned_media

from test_seller_memberships import seller_shops as seller_shops
from test_sale_terms_acceptance import configured_sale


def test_seller_payment_discrepancies_require_owner_and_filter_inside_shop(seller_shops, monkeypatch):
    (shop, other), accounts = seller_shops
    order_id, other_order = f"{shop}-web", f"{other}-web"
    with db.session_scope(tenant_id=shop) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT ON payment_discrepancies TO {role}")
        conn.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:tenant, :user, :role)
        """), [{"tenant": tenant, "user": accounts[user][1], "role": access} for tenant, user, access in (
            (shop, "owner_a", "owner"), (shop, "active", "staff"), (other, "owner_b", "owner"),
        )])
        for tenant, order in ((shop, order_id), (other, other_order)):
            params = {"tenant": tenant, "order": order}
            conn.execute(text("""
                INSERT INTO orders (id, tenant_id, status, channel) VALUES (:order, :tenant, 'paid', 'web')
            """), params)
            conn.execute(text("""
                INSERT INTO payment_discrepancies
                    (tenant_id, order_id, operation, operation_id, reason, first_seen_at, last_seen_at)
                VALUES (:tenant, :order, 'payment', 'internal-operation', 'invalid_response', now(), now())
            """), params)
    owner, staff, foreign = (accounts[name][2] for name in ("owner_a", "active", "owner_b"))
    endpoint = f"/api/v1/seller/shops/{shop}/payment-discrepancies"
    other_endpoint = f"/api/v1/seller/shops/{other}/payment-discrepancies"
    try:
        client = TestClient(create_app())
        response = client.get(endpoint, headers=owner)
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        row, = response.json()["records"]
        assert row["order_id"] == order_id and row["operation"] == "payment"
        assert "internal-operation" not in response.text and other_order not in response.text
        assert client.get(endpoint, headers=staff).status_code == 403
        with monkeypatch.context() as change:
            change.setitem(ROLE_OPERATIONS, "staff", ("billing.manage",))
            change.setitem(ROLE_OPERATIONS, "owner", ("orders.read",))
            assert client.get(endpoint, headers=staff).status_code == 403
            assert client.get(endpoint, headers=owner).status_code == 403
        assert client.get(endpoint, headers=foreign).status_code == 403
        assert client.get(endpoint).status_code == 401
        assert client.get(endpoint, headers=owner, params={"order_id": other_order}).json() == {
            "records": [], "has_more": False,
        }
        foreign_record, = client.get(other_endpoint, headers=foreign).json()["records"]
        assert foreign_record["order_id"] == other_order

        with db.session_scope(tenant_id=shop) as session:
            assert session.scalars(text("SELECT order_id FROM payment_discrepancies")).all() == [order_id]
        with db.session_scope(tenant_id=other) as session:
            assert session.scalars(text("SELECT order_id FROM payment_discrepancies")).all() == [other_order]
        with db.session_scope(tenant_id="") as session:
            assert session.scalar(text("SELECT count(*) FROM payment_discrepancies")) == 0
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("DELETE FROM orders WHERE id = ANY(:ids)"), {"ids": [order_id, other_order]})


def test_owner_publishes_versioned_sale_settings_for_own_shop(seller_shops, monkeypatch):
    (shop, other), accounts = seller_shops
    with db.session_scope(tenant_id=shop) as session:
        role = session.scalar(text("SELECT current_user"))
        session.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role)
            VALUES (:tenant, :owner, 'owner'), (:tenant, :staff, 'staff')
        """), {"tenant": shop, "owner": accounts["owner_a"][1], "staff": accounts["active"][1]})
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON store_sale_terms TO {role}")
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({"shop-a.example.test": shop, "shop-b.example.test": other}))
    current_url = f"/api/v1/seller/shops/{shop}/sale-terms"
    another_url = f"/api/v1/seller/shops/{other}/sale-terms"
    owner = accounts["owner_a"][2]
    payload = {"expected_version": None, "settings": configured_sale()}
    client = TestClient(create_app())
    try:
        assert client.get(current_url, headers=owner).json()["version"] is None
        assert client.put(current_url, headers=accounts["active"][2], json=payload).status_code == 403
        assert client.put(another_url, headers=owner, json=payload).status_code == 403
        published = client.put(current_url, headers=owner, json=payload)
        assert published.status_code == 200, published.text
        first = published.json()
        assert first["settings"] == payload["settings"]
        assert client.put(current_url, headers=owner, json=payload).json() == first
        public = client.get("/api/v1/meta/sale-terms", headers={"Host": "shop-a.example.test"})
        assert public.headers["Cache-Control"] == "no-store"
        assert public.json() == {"tenant_id": shop, "version": first["version"],
                                 "document_url": first["document_url"], "sale_settings": first["settings"]}
        assert "sale_settings" not in client.get("/api/v1/meta/sale-terms", headers={"Host": "shop-b.example.test"}).json()

        changed = {**payload["settings"], "shipping": {"pickup": "Пункт выдачи, 3"}}
        conflict = client.put(current_url, headers=owner, json={**payload, "settings": changed})
        assert conflict.status_code == 409, conflict.text
        new_edition = client.put(current_url, headers=owner, json={
            "expected_version": first["version"], "settings": changed,
        })
        assert new_edition.status_code == 200, new_edition.text
        assert new_edition.json()["version"] != first["version"]
        assert new_edition.json()["settings"]["shipping"] == {"pickup": "Пункт выдачи, 3", "delivery": None}
    finally:
        with db.session_scope(tenant_id=shop) as session:
            session.execute(text("DELETE FROM store_sale_terms WHERE tenant_id=:tenant"), {"tenant": shop})


def test_seller_cover_replaces_photo_and_preserves_imported_gallery(seller_shops, monkeypatch, tmp_path):
    (shop_a, shop_b), accounts = seller_shops
    with db.session_scope(tenant_id=shop_a) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON products TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT ON offers, categories, prices, stocks, "
                             f"agent_stock_reservations, agent_stock_reservation_items, storefront_appearance, "
                             f"storefront_appearance_publications TO {role}")
    monkeypatch.setattr(media_config, "local_path", str(tmp_path))
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({
        "shop-a.example.test": shop_a, "shop-b.example.test": shop_b,
    }))
    imported = "https://images.example.com/original.png"
    with db.session_scope(tenant_id=shop_a) as session:
        session.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:tenant, :user, 'owner')
        """), {"tenant": shop_a, "user": accounts["owner_a"][1]})
        session.execute(text("""
            INSERT INTO products (id, tenant_id, external_id, title, images)
            VALUES (:tenant, :tenant, 'photo-item', 'Photo item', :images)
        """), {"tenant": shop_a, "images": json.dumps([imported])})
    client = TestClient(create_app())
    upload = f"/api/v1/seller/shops/{shop_a}/catalog/photo"
    shop_host = {"Host": "shop-a.example.test"}
    foreign_host = {"Host": "shop-b.example.test"}
    owner = accounts["owner_a"][2]

    def png(color):
        output = BytesIO()
        Image.new("RGB", (12, 8), color).save(output, format="PNG")
        return output.getvalue()

    def post(data, headers=owner):
        return client.post(upload, headers=headers, data={"external_id": "photo-item"}, files={
            "photo": ("cover.png", data, "image/png"),
        })

    try:
        assert post(png("blue"), accounts["owner_b"][2]).status_code == 403
        assert post(b"not an image").status_code == 422
        assert post(b"0" * (900 * 1024 + 1)).status_code == 413
        assert not list(tmp_path.iterdir())
        saved = post(png("blue"))
        assert saved.status_code == 200, saved.text
        first = saved.json()["url"]
        assert first.startswith(f"/media/tenants/{shop_a.encode().hex()}/")
        assert post(png("blue")).json()["url"] == first
        assert client.get(first, headers=shop_host).headers["content-type"] == "image/webp"
        assert client.get(first, headers=foreign_host).status_code == 404
        second = post(png("red")).json()["url"]
        assert first != second
        product = client.get(f"/api/v1/catalog/products/{shop_a}", headers=shop_host)
        assert product.json()["images"] == [second, imported]
        assert product.json()["primary_image_url"] == second
        assert cleanup_orphaned_media()["deleted_count"] == 1
        assert client.get(first, headers=shop_host).status_code == 404
        assert client.get(second, headers=shop_host).status_code == 200

        gallery_url = upload.removesuffix("/photo") + "/gallery"
        detail = upload.removesuffix("/photo") + "/detail"
        lookup = {"external_id": "photo-item"}

        def append(color, headers=owner):
            return client.post(f"{gallery_url}/photos", headers=headers, params=lookup, files={
                "photo": ("product.png", png(color), "image/png"),
            })

        def update(version, ids, headers=owner):
            return client.patch(gallery_url, headers=headers, params=lookup,
                                json={"expected_version": version, "photo_ids": ids})

        initial = client.get(detail, headers=owner, params=lookup).json()["gallery"]
        assert [p["preview_url"] for p in initial["photos"]] == ["https://shop-a.example.test" + second, imported]
        other = accounts["owner_b"][2]
        assert append("green", other).status_code == 403
        assert append("green").status_code == 200
        appended = append("yellow").json()
        assert append("yellow").json() == appended
        cover, external, green, yellow = appended["photos"]
        assert update(initial["version"], []).status_code == 409
        assert update(appended["version"], ["a" * 64]).status_code == 422
        ids = [yellow["id"], cover["id"], external["id"]]
        assert update(appended["version"], ids, other).status_code == 403
        saved = update(appended["version"], ids).json()
        assert saved["photos"] == [yellow, cover, external]
        assert update(appended["version"], ids).json() == saved
        yellow_path = yellow["preview_url"].removeprefix("https://shop-a.example.test")
        public = client.get(f"/api/v1/catalog/products/{shop_a}", headers=shop_host).json()
        assert public["images"] == [yellow_path, second, imported]
        assert public["primary_image_url"] == yellow_path
        assert cleanup_orphaned_media()["deleted_count"] == 1
        assert client.get(green["preview_url"].removeprefix("https://shop-a.example.test"), headers=shop_host).status_code == 404

        new_cover = post(png("purple")).json()["url"]
        gallery = client.get(detail, headers=owner, params=lookup).json()["gallery"]
        assert [p["preview_url"] for p in gallery["photos"]] == ["https://shop-a.example.test" + new_cover, yellow["preview_url"], imported]
        assert update(gallery["version"], []).json()["photos"] == []
        assert client.get(f"/api/v1/catalog/products/{shop_a}", headers=shop_host).json()["images"] == []
    finally:
        with db.session_scope(tenant_id=shop_a) as session:
            session.execute(text("DELETE FROM products WHERE tenant_id=:tenant"), {"tenant": shop_a})


def test_seller_edits_axes_and_photo_for_one_variant(seller_shops, monkeypatch, tmp_path):
    (shop, other), accounts = seller_shops
    owner, staff, foreign = (accounts[name][2] for name in ("owner_a", "active", "owner_b"))
    with db.session_scope(tenant_id=shop) as session:
        role = session.scalar(text("SELECT current_user"))
    product, secondary = uuid4().hex, uuid4().hex
    variant_id, other_variant = uuid4().hex, uuid4().hex
    imported = "https://example.com/offer-gallery.png"
    original = {"цвет": {"value_slug": "navy", "value_label_ru": "Синий"}, "material": "Хлопок"}
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON offers, products TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT ON prices, stocks, agent_stock_reservations, agent_stock_reservation_items, "
                             f"storefront_appearance, storefront_appearance_publications TO {role}")
        conn.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:shop, :user, :role)
        """), [{"shop": tenant, "user": accounts[user][1], "role": access} for tenant, user, access in (
            (shop, "owner_a", "owner"), (shop, "active", "staff"), (other, "owner_b", "owner"),
        )])
        conn.execute(text("""
            INSERT INTO products (id, tenant_id, external_id, title) VALUES (:id, :shop, :id, 'Variant photo fixture')
        """), [{"id": product, "shop": shop}, {"id": secondary, "shop": other}])
        conn.execute(text("""
            INSERT INTO offers (id, product_id, sku, attributes, images)
            VALUES (:id, :product, 'TEST-SKU', CAST(:attrs AS jsonb), CAST(:images AS jsonb))
        """), [{"id": identifier, "product": item, "attrs": json.dumps(original), "images": json.dumps([imported])}
               for identifier, item in ((variant_id, product), (other_variant, secondary))])

    monkeypatch.setattr(media_config, "local_path", str(tmp_path))
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({"variant-a.example.test": shop, "variant-b.example.test": other}))
    client = TestClient(create_app())
    catalog = f"/api/v1/seller/shops/{shop}/catalog"
    attrs_url = f"{catalog}/variant/attributes"
    params = {"external_id": product, "offer_id": variant_id}
    own_host = {"Host": "variant-a.example.test"}
    foreign_host = {"Host": "variant-b.example.test"}

    def photo(color, headers=staff, route="photo"):
        data = BytesIO()
        Image.new("RGB", (40, 30), color).save(data, "PNG")
        return client.post(f"{catalog}/variant/{route}", headers=headers, params=params,
                           files={"photo": ("variant.png", data.getvalue(), "image/png")})

    try:
        assert client.patch(attrs_url, headers=foreign, params=params, json={"color": "Красный"}).status_code == 403
        assert client.patch(attrs_url, headers=owner, params={**params, "offer_id": other_variant},
                            json={"color": "Красный"}).status_code == 404
        assert client.patch(attrs_url, headers=owner, params=params, json={"size": "!"}).status_code == 422
        assert client.patch(attrs_url, headers=staff, params=params, json={"color": "Синий", "size": "XL"}).status_code == 200
        public = client.get("/api/v1/catalog/offers", headers=own_host, params={"product_id": product}).json()[0]
        assert public["attributes"] == {**original, "size": {"value_slug": "xl", "value_label_ru": "XL"}}
        assert client.patch(attrs_url, headers=staff, params=params, json={"color": "Бордовый"}).status_code == 200
        assert client.patch(attrs_url, headers=staff, params=params, json={"size": None}).status_code == 200

        assert photo("red", foreign).status_code == 403
        assert client.post(f"{catalog}/variant/photo", headers=owner, params=params,
                           files={"photo": ("variant.png", b"invalid", "image/png")}).status_code == 422
        first = photo("red")
        assert first.status_code == 200, first.text
        assert photo("red").json() == first.json()
        second = photo("blue").json()["url"]
        assert first.json()["url"] != second
        assert "/seller-variants/" in second
        assert client.get(second, headers=own_host).headers["Content-Type"] == "image/webp"
        assert client.get(second, headers=foreign_host).status_code == 404
        assert cleanup_orphaned_media()["deleted_count"] == 1
        assert client.get(first.json()["url"], headers=own_host).status_code == 404
        assert client.get(second, headers=own_host).status_code == 200

        appearance = client.get(f"{catalog}/detail", headers=staff, params={"external_id": product}).json()["variants"][0]
        assert appearance["color"] == "Бордовый" and appearance["size"] is None
        assert appearance["photo_url"] == "https://variant-a.example.test" + second
        assert appearance["attributes"] == {"color": {"value_slug": "bordovyy", "value_label_ru": "Бордовый"}, "material": "Хлопок"}
        ours = client.get("/api/v1/catalog/offers", headers=own_host).json()[0]
        theirs = client.get("/api/v1/catalog/offers", headers=foreign_host).json()[0]
        assert ours["images"] == [second, imported]
        assert theirs["images"] == [imported] and theirs["attributes"] == original

        gallery_url = f"{catalog}/variant/gallery"
        initial = appearance["gallery"]
        assert [p["preview_url"] for p in initial["photos"]] == ["https://variant-a.example.test" + second, imported]

        def append(color):
            response = photo(color, route="gallery/photos")
            assert response.status_code == 200, response.text
            return response.json()

        def save(version, ids, headers=staff):
            return client.patch(gallery_url, headers=headers, params=params,
                                json={"expected_version": version, "photo_ids": ids})

        green = append("green")["photos"][-1]
        expanded = append("yellow")
        assert append("yellow") == expanded
        cover, external, _, yellow = expanded["photos"]
        assert expanded["photos"][2] == green
        assert save(initial["version"], []).status_code == 409
        assert save(expanded["version"], ["a" * 64]).status_code == 422
        assert save(expanded["version"], [yellow["id"], yellow["id"]]).status_code == 422
        ordered_ids = [yellow["id"], external["id"], cover["id"]]
        assert save(expanded["version"], ordered_ids, foreign).status_code == 403
        reordered = save(expanded["version"], ordered_ids).json()
        assert reordered["photos"] == [yellow, external, cover]
        assert save(expanded["version"], ordered_ids).json() == reordered
        ours = client.get("/api/v1/catalog/offers", headers=own_host).json()[0]
        assert ours["images"] == [yellow["preview_url"].removeprefix("https://variant-a.example.test"), imported, second]
        assert cleanup_orphaned_media()["deleted_count"] == 1
        assert client.get(green["preview_url"].removeprefix("https://variant-a.example.test"), headers=own_host).status_code == 404

        legacy_cover = photo("purple").json()["url"]
        saved = client.get(f"{catalog}/detail", headers=owner, params={"external_id": product}).json()["variants"][0]["gallery"]
        assert [photo["preview_url"] for photo in saved["photos"]] == [
            "https://variant-a.example.test" + legacy_cover, yellow["preview_url"], imported,
        ]
        assert save(saved["version"], []).json()["photos"] == []
        assert client.get("/api/v1/catalog/offers", headers=own_host).json()[0]["images"] == []
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("DELETE FROM offers WHERE id IN (:id, :other)"), {"id": variant_id, "other": other_variant})
            conn.execute(text("DELETE FROM products WHERE id IN (:id, :other)"), {"id": product, "other": secondary})


def test_seller_edits_product_and_variant_specifications_without_overwriting_other_data(seller_shops, monkeypatch):
    (shop, other), accounts = seller_shops
    owner, staff, foreign = (accounts[name][2] for name in ("owner_a", "active", "owner_b"))
    product, secondary = uuid4().hex, uuid4().hex
    variant_id, other_variant = uuid4().hex, uuid4().hex
    original_product = {"brand": {"value": "Лён & Ко", "value_slug": "len-ko"}, "weight": 14.5}
    original_variant = {"color": {"value_slug": "gray", "value_label_ru": "Серый"}, "length": 45, "washable": False}
    with db.session_scope(tenant_id=shop) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON offers, products TO {role}")
        conn.exec_driver_sql(
            f"GRANT SELECT ON categories, prices, stocks, agent_stock_reservations, agent_stock_reservation_items TO {role}"
        )
        conn.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role)
            VALUES (:tenant, :user, :access)
        """), [{"tenant": tenant, "user": accounts[user][1], "access": access} for tenant, user, access in (
            (shop, "owner_a", "owner"), (shop, "active", "staff"), (other, "owner_b", "owner"),
        )])
        conn.execute(text("""
            INSERT INTO products (id, tenant_id, external_id, title, attributes)
            VALUES (:id, :tenant, :id, 'Specifications fixture', CAST(:attrs AS json))
        """), [{"id": item, "tenant": tenant, "attrs": json.dumps(original_product)}
               for item, tenant in ((product, shop), (secondary, other))])
        conn.execute(text("""
            INSERT INTO offers (id, product_id, sku, attributes) VALUES (:id, :product, 'TEST-SKU', CAST(:attrs AS jsonb))
        """), [{"id": variant, "product": item, "attrs": json.dumps(original_variant)}
               for variant, item in ((variant_id, product), (other_variant, secondary))])

    client = TestClient(create_app())
    catalog = f"/api/v1/seller/shops/{shop}/catalog"
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({"shop-a.example.test": shop, "shop-b.example.test": other}))
    params = {"external_id": product}
    variant_params = {**params, "offer_id": variant_id}

    def edit(path, query, version, name, value=None, *, operation="add", headers=owner):
        return client.patch(catalog + path, headers=headers, params=query, json={
            "expected_version": version, "operation": operation, "name": name, "value": value,
        })

    try:
        detail = client.get(catalog + "/detail", headers=owner, params=params).json()
        common = detail["specifications"]
        variant = detail["variants"][0]["specifications"]
        assert common["values"] == {"brand": "Лён & Ко", "weight": 14.5}
        assert variant["values"] == {"length": 45, "washable": False}
        product_route, variant_route = "/specifications", "/variant/specifications"
        assert edit(product_route, params, common["version"], "Состав", "Лён", headers=foreign).status_code == 403
        assert edit(variant_route, {**variant_params, "offer_id": other_variant}, variant["version"],
                    "Отделка", "Матовая").status_code == 404
        assert edit(variant_route, variant_params, variant["version"], "цвет", "Красный").status_code == 422
        assert edit(product_route, params, common["version"], "Brand", "Дубликат").status_code == 422

        updated = edit(product_route, params, common["version"], "Состав", ["Лён 70%", "Хлопок 30%"], headers=staff)
        assert updated.status_code == 200, updated.text
        assert edit(product_route, params, common["version"], "weight", 20, operation="edit").status_code == 409
        changed = edit(variant_route, variant_params, variant["version"], "length", 52.5, operation="edit")
        assert changed.status_code == 200, changed.text
        edited = edit(variant_route, variant_params, changed.json()["version"], "washable", operation="remove")
        assert edited.status_code == 200, edited.text
        assert edited.json()["values"] == {"length": 52.5}
        assert edited.json()["manual"]["washable"]["removed"] is True
        assert edited.json()["manual"]["length"]["import_state"] == "unavailable"
        unavailable = edit(variant_route, variant_params, edited.json()["version"], "length", operation="restore")
        assert unavailable.status_code == 422
        assert unavailable.json()["error"]["code"] == "seller_specification_import_unavailable"

        public = client.get(f"/api/v1/catalog/products/{product}", headers={"Host": "shop-a.example.test"}).json()
        assert public["attributes"]["brand"] == "len-ko"
        assert public["specifications"] == {**common["values"], "Состав": ["Лён 70%", "Хлопок 30%"]}
        assert public["offers"][0]["specifications"] == {"color": "Серый", "length": 52.5}
        list_ = client.get(f"/api/v1/catalog/offers?product_id={product}", headers={"Host": "shop-a.example.test"}).json()
        assert list_[0]["attributes"]["color"] == original_variant["color"]
        assert list_[0]["specifications"]["length"] == 52.5
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("DELETE FROM offers WHERE id IN (:id, :other)"), {"id": variant_id, "other": other_variant})
            conn.execute(text("DELETE FROM products WHERE id IN (:id, :other)"), {"id": product, "other": secondary})


def test_descriptions_do_not_share_markdown_references():
    for renderer in (markdown_renderer, seller_markdown_renderer):
        source = "[Size][guide]\n\n[guide]: https://example.com/size"
        assert 'href="https://example.com/size"' in renderer.render_product_description(source)
        assert renderer.render_product_description("[Size][guide]") == "<p>[Size][guide]</p>"
        assert renderer.render_offer_description("[Size][guide]") == "<p>[Size][guide]</p>"
        assert renderer.render_product_description("  \n") is None
    image = "![Size](https://example.com/size.png)"
    assert "<img " in markdown_renderer.render_product_description(image)
    assert "<img " not in seller_markdown_renderer.render_product_description(image)


def test_seller_description_is_scoped_read_only_and_rendered(seller_shops, monkeypatch):
    (shop, other), accounts = seller_shops
    source = (
        "## Sizes\n\n- **Small**\n- Large\n\n"
        "| Width | Height |\n| --- | --- |\n| 10 | 20 |\n\n"
        '<a href="https://example.com/size" class="button" target="_blank">Guide</a>\n\n'
        '![Size](https://example.com/size.png) <button>Extra</button>'
    )
    with db.session_scope(tenant_id=shop) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT ON products, offers, prices, stocks, "
                             f"agent_stock_reservation_items, agent_stock_reservations TO {role}")
        conn.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role)
            VALUES (:shop, :owner, 'owner'), (:shop, :reader, 'staff'), (:other, :foreign, 'owner')
        """), {"shop": shop, "other": other, "owner": accounts["owner_a"][1],
               "reader": accounts["active"][1], "foreign": accounts["owner_b"][1]})
        conn.execute(text("""
            INSERT INTO products (tenant_id, id, external_id, title, description_md)
            VALUES (:tenant, :id, :external, 'Example', :description)
        """), [{"tenant": tenant, "id": uuid4().hex, "external": external, "description": description}
               for tenant, external, description in (
                   (shop, "item", source), (shop, "empty", None),
                   (other, "item", "Other shop"), (other, "other-only", "Other shop"),
               )])
    try:
        monkeypatch.setitem(ROLE_OPERATIONS, "staff", ("catalog.read",))
        client = TestClient(create_app())
        url = f"/api/v1/seller/shops/{shop}/catalog/detail"
        reader = accounts["active"][2]
        result = client.get(url, params={"external_id": "item"}, headers=reader)
        assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
        assert result.json()["description_md"] == source
        html = result.json()["description_html"]
        assert "<h2>Sizes</h2>" in html and "<li><strong>Small</strong></li>" in html
        assert "<table>" in html and "<td>20</td>" in html
        assert '<a href="https://example.com/size">Guide</a>' in html
        assert all(part not in html for part in ("<img", "size.png", "<button", "class=", "target="))
        empty = client.get(url, params={"external_id": "empty"}, headers=reader).json()
        assert empty["description_md"] is None and empty.get("description_html") is None
        assert client.get(url, params={"external_id": "other-only"}, headers=reader).status_code == 404
        assert client.get(url, params={"external_id": "item"}, headers=accounts["owner_b"][2]).status_code == 403
        monkeypatch.setitem(ROLE_OPERATIONS, "staff", ("orders.read",))
        assert client.get(url, params={"external_id": "item"}, headers=reader).status_code == 403
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE tenant_id IN (:shop, :other)"), {"shop": shop, "other": other})


def test_seller_catalog_filters_own_categories_and_minimum_regular_rub_price(seller_shops):
    (shop, other), accounts = seller_shops
    owner = accounts["owner_a"][2]
    root, child, unrelated = (uuid4().hex for _ in range(3))
    products = {name: uuid4().hex for name in ("bag", "legacy", "euro", "foreign", "empty")}
    with db.session_scope(tenant_id=shop) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT ON products, offers, prices, categories TO {role}")
        conn.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:tenant, :user, 'owner')
        """), [{"tenant": tenant, "user": accounts[user][1]}
               for tenant, user in ((shop, "owner_a"), (other, "owner_b"))])
        conn.execute(text("""
            INSERT INTO categories (id, parent_id, code, title, sort_order, is_active, level, path, created_at, updated_at)
            VALUES (:id, :parent, :id, :title, 0, true, :level, :path, now(), now())
        """), [
            {"id": root, "parent": None, "title": "Снаряжение", "level": 0, "path": f"/{root}/"},
            {"id": child, "parent": root, "title": "Рюкзаки", "level": 1, "path": f"/{root}/{child}/"},
            {"id": unrelated, "parent": None, "title": "Чужая категория", "level": 0, "path": f"/{unrelated}/"},
        ])
        conn.execute(text("""
            INSERT INTO products (id, tenant_id, external_id, title, category_id, category)
            VALUES (:id, :tenant, :external, :title, :assigned, :imported)
        """), [
            {"id": products[name], "tenant": tenant, "external": name, "title": title, "assigned": assigned, "imported": imported}
            for name, tenant, title, assigned, imported in (
                ("bag", shop, "Городской рюкзак", child, None),
                ("legacy", shop, "Кошелёк", None, " Аксессуары "),
                ("euro", shop, "Куртка", None, "Аксессуары"),
                ("empty", shop, "Черновик", None, None),
                ("foreign", other, "Чужой рюкзак", unrelated, None),
            )
        ])
        conn.execute(text("INSERT INTO offers (id, product_id, sku) VALUES (:id, :product, :sku)"), [
            {"id": f"{products[name]}-{sku}", "product": products[name], "sku": sku}
            for name, sku in (("bag", "BLUE"), ("bag", "OTHER"), ("legacy", "MINI"), ("euro", "EU"), ("foreign", "BLUE"))
        ])
        conn.execute(text("""
            INSERT INTO prices (offer_id, price_type, amount, currency) VALUES (:id, :type, :amount, :currency)
        """), [
            {"id": f"{products[name]}-{sku}", "type": price_type, "amount": amount, "currency": currency}
            for name, sku, price_type, amount, currency in (
                ("bag", "BLUE", "regular", "100.25", "RUB"),
                ("bag", "BLUE", "sale", "1.00", "RUB"),
                ("bag", "OTHER", "regular", "250.00", "RUB"),
                ("legacy", "MINI", "regular", "140.50", "RUB"),
                ("euro", "EU", "regular", "80.00", "EUR"),
                ("foreign", "BLUE", "regular", "100.25", "RUB"),
            )
        ])
    url = f"/api/v1/seller/shops/{shop}/catalog"
    client = TestClient(create_app())

    def listing(**query):
        response = client.get(url, headers=owner, params=query)
        assert response.status_code == 200, response.text
        return response.json()

    try:
        options = client.get(url + "/categories", headers=owner).json()
        assert {item["value"] for item in options} == {f"tree:{root}", f"tree:{child}", "text:Аксессуары"}
        fits = listing(category=f"tree:{root}", min_price="100.25", max_price="100.25", q="blue")
        assert [(row["external_id"], row["category_title"], row["min_price"]) for row in fits] == [
            ("bag", "Рюкзаки", "100.25")
        ]
        assert fits[0]["primary_category_path"] == f"/{root}/{child}/"
        assert [row["external_id"] for row in listing(category="text:Аксессуары", min_price="140", max_price="141")] == ["legacy"]
        assert {row["min_price"] for row in listing(category="text:Аксессуары")} == {None, "140.50"}
        assert [row["external_id"] for row in listing(category="none")] == ["empty"]
        assert listing(category=f"tree:{unrelated}") == []
        assert listing(category=f"tree:{root}", min_price=200, max_price=300) == []
        assert listing(limit=1, offset=1)[0]["external_id"] == "empty"
        for invalid in ({"min_price": "200", "max_price": "100"}, {"min_price": "-1"}, {"max_price": "2.123"}):
            assert client.get(url, headers=owner, params=invalid).status_code == 422
        assert client.get(url + "/categories", headers=accounts["owner_b"][2]).status_code == 403
    finally:
        with db._engine.begin() as conn:
            for product in products.values():
                conn.execute(text("DELETE FROM prices WHERE offer_id IN (SELECT id FROM offers WHERE product_id=:id)"), {"id": product})
                conn.execute(text("DELETE FROM offers WHERE product_id=:id"), {"id": product})
                conn.execute(text("DELETE FROM products WHERE id=:id"), {"id": product})
            conn.execute(text("DELETE FROM categories WHERE id IN (:root, :unrelated)"), {"root": root, "unrelated": unrelated})


def test_seller_operations_are_shop_and_role_scoped(seller_shops, monkeypatch):
    (shop_a, shop_b), accounts = seller_shops
    with db.session_scope(tenant_id=shop_a) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON products, orders, order_deliveries TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT ON hosting_invoices, ai_pack_invoices, ai_usage_events, "
                             f"tenant_hosting_plans, offers, prices, categories TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT ON checkout_provider_profiles TO {role}")
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({
        "shop-a.example.test": shop_a, "shop-b.example.test": shop_b,
    }))
    monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", "{}")
    monkeypatch.setenv("YOOKASSA_TEST_ENABLED", "1")
    monkeypatch.setenv("SELLER_OPERATIONS_TEST_PAYMENT_KEY", "synthetic-payment-key")
    a = f"/api/v1/seller/shops/{shop_a}"
    b = f"/api/v1/seller/shops/{shop_b}"
    owner = accounts["owner_a"][2]
    staff = accounts["active"][2]
    for shop, members in ((shop_a, ("owner_a", "active")), (shop_b, ("owner_b",))):
        with db.session_scope(tenant_id=shop) as session:
            session.execute(text("""
                INSERT INTO seller_memberships (tenant_id, user_id, role)
                VALUES (:tenant, :user, :role)
            """), [
                {"tenant": shop, "user": accounts[member][1], "role": "owner" if member.startswith("owner") else "staff"}
                for member in members
            ])
            session.execute(text("""
                INSERT INTO orders (id, tenant_id, status, channel)
                VALUES (:tenant, :tenant, 'paid', 'web')
            """), {"tenant": shop})
            session.execute(text("""
                INSERT INTO order_deliveries (tenant_id, order_id, shipping)
                VALUES (:tenant, :tenant, '{"address":{"display":"Synthetic address"}}')
            """), {"tenant": shop})

    try:
        client = TestClient(create_app())
        payload = {"external_id": "shared-product", "title": "Synthetic product A"}
        assert client.put(f"{a}/catalog", headers=staff, json=payload).status_code == 200
        assert client.put(f"{b}/catalog", headers=accounts["owner_b"][2], json={
            **payload, "title": "Synthetic product B",
        }).status_code == 200
        listed = client.get(f"{a}/catalog", headers=staff)
        assert listed.headers["Cache-Control"] == "no-store"
        assert [product["title"] for product in listed.json()] == [payload["title"]]
        assert client.get(f"{b}/catalog", headers={**staff, "X-Tenant-Id": shop_a}).status_code == 403
        assert client.get(f"{a}/orders", headers=staff).json()[0]["shipping"]["address"]["display"] == "Synthetic address"

        fulfillment = f"{a}/orders/{shop_a}/fulfillment"
        assert client.patch(fulfillment, headers=staff, json={"status": "delivered"}).status_code == 409
        for _ in range(2):
            assert client.patch(fulfillment, headers=staff, json={"status": "packed"}).status_code == 200
        assert client.patch(f"{a}/orders/{shop_b}/fulfillment", headers=staff, json={"status": "packed"}).status_code == 404
        assert client.get(f"{a}/orders/export", headers=staff).status_code == 403
        export = client.get(f"{a}/orders/export", headers=owner).json()
        assert [order["id"] for order in export["orders"]] == [shop_a]
        assert "shipping" not in export["orders"][0]
        imported = uuid4().hex
        with db.session_scope(tenant_id=shop_a) as session:
            session.execute(text("""
                INSERT INTO orders (id, tenant_id, status, channel) VALUES (:id, :tenant, 'processing', 'ozon')
            """), {"id": imported, "tenant": shop_a})
        marketplace_fulfillment = f"{a}/orders/{imported}/fulfillment"
        assert client.patch(marketplace_fulfillment, headers=staff, json={"status": "packed"}).status_code == 200
        assert client.patch(marketplace_fulfillment, headers=staff, json={"status": "shipped"}).status_code == 409
        assert client.get(f"{a}/domains", headers=owner).json() == ["shop-a.example.test"]
        summary = client.get(f"{a}/hosting", headers=owner)
        assert summary.json()["plan"] == "free"
        assert summary.json()["invoices"] == []
        profile = f"{a}/payment-profile/check"
        assert client.post(profile, headers=staff).status_code == 403
        missing = client.post(profile, headers=owner)
        assert missing.status_code == 409 and missing.json()["error"]["code"] == "seller_test_payment_profile_unavailable"
        monkeypatch.setenv("AGENT_TENANT_PAYMENT_CONFIG", json.dumps({shop_a: {
            "provider": "yookassa-test", "shop_id": "123", "secret_ref": "SELLER_OPERATIONS_TEST_PAYMENT_KEY",
            "return_url": "https://shop-a.example.test/checkout/return", "receipt": {
                "mode": "with_payment", "vat_code": 1, "payment_subject": "commodity", "payment_mode": "full_payment",
            },
        }}))
        configured = client.post(profile, headers=owner)
        assert configured.status_code == 200 and configured.json() == {"provider": "yookassa-test"}

        assert client.delete(f"{a}/staff/{accounts['active'][1]}", headers=owner).status_code == 204
        assert client.get(f"{a}/orders", headers=staff).status_code == 403
    finally:
        for shop in (shop_a, shop_b):
            with db.session_scope(tenant_id=shop) as session:
                session.execute(text("DELETE FROM orders WHERE tenant_id = :tenant"), {"tenant": shop})
                session.execute(text("DELETE FROM products WHERE tenant_id = :tenant"), {"tenant": shop})


def test_seller_reads_only_own_hosting_invoices_without_bank_details(seller_shops):
    (shop, other), accounts = seller_shops
    owner, staff, other_owner = (accounts[name] for name in ("owner_a", "active", "owner_b"))
    with db.session_scope(tenant_id=shop) as session:
        role = session.scalar(text("SELECT current_user"))
    now = datetime.now(timezone.utc)
    shop_invoices = (
        (shop, "next", now + timedelta(days=8), now + timedelta(days=16), False),
        (shop, "current", now - timedelta(days=1), now + timedelta(days=8), True),
        (other, "foreign", now - timedelta(days=1), now + timedelta(days=8), True),
    )
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT ON hosting_invoices, ai_pack_invoices, ai_usage_events, "
                             f"tenant_hosting_plans, offers, products, orders TO {role}")
        conn.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role)
            VALUES (:tenant, :user, :role)
        """), [{"tenant": tenant, "user": user, "role": membership} for tenant, user, membership in (
            (shop, owner[1], "owner"), (shop, staff[1], "staff"), (other, other_owner[1], "owner"),
        )])
        conn.execute(text("""
            INSERT INTO hosting_invoices (
                id, tenant_id, external_number, plan, amount_kopecks, period_start, period_end,
                bank_operation_id, paid_at, received_kopecks
            )
            VALUES (:id, :tenant, :number, 'pro', :amount, :start, :end, :operation, :paid_at, :received)
        """), [{
            "id": uuid4(), "tenant": tenant, "number": number, "amount": 999999999999999999,
            "start": start, "end": end, "operation": uuid4().hex if paid else None,
            "paid_at": now if paid else None, "received": 999999999999999999 if paid else None,
        } for tenant, number, start, end, paid in shop_invoices])

    scope = f"/api/v1/seller/shops/{shop}/hosting"
    try:
        client = TestClient(create_app())
        assert client.get(scope, headers=staff[2]).status_code == 403
        assert client.get(scope, headers=other_owner[2]).status_code == 403
        result = client.get(scope, headers=owner[2])
        assert result.status_code == 200, result.text
        assert result.headers["Cache-Control"] == "no-store"
        report = result.json()
        assert report["plan"] == "pro"
        assert report["orders_limit"] == 5000
        assert [(row["external_number"], row["period_status"]) for row in report["invoices"]] == [
            ("next", "unpaid"), ("current", "active"),
        ]
        assert report["invoices"][1]["amount_kopecks"] == "999999999999999999"
        assert set(report["invoices"][1]) == {
            "external_number", "plan", "amount_kopecks", "period_start", "period_end", "period_status",
        }
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("DELETE FROM hosting_invoices WHERE tenant_id IN (:shop, :other)"), {
                "shop": shop, "other": other,
            })


def test_seller_filters_orders_and_sees_only_own_sanitized_import_status(seller_shops):
    (shop, other), accounts = seller_shops
    with db.session_scope(tenant_id=shop) as session:
        role = session.scalar(text("SELECT current_user"))
    now = datetime.now(timezone.utc)
    previous = now - timedelta(minutes=30)
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT ON orders, order_deliveries, connector_jobs TO {role}")
        conn.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:tenant, :user, :role)
        """), [{"tenant": tenant, "user": accounts[user][1], "role": access} for tenant, user, access in (
            (shop, "owner_a", "owner"), (shop, "active", "staff"), (other, "owner_b", "owner"),
        )])
        own_orders = [f"{shop}-{suffix}" for suffix in ("ozon1", "ozon2", "web")]
        conn.execute(text("""
            INSERT INTO orders (id, tenant_id, status, channel, created_at) VALUES (:id, :tenant, 'new', :channel, :now)
        """), [{"id": order_id, "tenant": tenant, "channel": channel, "now": now} for order_id, tenant, channel in (
            (own_orders[0], shop, "ozon"), (own_orders[1], shop, "ozon"), (own_orders[2], shop, "web"),
            (f"{other}-ozon", other, "ozon"),
        )])
        params = [{"tenant": tenant, "channel": channel, "status": state, "created": created, "due": due,
                   "attempt": attempt, "claim": uuid4(), "lease": now - timedelta(seconds=1),
                   "outcome": json.dumps({"data": data}), "id": uuid4(), "request": uuid4().hex}
                  for tenant, channel, state, created, due, attempt, data in (
            (shop, "ozon", "succeeded", previous, previous, 1, {"orders": 2}),
            (shop, "ozon", "running", now, now, 5, {}),
            (shop, "wildberries", "pending", now, now + timedelta(minutes=5), 1,
             {"code": "provider_or_core_unavailable"}),
            (shop, "yandex-market", "succeeded", previous, previous, 1, {"orders": 3}),
            (shop, "mock", "succeeded", now, now, 1, {"orders": 9}),
            (other, "yandex-market-test", "succeeded", now, now, 1, {"orders": 999}),
        )]
        conn.execute(text("""
            INSERT INTO connector_jobs (id, tenant_id, channel, request_key, job_type, payload, status,
                attempt, max_attempts, created_at, not_before, claim_id, lease_end, outcome)
            VALUES (:id, :tenant, :channel, :request, 'pull_orders', '{"token":"synthetic-private-data"}', :status,
                :attempt, 5, :created, :due, :claim, :lease, CAST(:outcome AS jsonb))
        """), params)
    url = f"/api/v1/seller/shops/{shop}"
    owner, staff, foreign = (accounts[name][2] for name in ("owner_a", "active", "owner_b"))
    try:
        client = TestClient(create_app())
        assert client.get(f"{url}/orders?channel=ozon", headers=foreign).status_code == 403
        assert client.get(f"{url}/orders?channel=", headers=owner).status_code == 422
        listed = client.get(f"{url}/orders?channel=ozon", headers=staff)
        assert [row["id"] for row in listed.json()] == own_orders[1::-1]
        exported = client.get(f"{url}/orders/export?channel=ozon&limit=1", headers=owner).json()
        assert exported["next_offset"] == 1
        assert [row["id"] for row in exported["orders"]] == [own_orders[1]]
        assert client.get(f"{url}/orders/export?channel=ozon", headers=staff).status_code == 403
        report_url = f"{url}/marketplace-imports"
        assert client.get(report_url, headers=staff).status_code == 403
        assert client.get(report_url, headers=foreign).status_code == 403
        report = client.get(report_url, headers=owner)
        assert report.status_code == 200 and report.headers["Cache-Control"] == "no-store"
        assert "synthetic-private-data" not in report.text
        jobs = {row["channel"]: row for row in report.json()}
        assert set(jobs) == {"ozon", "wildberries", "yandex-market"}
        assert jobs["ozon"]["status"] == "failed"
        assert jobs["ozon"]["reason"] == "lease_expired"
        assert datetime.fromisoformat(jobs["ozon"]["last_success_at"]) == previous
        assert jobs["wildberries"]["status"] == "retry_scheduled"
        assert jobs["wildberries"]["reason"] == "provider_or_core_unavailable"
        assert datetime.fromisoformat(jobs["wildberries"]["retry_at"]) > now
        assert jobs["yandex-market"]["orders"] == 3
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("DELETE FROM orders WHERE tenant_id IN (:tenant, :other)"), {"tenant": shop, "other": other})


def test_seller_reads_order_items_and_exports_without_contact_details(seller_shops):
    (shop, other), accounts = seller_shops
    with db.session_scope(tenant_id=shop) as session:
        role = session.scalar(text("SELECT current_user"))
    order_id, other_order = f"{shop}/purchase", f"{other}-purchase"
    offer_id = f"{shop}-offer"
    contact = "synthetic-buyer@example.test"
    with db._engine.begin() as conn:
        conn.exec_driver_sql(
            f"GRANT SELECT ON orders, order_items, order_deliveries, products, offers, "
            f"payments, payment_refunds, agent_stock_reservations TO {role}"
        )
        conn.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:tenant, :user, :role)
        """), [{"tenant": tenant, "user": accounts[user][1], "role": access} for tenant, user, access in (
            (shop, "owner_a", "owner"), (shop, "active", "staff"), (other, "owner_b", "owner"),
        )])
        conn.execute(text("""
            INSERT INTO products (id, tenant_id, external_id, title) VALUES (:shop, :shop, :shop, 'Test kit')
        """), {"shop": shop})
        conn.execute(text("""
            INSERT INTO offers (id, product_id, sku) VALUES (:offer, :shop, 'KIT-42')
        """), {"offer": offer_id, "shop": shop})
        conn.execute(text("""
            INSERT INTO orders (id, tenant_id, status, channel, total, guest_email)
            VALUES (:id, :tenant, 'paid', 'ozon', 154.25, :contact)
        """), [{"id": target, "tenant": tenant, "contact": contact} for target, tenant in (
            (order_id, shop), (other_order, other),
        )])
        conn.execute(text("""
            INSERT INTO order_items (order_id, tenant_id, offer_id, qty, price)
            VALUES (:order, :tenant, :offer, 1.250, 123.40)
        """), {"order": order_id, "tenant": shop, "offer": offer_id})
        conn.execute(text("""
            INSERT INTO order_deliveries (tenant_id, order_id, shipping)
            VALUES (:tenant, :order, '{"method":"pickup","address":{"display":"Test point"},
                                     "fee":"0.00","meta":{"private":"not-for-ui"}}')
        """), {"tenant": shop, "order": order_id})
        conn.execute(text("""
            INSERT INTO payments (id, tenant_id, order_id, amount, currency, provider, status)
            VALUES (:id, :tenant, :order, 154.25, 'RUB', 'dev', 'succeeded')
        """), {"id": f"{shop}-payment", "tenant": shop, "order": order_id})
        conn.execute(text("""
            INSERT INTO payment_refunds (id, payment_id, amount, currency, status)
            VALUES (:id, :payment, 20.25, 'RUB', 'succeeded')
        """), {"id": f"{shop}-refund", "payment": f"{shop}-payment"})
    client = TestClient(create_app())
    base = f"/api/v1/seller/shops/{shop}/orders"
    owner, staff, foreign = (accounts[name][2] for name in ("owner_a", "active", "owner_b"))
    try:
        detail = client.get(f"{base}/detail", headers=staff, params={"order_id": order_id})
        assert detail.status_code == 200 and detail.headers["Cache-Control"] == "no-store"
        data = detail.json()
        assert data["id"] == order_id and data["currency"] == "RUB" and data["total"] == "154.25"
        assert data["refund_summary"] == {"currency": "RUB", "refunded_amount": "20.25", "pending_amount": "0.00"}
        assert data["items"] == [{"offer_id": offer_id, "title": "Test kit", "sku": "KIT-42",
                                  "qty": "1.250", "price": "123.40"}]
        assert data["shipping"] == {"method": "pickup", "address": "Test point", "fee": "0.00"}
        assert data["guest_email"] == contact
        assert "not-for-ui" not in detail.text
        assert client.get(f"{base}/detail", headers=staff, params={"order_id": other_order}).status_code == 404
        assert client.get(f"{base}/detail", headers=foreign, params={"order_id": order_id}).status_code == 403
        assert client.get(f"{base}/detail", params={"order_id": order_id}).status_code == 401
        assert client.get(f"{base}/export?include_items=true", headers=staff).status_code == 403
        default = client.get(f"{base}/export", headers=owner).json()
        expanded = client.get(f"{base}/export?include_items=true&channel=ozon", headers=owner).json()
        assert "items" not in default["orders"][0]
        assert expanded["orders"] == [{**default["orders"][0], "items": data["items"]}]
        assert "shipping" not in expanded["orders"][0] and "guest_email" not in expanded["orders"][0]
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("DELETE FROM payments WHERE tenant_id=:tenant"), {"tenant": shop})
            conn.execute(text("DELETE FROM order_items WHERE tenant_id=:tenant"), {"tenant": shop})
            conn.execute(text("DELETE FROM orders WHERE tenant_id IN (:tenant,:other)"), {"tenant": shop, "other": other})
            conn.execute(text("DELETE FROM offers WHERE product_id=:tenant"), {"tenant": shop})
            conn.execute(text("DELETE FROM products WHERE tenant_id=:tenant"), {"tenant": shop})


def test_seller_publishes_priced_stocked_variant_atomically(seller_shops, monkeypatch):
    (shop_a, shop_b), accounts = seller_shops
    with db.session_scope(tenant_id=shop_a) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON products, offers, prices, stocks TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT ON categories, hosting_invoices, tenant_hosting_plans, agent_stock_reservations, "
                             f"agent_stock_reservation_items TO {role}")
        conn.exec_driver_sql(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {role}")
        conn.exec_driver_sql(f"GRANT UPDATE ON unf_stock_guards TO {role}")
    monkeypatch.setitem(SKU_LIMITS, HostingPlan.FREE, 1)
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({
        "shop-a.example.test": shop_a, "shop-b.example.test": shop_b,
    }))
    with db.session_scope(tenant_id=shop_a) as session:
        session.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role)
            VALUES (:tenant, :user, 'owner')
        """), {"tenant": shop_a, "user": accounts["owner_a"][1]})

    url = f"/api/v1/seller/shops/{shop_a}/catalog"
    payload = {
        "external_id": "demo-variant", "title": "Synthetic variant",
        "offer": {"sku": "SHOP-SKU", "price": "2490.50", "stock": 3},
    }
    owner = accounts["owner_a"][2]
    client = TestClient(create_app())
    try:
        assert client.put(url, headers=accounts["owner_b"][2], json=payload).status_code == 403
        assert client.put(url, headers=owner, json={
            **payload, "offer": {**payload["offer"], "price": "12.345"},
        }).status_code == 422
        for _ in range(2):
            response = client.put(url, headers=owner, json=payload)
            assert response.status_code == 200, response.text

        rejected = client.put(url, headers=owner, json={**payload, "external_id": "over-quota"})
        assert rejected.status_code == 409
        metadata = {k: payload[k] for k in ("external_id", "title")}
        assert client.put(url, headers=owner, json=metadata).json() == metadata
        products = client.get(url, headers=owner).json()
        assert [p["external_id"] for p in products] == [payload["external_id"]]

        listing = "/api/v1/catalog/offers"
        offers = client.get(listing, headers={"Host": "shop-a.example.test"}).json()
        assert len(offers) == 1
        assert offers[0]["sku"] == payload["offer"]["sku"]
        assert offers[0]["price"]["amount"] == 2490.50
        assert offers[0]["price"]["currency"] == "RUB"
        assert offers[0]["available_quantity"] == 3
        assert client.get(listing, headers={"Host": "shop-b.example.test"}).json() == []

        scope = {"external_id": payload["external_id"]}
        detail = client.get(f"{url}/detail", headers=owner, params=scope)
        assert detail.status_code == 200 and detail.headers["Cache-Control"] == "no-store"
        first, = detail.json()["variants"]
        assert first["price"] == "2490.50" and first["stock"] == "3.000" and first["available"] == "3.000"
        assert client.get(f"{url}/detail", params=scope, headers=accounts["owner_b"][2]).status_code == 403
        assert client.put(f"{url}/variant", params={"external_id": "missing"}, headers=owner,
                          json=payload["offer"]).status_code == 404
        for search in ("YNTHE", "variant", "shop-sku"):
            assert client.get(url, params={"q": search}, headers=owner).json() == products
        assert client.get(url, params={"q": "%"}, headers=owner).json() == []

        monkeypatch.setitem(SKU_LIMITS, HostingPlan.FREE, 2)
        extra = {"sku": "SECOND", "price": "1499.50", "stock": 1}
        assert client.put(f"{url}/variant", params=scope, headers=owner, json=extra).status_code == 200
        updated = {"price": "3199.10", "stock": 0}
        change = {**scope, "offer_id": first["id"]}
        assert client.patch(f"{url}/variant", params=change, headers=accounts["owner_b"][2], json=updated).status_code == 403
        assert client.patch(f"{url}/variant", params={**change, "external_id": "missing"},
                            headers=owner, json=updated).status_code == 404
        assert client.patch(f"{url}/variant", params=change, headers=owner, json=updated).status_code == 200
        detail = client.get(f"{url}/detail", params={**scope, "limit": 1}, headers=owner).json()
        assert detail["title"] == payload["title"] and detail["next_offset"] == 1
        assert detail["variants"][0]["sku"] == extra["sku"] and detail["variants"][0]["price"] == extra["price"]
        following = client.get(f"{url}/detail", params={**scope, "limit": 1, "offset": 1}, headers=owner).json()
        assert following["next_offset"] is None and following["variants"][0]["id"] == first["id"]
        offers = {o["sku"]: o for o in client.get(listing, headers={"Host": "shop-a.example.test"}).json()}
        assert offers[first["sku"]]["price"]["amount"] == 3199.10
        assert offers[first["sku"]]["available_quantity"] == 0
        assert offers[extra["sku"]]["price"]["amount"] == 1499.50

        with db._engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO unf_stock_guards (stock_id, tenant_id, source_id, active, revision)
                SELECT id, :tenant, :source, true, 1 FROM stocks WHERE offer_id=:offer AND warehouse_id='main'
            """), {"tenant": shop_a, "source": uuid4(), "offer": first["id"]})
        forbidden = {"price": "11.00", "stock": 4}
        increased = client.patch(f"{url}/variant", params=change, headers=owner, json=forbidden)
        assert increased.status_code == 409 and increased.json()["error"]["code"] == "unf_stock_reconciliation_required"
        increased = client.put(f"{url}/variant", params=scope, headers=owner, json={**forbidden, "sku": first["sku"]})
        assert increased.status_code == 409 and increased.json()["error"]["code"] == "unf_stock_reconciliation_required"
        increased = client.put(url, headers=owner, json={**payload, "offer": {**forbidden, "sku": first["sku"]}})
        assert increased.status_code == 409 and increased.json()["error"]["code"] == "unf_stock_reconciliation_required"
        offers = {o["sku"]: o for o in client.get(listing, headers={"Host": "shop-a.example.test"}).json()}
        assert offers[first["sku"]]["price"]["amount"] == 3199.10
        assert offers[first["sku"]]["available_quantity"] == 0
        assert client.patch(f"{url}/variant", params=change, headers=owner, json=updated).status_code == 200
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("DELETE FROM unf_stock_guards WHERE tenant_id=:tenant"), {"tenant": shop_a})
        with db.session_scope(tenant_id=shop_a) as session:
            for table in ("prices", "stocks"):
                session.execute(text(f"""
                    DELETE FROM {table} WHERE offer_id IN (
                        SELECT o.id FROM offers o JOIN products p ON p.id=o.product_id WHERE p.tenant_id=:tenant
                    )
                """), {"tenant": shop_a})
            session.execute(text("""
                DELETE FROM offers WHERE product_id IN (SELECT id FROM products WHERE tenant_id=:tenant)
            """), {"tenant": shop_a})
            session.execute(text("DELETE FROM products WHERE tenant_id=:tenant"), {"tenant": shop_a})
