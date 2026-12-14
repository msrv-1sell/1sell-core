import uuid
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, Table
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.core.app import create_app
from src.core.db import session_scope


client = TestClient(create_app())


def test_create_order_with_validation():
    """Тест создания заказа с валидацией офферов и цен"""
    # Подготавливаем тестовые данные
    with session_scope() as s:
        md = MetaData()
        t_products = Table("products", md, autoload_with=s.bind)
        t_offers = Table("offers", md, autoload_with=s.bind)
        t_prices = Table("prices", md, autoload_with=s.bind)
        t_stocks = Table("stocks", md, autoload_with=s.bind)

        # Создаём продукт и оффер
        s.execute(
            pg_insert(t_products)
            .values(id="test-product", external_id="test-product", title="Test Product")
            .on_conflict_do_nothing(index_elements=[t_products.c.id])
        )
        s.execute(
            pg_insert(t_offers)
            .values(id="test-offer", product_id="test-product", sku="test-offer")
            .on_conflict_do_nothing(index_elements=[t_offers.c.id])
        )
        s.execute(
            pg_insert(t_prices)
            .values(
                offer_id="test-offer",
                price_type="regular",
                amount=100.0,
                currency="RUB",
            )
            .on_conflict_do_nothing(
                index_elements=[t_prices.c.offer_id, t_prices.c.price_type]
            )
        )
        s.execute(
            pg_insert(t_stocks)
            .values(warehouse_id="main", offer_id="test-offer", qty=10.0)
            .on_conflict_do_nothing(
                index_elements=[t_stocks.c.warehouse_id, t_stocks.c.offer_id]
            )
        )
        s.commit()

    order_id = f"test-order-{uuid.uuid4().hex[:8]}"

    # Создаём заказ
    response = client.post(
        "/api/v1/orders",
        json={
            "id": order_id,
            "status": "new",
            "channel": "web",
            "items": [
                {
                    "offer_id": "test-offer",
                    "qty": 2.0,
                    "price": None,  # Цена будет взята из БД
                }
            ],
        },
    )

    assert response.status_code == 201
    data = response.json()
    assert data["id"] == order_id
    assert data["status"] == "new"
    assert data["channel"] == "web"
    assert data["total"] == 200.0  # 2 * 100.0
    assert len(data["items"]) == 1
    assert data["items"][0]["offer_id"] == "test-offer"
    assert data["items"][0]["qty"] == 2.0
    assert data["items"][0]["price"] == 100.0


def test_create_guest_order():
    """Тест создания гостевого заказа"""
    # Подготавливаем тестовые данные
    with session_scope() as s:
        md = MetaData()
        t_products = Table("products", md, autoload_with=s.bind)
        t_offers = Table("offers", md, autoload_with=s.bind)
        t_prices = Table("prices", md, autoload_with=s.bind)
        t_stocks = Table("stocks", md, autoload_with=s.bind)

        s.execute(
            pg_insert(t_products)
            .values(
                id="guest-product", external_id="guest-product", title="Guest Product"
            )
            .on_conflict_do_nothing(index_elements=[t_products.c.id])
        )
        s.execute(
            pg_insert(t_offers)
            .values(id="guest-offer", product_id="guest-product", sku="guest-offer")
            .on_conflict_do_nothing(index_elements=[t_offers.c.id])
        )
        s.execute(
            pg_insert(t_prices)
            .values(
                offer_id="guest-offer",
                price_type="regular",
                amount=50.0,
                currency="RUB",
            )
            .on_conflict_do_nothing(
                index_elements=[t_prices.c.offer_id, t_prices.c.price_type]
            )
        )
        s.execute(
            pg_insert(t_stocks)
            .values(warehouse_id="main", offer_id="guest-offer", qty=5.0)
            .on_conflict_do_nothing(
                index_elements=[t_stocks.c.warehouse_id, t_stocks.c.offer_id]
            )
        )
        s.commit()

    order_id = f"guest-order-{uuid.uuid4().hex[:8]}"

    # Создаём гостевой заказ
    response = client.post(
        "/api/v1/orders",
        json={
            "id": order_id,
            "status": "new",
            "channel": "web",
            "guest_email": "guest@example.com",
            "guest_phone": "+1234567890",
            "items": [{"offer_id": "guest-offer", "qty": 1.0}],
        },
    )

    assert response.status_code == 201
    data = response.json()
    assert data["id"] == order_id
    assert data["user_id"] is None
    assert data["guest_email"] == "guest@example.com"
    assert data["guest_phone"] == "+1234567890"
    assert data["total"] == 50.0


