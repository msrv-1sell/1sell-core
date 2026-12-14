from __future__ import annotations

from typing import Annotated, Optional

from fastapi import APIRouter, Query, Response, HTTPException
from sqlalchemy import and_, select, func, text
import hashlib
import json

from ..catalog_attributes import ATTRIBUTE_STORAGE_COLUMNS, catalog_attributes, catalog_specifications
from ..catalog_media import catalog_gallery_items, catalog_media_kind, catalog_media_urls
from ..db import session_scope
from ..table_metadata import reflected_tables
from ..mw.tenant import get_tenant_id
from ..models.catalog import ProductPublic, ProductDetail, OfferPublic, Money, Price
from ..repositories.agent_stock import AgentStockRepository, WAREHOUSE
from ..services.markdown import markdown_renderer
from ..utils.slug import normalize_slug
from .price_facets import retail_filter


router = APIRouter(tags=["catalog"])  # публичные ручки каталога


def _convert_category_path_to_api_format(category_path: str) -> str:
    """Преобразует путь категории из БД в формат API"""
    if not category_path:
        return None

    # Убираем начальный и конечный слеш и возвращаем как есть
    return category_path.strip("/")


def _generate_etag(data: list) -> str:
    """Генерирует ETag для списка данных"""
    content = json.dumps([get_tenant_id(), data], sort_keys=True, default=str)
    return hashlib.md5(content.encode()).hexdigest()


def _set_cache_headers(response: Response, etag: str, *, max_age: int = 60):
    """Устанавливает заголовки кеширования"""
    response.headers["Cache-Control"] = f"public, max-age={max_age}"
    response.headers["ETag"] = f'"{etag}"'