def test_create_order_validation_errors():
    """Тест валидации при создании заказа"""
    # Тест с несуществующим оффером
    response = client.post(
        "/api/v1/orders",
        json={
            "id": f"invalid-order-{uuid.uuid4().hex[:8]}",
            "status": "new",
            "items": [{"offer_id": "non-existent-offer", "qty": 1.0}],
        },
    )

    assert response.status_code == 422
    data = response.json()
    assert data["error"]["code"] == "invalid_offers"
    assert "non-existent-offer" not in response.text

    # Тест с недостаточным остатком
    with session_scope() as s:
        md = MetaData()
        t_products = Table("products", md, autoload_with=s.bind)
        t_offers = Table("offers", md, autoload_with=s.bind)
        t_prices = Table("prices", md, autoload_with=s.bind)
        t_stocks = Table("stocks", md, autoload_with=s.bind)

        s.execute(
            pg_insert(t_products)
            .values(
                id="low-stock-product",
                external_id="low-stock-product",
                title="Low Stock Product",
            )
            .on_conflict_do_nothing(index_elements=[t_products.c.id])
        )
        s.execute(
            pg_insert(t_offers)
            .values(
                id="low-stock-offer",
                product_id="low-stock-product",
                sku="low-stock-offer",
            )
            .on_conflict_do_nothing(index_elements=[t_offers.c.id])
        )
        s.execute(
            pg_insert(t_prices)
            .values(
                offer_id="low-stock-offer",
                price_type="regular",
                amount=25.0,
                currency="RUB",
            )
            .on_conflict_do_nothing(
                index_elements=[t_prices.c.offer_id, t_prices.c.price_type]
            )
        )
        s.execute(
            pg_insert(t_stocks)
            .values(warehouse_id="main", offer_id="low-stock-offer", qty=1.0)
            .on_conflict_do_nothing(
                index_elements=[t_stocks.c.warehouse_id, t_stocks.c.offer_id]
            )
        )
        s.commit()

    response = client.post(
        "/api/v1/orders",
        json={
            "id": f"low-stock-order-{uuid.uuid4().hex[:8]}",
            "status": "new",
            "items": [
                {
                    "offer_id": "low-stock-offer",
                    "qty": 5.0,  # Больше чем есть в наличии
                }
            ],
        },
    )

    assert response.status_code == 422
    data = response.json()
    assert data["error"]["code"] == "insufficient_stock"


def test_create_order_idempotency():
    """Тест идемпотентности создания заказа"""
    # Подготавливаем тестовые данные
    with session_scope() as s:
        md = MetaData()
        t_products = Table("products", md, autoload_with=s.bind)
        t_offers = Table("offers", md, autoload_with=s.bind)
        t_prices = Table("prices", md, autoload_with=s.bind)
        t_stocks = Table("stocks", md, autoload_with=s.bind)

        s.execute(
            pg_insert(t_products)
            .values(
                id="idem-product",
                external_id="idem-product",
                title="Idempotency Product",
            )
            .on_conflict_do_nothing(index_elements=[t_products.c.id])
        )
        s.execute(
            pg_insert(t_offers)
            .values(id="idem-offer", product_id="idem-product", sku="idem-offer")
            .on_conflict_do_nothing(index_elements=[t_offers.c.id])
        )
        s.execute(
            pg_insert(t_prices)
            .values(
                offer_id="idem-offer", price_type="regular", amount=75.0, currency="RUB"
            )
            .on_conflict_do_nothing(
                index_elements=[t_prices.c.offer_id, t_prices.c.price_type]
            )
        )
        s.execute(
            pg_insert(t_stocks)
            .values(warehouse_id="main", offer_id="idem-offer", qty=10.0)
            .on_conflict_do_nothing(
                index_elements=[t_stocks.c.warehouse_id, t_stocks.c.offer_id]
            )
        )
        s.commit()

    order_id = f"idem-order-{uuid.uuid4().hex[:8]}"
    idempotency_key = f"idem-key-{uuid.uuid4().hex[:16]}"

    order_data = {
        "id": order_id,
        "status": "new",
        "items": [{"offer_id": "idem-offer", "qty": 1.0}],
    }

    # Первый запрос
    response1 = client.post(
        "/api/v1/orders",
        json=order_data,
        headers={"Idempotency-Key": idempotency_key},
    )

    assert response1.status_code == 201
    data1 = response1.json()

    # Второй запрос с тем же ключом идемпотентности
    response2 = client.post(
        "/api/v1/orders",
        json=order_data,
        headers={"Idempotency-Key": idempotency_key},
    )

    assert response2.status_code == 201
    data2 = response2.json()

    # Ответы должны быть идентичными
    assert data1 == data2

    # Проверяем, что заказ создался только один раз
    with session_scope() as s:
        md = MetaData()
        t_orders = Table("orders", md, autoload_with=s.bind)
        orders = s.execute(
            t_orders.select().where(t_orders.c.id == order_id)
        ).fetchall()
        assert len(orders) == 1


def test_create_order_conflict():
    """Тест конфликта при создании заказа с существующим ID"""
    order_id = f"conflict-order-{uuid.uuid4().hex[:8]}"

    # Создаём заказ вручную
    with session_scope() as s:
        md = MetaData()
        t_orders = Table("orders", md, autoload_with=s.bind)
        s.execute(
            pg_insert(t_orders)
            .values(id=order_id, status="new", channel="web", total=0.0)
            .on_conflict_do_nothing(index_elements=[t_orders.c.id])
        )
        s.commit()

    # Пытаемся создать заказ с тем же ID
    response = client.post(
        "/api/v1/orders",
        json={
            "id": order_id,
            "status": "new",
            "items": [{"offer_id": "KT001-104", "qty": 1.0, "price": 100.0}],
        },
    )

    assert response.status_code == 409
    assert "Order already exists" in response.json()["error"]["message"]