@router.get(
    "/catalog/products",
    summary="Public catalog products / Публичный каталог товаров",
    description=(
        "English: Catalog from DB (no auth). Filter by full-text query q over title. Includes min_price.\n\n"
        "Русский: Каталог из БД (без авторизации). Фильтр q по названию. Включает минимальную цену."
    ),
    response_model=list[ProductPublic],
)
def list_catalog_products(
    q: Optional[str] = Query(default=None),
    category: Optional[str] = Query(
        default=None,
        description="Фильтр по категории с поддержкой иерархии (apparel/men включает apparel/men/tops)",
    ),
    filters: Optional[str] = Query(
        default=None, description="JSON фильтры по атрибутам"
    ),
    ids: Optional[str] = Query(
        default=None, description="Фильтр по ID продуктов (через запятую)"
    ),
    price_min: Optional[str] = Query(
        default=None, description="Минимальная цена (в валюте каталога)"
    ),
    price_max: Optional[str] = Query(
        default=None, description="Максимальная цена (в валюте каталога)"
    ),
    sort: Optional[str] = Query(
        default="updated_desc",
        description="Сортировка: updated_desc, updated_asc, price_asc, price_desc, title_asc, title_desc",
    ),
    response: Response = None,
    limit: Annotated[int | None, Query(ge=1, le=101)] = None,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> list[ProductPublic]:
    if response is not None:
        response.headers.append("Vary", "X-Tenant-Id")
    price_min_value: Optional[float] = None
    price_max_value: Optional[float] = None

    if price_min is not None:
        try:
            price_min_value = float(price_min)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_price_min", "message": "price_min must be a number"},
            )
        if price_min_value < 0:
            price_min_value = None

    if price_max is not None:
        try:
            price_max_value = float(price_max)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_price_max", "message": "price_max must be a number"},
            )
        if price_max_value < 0:
            price_max_value = None
    with session_scope() as s:
        t_products, t_offers, t_prices, t_categories = reflected_tables(
            s, "products", "offers", "prices", "categories",
        )

        # Получаем продукты с информацией о категориях
        stmt = select(
            t_products,
            t_categories.c.title.label("category_title"),
            t_categories.c.path.label("category_path"),
        ).outerjoin(t_categories, t_products.c.category_id == t_categories.c.id).where(
            t_products.c.tenant_id == get_tenant_id()
        )

        offer_filter_conditions = []
        # Обрабатываем фильтры по атрибутам
        if filters:
            try:
                filters_data = json.loads(filters)
                if filters_data:
                    # Получаем офферы, которые соответствуют фильтрам
                    # Используем простой подход с JSONB оператором ->>
                    from sqlalchemy import or_

                    # Разделяем фильтры на фильтры продуктов и фильтры офферов
                    product_filter_conditions = []

                    for attr_name, attr_values in filters_data.items():
                        if isinstance(attr_values, list) and attr_values:
                            if attr_name == "price":
                                offer_filter_conditions.append(retail_filter(t_offers, t_prices, attr_values))
                            elif attr_name == "brand":
                                # Фильтр по бренду применяется к продуктам
                                brand_conditions = []
                                for brand_value in attr_values:
                                    # Проверяем slug в каноническом атрибуте
                                    brand_conditions.append(
                                        t_products.c.attributes.op("->")(attr_name).op(
                                            "->>"
                                        )(text("'value_slug'"))
                                        == brand_value
                                    )
                                if brand_conditions:
                                    product_filter_conditions.append(
                                        or_(*brand_conditions)
                                    )
                            else:
                                # Остальные фильтры применяются к офферам
                                attr_conditions = []
                                for attr_value in attr_values:
                                    # Проверяем slug в каноническом атрибуте
                                    attr_conditions.append(
                                        t_offers.c.attributes.op("->")(attr_name).op(
                                            "->>"
                                        )(text("'value_slug'"))
                                        == attr_value
                                    )
                                if attr_conditions:
                                    offer_filter_conditions.append(
                                        or_(*attr_conditions)
                                    )

                    # Применяем фильтры к продуктам
                    if product_filter_conditions:
                        stmt = stmt.where(*product_filter_conditions)

                    # Применяем фильтры к офферам
                    if offer_filter_conditions:
                        # Получаем product_id офферов, соответствующих фильтрам
                        offers_stmt = (
                            select(t_offers.c.product_id)
                            .distinct()
                            .where(*offer_filter_conditions)
                        )
                        product_ids = [
                            row[0] for row in s.execute(offers_stmt).fetchall()
                        ]

                        if product_ids:
                            stmt = stmt.where(t_products.c.id.in_(product_ids))
                        else:
                            # Если нет офферов, соответствующих фильтрам, возвращаем пустой результат
                            return []
            except (ValueError, TypeError):
                # Если фильтры некорректны, игнорируем их
                pass

        # Фильтрация по ID продуктов
        if ids:
            try:
                # Парсим список ID (через запятую)
                product_ids = [id.strip() for id in ids.split(",") if id.strip()]
                if product_ids:
                    stmt = stmt.where(t_products.c.id.in_(product_ids))
                else:
                    # Если список пустой, возвращаем пустой результат
                    return []
            except (ValueError, TypeError):
                # Если ID некорректны, игнорируем их
                pass

        # Фильтрация по категории (primary_category_path) с поддержкой иерархии
        if category:
            # Получаем продукты с указанным primary_category_path или его подкатегориями
            # Сначала получаем все продукты и их категории
            products_with_categories = s.execute(stmt).mappings().all()
            filtered_product_ids = []

            for product_row in products_with_categories:
                product_data = dict(product_row)
                category_path = product_data.get("category_path")

                if category_path:
                    # Преобразуем путь категории в формат API
                    api_category_path = _convert_category_path_to_api_format(
                        category_path
                    )

                    # Проверяем точное совпадение или принадлежность к подкатегории
                    if api_category_path == category or api_category_path.startswith(
                        category + "/"
                    ):
                        filtered_product_ids.append(product_data["id"])

            if filtered_product_ids:
                stmt = stmt.where(t_products.c.id.in_(filtered_product_ids))
            else:
                # Если нет продуктов с указанной категорией, возвращаем пустой результат
                return []

        if q and hasattr(t_products.c, "title"):
            stmt = stmt.where(t_products.c.title.ilike(f"%{q}%"))

        # Фильтрация по цене
        if price_min_value is not None or price_max_value is not None:
            # Получаем product_id продуктов, которые соответствуют фильтру по цене
            price_filter_stmt = (
                select(t_offers.c.product_id)
                .distinct()
                .join(t_prices, t_offers.c.id == t_prices.c.offer_id)
                .where(t_prices.c.price_type == "regular", *offer_filter_conditions)
            )

            if price_min_value is not None:
                price_filter_stmt = price_filter_stmt.where(
                    t_prices.c.amount >= price_min_value
                )
            if price_max_value is not None:
                price_filter_stmt = price_filter_stmt.where(
                    t_prices.c.amount <= price_max_value
                )

            # Получаем список product_id, которые соответствуют фильтру по цене
            price_filtered_product_ids = [
                row[0] for row in s.execute(price_filter_stmt).fetchall()
            ]

            if price_filtered_product_ids:
                stmt = stmt.where(t_products.c.id.in_(price_filtered_product_ids))
            else:
                # Если нет продуктов с указанной ценой, возвращаем пустой результат
                return []

        # Определяем сортировку
        order_clause = None
        if sort == "updated_desc":
            order_clause = t_products.c.updated_at.desc().nullslast()
        elif sort == "updated_asc":
            order_clause = t_products.c.updated_at.asc().nullslast()
        elif sort == "title_asc":
            order_clause = t_products.c.title.collate("C").asc().nullslast()
        elif sort == "title_desc":
            order_clause = t_products.c.title.collate("C").desc().nullslast()
        elif sort in ["price_asc", "price_desc"]:
            # Для сортировки по цене используем подзапрос для получения минимальной цены
            min_price_subquery = (
                select(
                    t_offers.c.product_id,
                    func.min(t_prices.c.amount).label("min_price"),
                )
                .select_from(
                    t_offers.join(t_prices, t_offers.c.id == t_prices.c.offer_id)
                )
                .where(t_prices.c.price_type == "regular")
                .group_by(t_offers.c.product_id)
                .subquery()
            )

            # Добавляем подзапрос к основному запросу
            stmt = stmt.outerjoin(
                min_price_subquery, t_products.c.id == min_price_subquery.c.product_id
            )

            if sort == "price_asc":
                order_clause = min_price_subquery.c.min_price.asc().nullslast()
            else:
                order_clause = min_price_subquery.c.min_price.desc().nullslast()
        else:
            # По умолчанию сортируем по дате обновления
            order_clause = t_products.c.updated_at.desc().nullslast()

        stmt = stmt.order_by(order_clause)
        if limit is not None:
            stmt = stmt.order_by(t_products.c.id).limit(limit).offset(offset)
        product_rows = s.execute(stmt).mappings().all()

        result = []
        for product_row in product_rows:
            product_data = dict(product_row)
            product_id = product_data["id"]

            # Получаем название категории и путь
            category_title = product_data.get("category_title")
            category_path = product_data.get("category_path")

            if category_title:
                product_data["category"] = category_title
                # Преобразуем путь категории в формат API
                product_data["primary_category_path"] = (
                    _convert_category_path_to_api_format(category_path)
                )
            else:
                product_data["category"] = None
                product_data["primary_category_path"] = None

            # Находим минимальную цену для продукта
            min_price_stmt = (
                select(func.min(t_prices.c.amount), t_prices.c.currency)
                .select_from(t_products)
                .join(t_offers, t_products.c.id == t_offers.c.product_id)
                .join(t_prices, t_offers.c.id == t_prices.c.offer_id)
                .where(t_products.c.id == product_id)
                .where(t_prices.c.price_type == "regular")
                .group_by(t_prices.c.currency)
                .order_by(func.min(t_prices.c.amount))
                .limit(1)
            )

            min_price_row = s.execute(min_price_stmt).first()
            min_price = None
            if min_price_row and min_price_row[0] is not None:
                min_price = Money(
                    amount=float(min_price_row[0]), currency=min_price_row[1] or "RUB"
                )

            primary_image_url = next(
                (url for url in catalog_media_urls(product_data.get("images")) if catalog_media_kind(url) == "image"), None,
            )

            # Обрабатываем атрибуты продукта
            attributes = product_data.get("attributes", {})
            if isinstance(attributes, str):
                # Если attributes - это строка (JSON), парсим её
                try:
                    attributes = json.loads(attributes) if attributes else {}
                except (ValueError, TypeError):
                    attributes = {}
            elif not isinstance(attributes, dict):
                attributes = {}

            # Преобразуем канонические атрибуты в простой формат
            processed_attributes = {}
            for key, value in attributes.items():
                if isinstance(value, dict) and "value_slug" in value:
                    # Канонический атрибут - используем slug
                    processed_attributes[key] = value["value_slug"]
                else:
                    # Простое значение - нормализуем в slug
                    processed_attributes[key] = normalize_slug(str(value))

            # Удаляем поля, которые не нужны в ProductPublic
            fields_to_remove = ["images", "attributes"]
            product_data_clean = {
                k: v for k, v in product_data.items() if k not in fields_to_remove
            }

            result.append(
                ProductPublic(
                    **product_data_clean,
                    min_price=min_price,
                    primary_image_url=primary_image_url,
                    attributes=processed_attributes,
                )
            )

        # Устанавливаем заголовки кеширования
        if response:
            etag = _generate_etag([item.model_dump() for item in result])
            _set_cache_headers(response, etag)

        return result


@router.get(
    "/catalog/products/{product_id}",
    summary="Получить детальную информацию о продукте",
    description=(
        "English: Get detailed product information for PDP (Product Detail Page). "
        "Includes all images, offers, and Markdown descriptions.\n\n"
        "Русский: Получить детальную информацию о продукте для страницы товара. "
        "Включает все изображения, офферы и описания в Markdown."
    ),
    response_model=ProductDetail,
)
def get_product_detail(
    product_id: str,
    response: Response = None,
) -> ProductDetail:
    """Получить детальную информацию о продукте"""
    if response is not None:
        response.headers.append("Vary", "X-Tenant-Id")

    with session_scope() as s:
        t_products, t_offers, t_prices, t_stocks, t_categories = reflected_tables(
            s, "products", "offers", "prices", "stocks", "categories",
        )

        # Получаем продукт с информацией о категории
        stmt = (
            select(
                t_products,
                t_categories.c.title.label("category_title"),
                t_categories.c.path.label("category_path"),
            )
            .select_from(
                t_products.outerjoin(
                    t_categories, t_products.c.category_id == t_categories.c.id
                )
            )
            .where(t_products.c.id == product_id, t_products.c.tenant_id == get_tenant_id())
        )

        product_row = s.execute(stmt).mappings().first()

        if not product_row:
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Product not found")

        product_data = dict(product_row)

        # Обрабатываем категорию
        category_title = product_data.get("category_title")
        category_path = product_data.get("category_path")

        # Преобразуем путь категории в формат API
        primary_category_path = None
        if category_path:
            # Убираем префикс "clothing/" и заменяем на "apparel/"
            if category_path.startswith("clothing/"):
                primary_category_path = category_path.replace(
                    "clothing/", "apparel/", 1
                )
            else:
                primary_category_path = category_path

        gallery = catalog_gallery_items(catalog_media_urls(product_data.get("images")), product_data.get("gallery_alts"))
        images = [item["url"] for item in gallery if item["kind"] == "image"]

        # Определяем primary_image_url (первое изображение)
        primary_image_url = images[0] if images else None

        attributes = catalog_attributes(product_data.get("attributes"))

        # Преобразуем канонические атрибуты в простой формат
        processed_attributes = {}
        for key, value in attributes.items():
            if isinstance(value, dict) and "value_slug" in value:
                # Канонический атрибут - используем slug
                processed_attributes[key] = value["value_slug"]
            else:
                # Простое значение - нормализуем в slug
                processed_attributes[key] = normalize_slug(str(value))

        # Получаем все офферы продукта
        offers_stmt = (
            select(
                t_offers,
                t_prices.c.amount.label("price_amount"),
                t_prices.c.currency.label("price_currency"),
                t_prices.c.updated_at.label("price_updated_at"),
                AgentStockRepository.available_quantity().label("stock_qty"),
            )
            .join_from(t_offers, t_products, t_offers.c.product_id == t_products.c.id)
            .outerjoin(t_prices, and_(
                t_offers.c.id == t_prices.c.offer_id,
                t_prices.c.price_type == "regular",
            ))
            .outerjoin(t_stocks, and_(
                t_stocks.c.offer_id == t_offers.c.id,
                t_stocks.c.warehouse_id == WAREHOUSE,
            ))
            .where(t_products.c.id == product_id, t_products.c.tenant_id == get_tenant_id())
        )

        offers_rows = s.execute(offers_stmt).mappings().all()

        offers = []
        for offer_row in offers_rows:
            offer_data = dict(offer_row)

            media = offer_media(offer_data)

            offer_attributes = catalog_attributes(offer_data.get("attributes"))

            # Преобразуем канонические атрибуты оффера
            processed_offer_attributes = {}
            for key, value in offer_attributes.items():
                if isinstance(value, dict) and "value_slug" in value:
                    processed_offer_attributes[key] = value["value_slug"]
                else:
                    processed_offer_attributes[key] = normalize_slug(str(value))

            # Создаем цену
            price_amount = offer_data.get("price_amount")
            price = None
            if price_amount is not None:
                price = Price(
                    offer_id=offer_data["id"],
                    price_type="regular",
                    amount=float(price_amount),
                    currency=offer_data["price_currency"],
                    updated_at=offer_data["price_updated_at"],
                )

            # Рендерим описание оффера
            description_md = offer_data.get("description_md")
            description_html = None
            if description_md:
                description_html = markdown_renderer.render_offer_description(
                    description_md
                )

            available_quantity = max(0.0, float(offer_data["stock_qty"] or 0))
            offers.append(
                OfferPublic(
                    id=offer_data["id"],
                    product_id=offer_data["product_id"],
                    sku=offer_data["sku"],
                    updated_at=offer_data.get("updated_at"),
                    price=price,
                    in_stock=available_quantity > 0,
                    available_quantity=available_quantity,
                    **media,
                    attributes=processed_offer_attributes,
                    specifications=catalog_specifications(offer_attributes),
                    description_md=description_md,
                    description_html=description_html,
                )
            )

        cheapest = min(
            (offer.price for offer in offers if offer.price is not None),
            key=lambda price: (price.amount, price.currency),
            default=None,
        )
        min_price = Money(amount=cheapest.amount, currency=cheapest.currency) if cheapest else None

        # Рендерим описание продукта
        description_md = product_data.get("description_md")
        description_html = None
        if description_md:
            description_html = markdown_renderer.render_product_description(
                description_md
            )

        detail = ProductDetail(
            id=product_data["id"],
            external_id=product_data.get("external_id"),
            title=product_data["title"],
            category=category_title,
            primary_category_path=primary_category_path,
            updated_at=product_data.get("updated_at"),
            min_price=min_price,
            primary_image_url=primary_image_url,
            images=images,
            gallery=gallery,
            attributes=processed_attributes,
            specifications=catalog_specifications(attributes),
            description_md=description_md,
            description_html=description_html,
            offers=offers,
        )
        if response is not None:
            _set_cache_headers(response, _generate_etag([detail.model_dump()]), max_age=0)
        return detail


@router.get(
    "/catalog/offers",
    summary="Public catalog offers / Публичный каталог предложений",
    description=(
        "English: Offers from DB (no auth). Filter by product_id. Includes price and main warehouse availability.\n\n"
        "Русский: Предложения из БД (без авторизации). Фильтр по product_id. Включает цену и наличие на основном складе."
    ),
    response_model=list[OfferPublic],
)
def list_catalog_offers(
    product_id: Optional[str] = Query(default=None), response: Response = None
) -> list[OfferPublic]:
    if response is not None:
        response.headers.append("Vary", "X-Tenant-Id")
    with session_scope() as s:
        t_offers, t_prices, t_stocks, t_products = reflected_tables(s, "offers", "prices", "stocks", "products")
        stmt = (
            select(*(column for column in t_offers.c if column.name not in ATTRIBUTE_STORAGE_COLUMNS),
                   t_prices.c.price_type, t_prices.c.amount, t_prices.c.currency,
                   t_prices.c.updated_at.label("price_updated_at"),
                   AgentStockRepository.available_quantity().label("stock_qty"))
            .join(t_products, t_offers.c.product_id == t_products.c.id)
            .outerjoin(t_prices, and_(
                t_offers.c.id == t_prices.c.offer_id,
                t_prices.c.price_type == "regular",
            ))
            .outerjoin(t_stocks, and_(
                t_stocks.c.offer_id == t_offers.c.id,
                t_stocks.c.warehouse_id == WAREHOUSE,
            ))
            .where(t_products.c.tenant_id == get_tenant_id())
        )

        if product_id:
            stmt = stmt.where(t_offers.c.product_id == product_id)

        rows = (
            s.execute(stmt.order_by(t_offers.c.updated_at.desc().nullslast()))
            .mappings()
            .all()
        )

        result = []
        for row in rows:
            offer_data = dict(row)

            # Формируем price если есть цена
            price = None
            if offer_data.get("amount") is not None:
                price = Price(
                    offer_id=offer_data["id"],
                    price_type=offer_data.get("price_type", "regular"),
                    amount=float(offer_data["amount"]),
                    currency=offer_data.get("currency", "RUB"),
                    updated_at=offer_data["price_updated_at"],
                )

            # Обрабатываем атрибуты
            attributes = catalog_attributes(offer_data.get("attributes"))

            media = offer_media(offer_data)

            # Удаляем поля цены и медиа из данных предложения
            fields_to_remove = [
                "price_updated_at",
                "price_type",
                "amount",
                "currency",
                "images",
                "videos",
                "attributes",
            ]
            for field in fields_to_remove:
                offer_data.pop(field, None)

            available_quantity = max(0.0, float(offer_data.pop("stock_qty") or 0))
            result.append(
                OfferPublic(
                    **offer_data,
                    attributes=attributes,
                    specifications=catalog_specifications(attributes),
                    price=price,
                    in_stock=available_quantity > 0,
                    available_quantity=available_quantity,
                    **media,
                )
            )

        # Устанавливаем заголовки кеширования
        if response:
            etag = _generate_etag([item.model_dump() for item in result])
            _set_cache_headers(response, etag, max_age=0)

        return result


def offer_media(offer):
    gallery = catalog_gallery_items(catalog_media_urls(offer.get("images")))
    videos = [item["url"] for item in gallery if item["kind"] == "video"]
    return {
        "gallery": gallery,
        "images": [item["url"] for item in gallery if item["kind"] == "image"],
        "videos": list(dict.fromkeys([*videos, *catalog_media_urls(offer.get("videos"))])),
    }
