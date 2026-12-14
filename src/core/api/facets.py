from __future__ import annotations

from typing import Optional
from fastapi import APIRouter, Query, HTTPException
from sqlalchemy import MetaData, Table, select, func, or_, text
import json

from ..db import session_scope
from ..mw.tenant import get_tenant_id
from ..models.product_types import FacetsResponse, FacetBucket
from ..utils.slug import (
    normalize_slug,
)
from .price_facets import RETAIL_RANGES, retail_filter, retail_slug


router = APIRouter(tags=["catalog"])


@router.get(
    "/catalog/facets",
    summary="Фасеты (бакеты значений) для текущей выборки каталога",
    description=(
        "Возвращает агрегаты для построения фильтров на витрине. "
        "Не содержит самих сущностей, только значения и счётчики. "
        "Поддерживает фильтрацию по категории, поиску и цене. "
        "Диапазоны filters.price берутся из прайса retail. Числовые price_min и price_max проверяют regular."
    ),
    response_model=FacetsResponse,
)
def list_facets(
    category: Optional[str] = Query(default=None, description="Фильтр по категории"),
    q: Optional[str] = Query(default=None, description="Поисковый запрос"),
    price_min: Optional[str] = Query(default=None, description="Минимальная цена"),
    price_max: Optional[str] = Query(default=None, description="Максимальная цена"),
    filters: Optional[str] = Query(default=None, description="JSON фильтры по атрибутам"),
) -> FacetsResponse:
    """Возвращает фасеты для фильтрации каталога"""
    md = MetaData()

    with session_scope() as s:
        t_products = Table("products", md, autoload_with=s.bind)
        t_offers = Table("offers", md, autoload_with=s.bind)
        t_prices = Table("prices", md, autoload_with=s.bind)
        t_categories = Table("categories", md, autoload_with=s.bind)
        t_attribute_definitions = Table(
            "attribute_definitions", md, autoload_with=s.bind
        )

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

        # Базовый запрос для получения оферов с фильтрацией
        base_query = (
            select(
                t_offers.c.id,
                t_offers.c.product_id,
                t_offers.c.sku,
                t_offers.c.attributes,
            )
            .select_from(t_offers)
            .join(t_products, t_offers.c.product_id == t_products.c.id)
            .outerjoin(t_categories, t_products.c.category_id == t_categories.c.id)
            .where(t_products.c.tenant_id == get_tenant_id())
        )

        # Добавляем join с ценами если нужна фильтрация по цене
        if price_min_value is not None or price_max_value is not None:
            # Numeric bounds refer to the regular price shown in the catalog.
            base_query = base_query.join(t_prices, t_offers.c.id == t_prices.c.offer_id).where(
                t_prices.c.price_type == "regular"
            )

        # Применяем фильтры
        if category:
            # Поддержка иерархических категорий
            if category.startswith("/") and category.endswith("/"):
                # Фильтр по пути категории (например: /clothing/mens-clothing/)
                # Пути в базе хранятся с ведущим /
                base_query = base_query.where(t_categories.c.path == category)
            else:
                # Фильтр по ID категории или code с поддержкой иерархии
                # Если категория не найдена по точному совпадению, ищем по пути
                base_query = base_query.where(
                    or_(
                        t_categories.c.id == category,
                        t_categories.c.code == category,
                        t_categories.c.path.like(f"/{category}/%"),  # Подкатегории
                        t_categories.c.path
                        == f"/{category}/",  # Точное совпадение пути
                    )
                )

        if q:
            base_query = base_query.where(t_products.c.title.ilike(f"%{q}%"))

        # Фильтрация по цене
        if price_min_value is not None or price_max_value is not None:
            if price_min_value is not None:
                base_query = base_query.where(t_prices.c.amount >= price_min_value)
            if price_max_value is not None:
                base_query = base_query.where(t_prices.c.amount <= price_max_value)

        # Фильтрация по атрибутам
        if filters:
            try:
                filters_data = json.loads(filters) if filters else {}
                if isinstance(filters_data, dict) and filters_data:
                    # Разделяем фильтры на фильтры продуктов и фильтры офферов
                    product_filter_conditions = []
                    offer_filter_conditions = []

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
                                        t_products.c.attributes.op("->")(
                                            attr_name
                                        ).op("->>")(text("'value_slug'"))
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
                                        t_offers.c.attributes.op("->")(
                                            attr_name
                                        ).op("->>")(text("'value_slug'"))
                                        == attr_value
                                    )
                                if attr_conditions:
                                    offer_filter_conditions.append(
                                        or_(*attr_conditions)
                                    )

                    # Применяем фильтры к продуктам
                    if product_filter_conditions:
                        base_query = base_query.where(*product_filter_conditions)

                    # Применяем фильтры к офферам
                    if offer_filter_conditions:
                        base_query = base_query.where(*offer_filter_conditions)
            except (ValueError, TypeError):
                # Если фильтры некорректны, игнорируем их
                pass

        # Получаем все оферы, соответствующие фильтрам
        offers_rows = s.execute(base_query).mappings().all()
        offer_ids = [row["id"] for row in offers_rows]

        if not offer_ids:
            return FacetsResponse(facets={}, total_offers=0)

        facets = {}

        # 1. Фасеты для атрибутов уровня product (бренд) из JSONB
        product_facetable_attrs_stmt = (
            select(t_attribute_definitions)
            .where(t_attribute_definitions.c.scope == "product")
            .where(t_attribute_definitions.c.facetable)
        )
        product_facetable_attrs_rows = (
            s.execute(product_facetable_attrs_stmt).mappings().all()
        )

        # Группируем атрибуты продуктов по коду
        product_attr_groups = {}
        for attr_row in product_facetable_attrs_rows:
            attr_code = attr_row["code"]
            if attr_code not in product_attr_groups:
                product_attr_groups[attr_code] = []
            product_attr_groups[attr_code].append(attr_row)

        for attr_code, attr_definitions in product_attr_groups.items():
            # Получаем уникальные значения атрибута из продуктов
            # Для фасетов брендов нужно применить все фильтры, включая фильтры офферов
            # Строим подзапрос с теми же фильтрами, что и основной запрос
            product_attr_facets_stmt = text("""
                SELECT 
                    jsonb_each_text.value as attr_value,
                    COUNT(DISTINCT products.id) as count
                FROM products,
                     LATERAL jsonb_each_text(attributes) as jsonb_each_text
                WHERE products.id IN (
                    SELECT DISTINCT offers.product_id 
                    FROM offers 
                    JOIN products p ON offers.product_id = p.id
                    LEFT JOIN categories ON p.category_id = categories.id
                    LEFT JOIN prices ON offers.id = prices.offer_id AND prices.price_type = 'regular'
                    WHERE p.tenant_id = :tenant_id
                      AND (:category IS NULL OR categories.path = :category OR categories.path LIKE :category_pattern)
                      AND (:q IS NULL OR p.title ILIKE :q_pattern)
                      AND (:price_min IS NULL OR prices.amount >= :price_min)
                      AND (:price_max IS NULL OR prices.amount <= :price_max)
                      AND (:offer_filters_applied = false OR offers.id = ANY(:offer_ids))
                )
                  AND attributes IS NOT NULL
                  AND jsonb_each_text.key = :attr_code
                  AND jsonb_each_text.value IS NOT NULL
                GROUP BY jsonb_each_text.value
                ORDER BY jsonb_each_text.value
            """)

            product_attr_facets_rows = (
                s.execute(
                    product_attr_facets_stmt,
                    {
                        "offer_ids": offer_ids,
                        "attr_code": attr_code,
                        "tenant_id": get_tenant_id(),
                        "category": category,
                        "category_pattern": f"{category}/%" if category else None,
                        "q": q,
                        "q_pattern": f"%{q}%" if q else None,
                        "price_min": price_min,
                        "price_max": price_max,
                        "offer_filters_applied": bool(filters),
                    },
                )
                .mappings()
                .all()
            )

            buckets = []
            for row in product_attr_facets_rows:
                attr_value = row["attr_value"]

                # Парсим JSONB значение атрибута
                try:
                    if isinstance(attr_value, str):
                        parsed_value = (
                            json.loads(attr_value)
                            if attr_value.startswith("{")
                            else attr_value
                        )
                    else:
                        parsed_value = attr_value

                    # Извлекаем slug и label_ru из канонического атрибута
                    if isinstance(parsed_value, dict) and "value_slug" in parsed_value:
                        value_slug = parsed_value["value_slug"]
                        value_label_ru = parsed_value["value_label_ru"]
                    else:
                        # Простое значение - нормализуем в slug
                        value_slug = normalize_slug(str(parsed_value))
                        value_label_ru = str(parsed_value)

                    buckets.append(
                        FacetBucket(
                            value_slug=value_slug,
                            value_label_ru=value_label_ru,
                            count=row["count"],
                        )
                    )
                except (ValueError, TypeError):
                    # Если не удалось распарсить, нормализуем как есть
                    buckets.append(
                        FacetBucket(
                            value_slug=normalize_slug(str(attr_value)),
                            value_label_ru=str(attr_value),
                            count=row["count"],
                        )
                    )

            if buckets:
                facets[attr_code] = buckets

        # 2. Фасеты для атрибутов уровня offer (цвет, размер) из JSONB
        # Используем одну агрегацию через jsonb_each_text для устранения N+1 запросов
        # и containment операторы для использования GIN индексов
        facetable_attrs_stmt = (
            select(t_attribute_definitions)
            .where(t_attribute_definitions.c.scope == "offer")
            .where(t_attribute_definitions.c.facetable)
        )
        facetable_attrs_rows = s.execute(facetable_attrs_stmt).mappings().all()

        # Группируем атрибуты по коду для объединения значений
        attr_groups = {}
        for attr_row in facetable_attrs_rows:
            attr_code = attr_row["code"]
            if attr_code not in attr_groups:
                attr_groups[attr_code] = []
            attr_groups[attr_code].append(attr_row)

        for attr_code, attr_definitions in attr_groups.items():
            # Объединяем все enum_values из всех определений атрибута
            all_enum_values = set()
            for attr_def in attr_definitions:
                enum_values = attr_def.get("enum_values")
                if isinstance(enum_values, str):
                    try:
                        enum_values = json.loads(enum_values) if enum_values else []
                    except (json.JSONDecodeError, TypeError):
                        enum_values = []
                else:
                    enum_values = enum_values or []

                all_enum_values.update(enum_values)

            if not all_enum_values:
                continue

            # Используем одну агрегацию через извлечение значений из JSONB
            # Это устраняет N+1 запросы и использует GIN индексы
            # Теперь attributes содержит канонические JSONB объекты
            # Используем jsonb_each_text для эффективного использования GIN индекса
            attr_facets_stmt = text("""
                SELECT 
                    jsonb_each_text.value as attr_value,
                    COUNT(DISTINCT offers.product_id) as count
                FROM offers,
                     LATERAL jsonb_each_text(attributes) as jsonb_each_text
                WHERE offers.id = ANY(:offer_ids)
                  AND attributes IS NOT NULL
                  AND jsonb_each_text.key = :attr_code
                  AND jsonb_each_text.value IS NOT NULL
                GROUP BY jsonb_each_text.value
                ORDER BY jsonb_each_text.value
            """)

            attr_facets_rows = (
                s.execute(
                    attr_facets_stmt,
                    {
                        "offer_ids": offer_ids,
                        "attr_code": attr_code,
                    },
                )
                .mappings()
                .all()
            )

            buckets = []
            for row in attr_facets_rows:
                attr_value = row["attr_value"]

                # Парсим JSONB значение атрибута
                try:
                    if isinstance(attr_value, str):
                        parsed_value = (
                            json.loads(attr_value)
                            if attr_value.startswith("{")
                            else attr_value
                        )
                    else:
                        parsed_value = attr_value

                    # Извлекаем slug и label_ru из канонического атрибута
                    if isinstance(parsed_value, dict) and "value_slug" in parsed_value:
                        value_slug = parsed_value["value_slug"]
                        value_label_ru = parsed_value["value_label_ru"]
                    else:
                        # Простое значение - нормализуем в slug
                        value_slug = normalize_slug(str(parsed_value))
                        value_label_ru = str(parsed_value)

                    buckets.append(
                        FacetBucket(
                            value_slug=value_slug,
                            value_label_ru=value_label_ru,
                            count=row["count"],
                        )
                    )
                except (ValueError, TypeError):
                    # Если не удалось распарсить, нормализуем как есть
                    buckets.append(
                        FacetBucket(
                            value_slug=normalize_slug(str(attr_value)),
                            value_label_ru=str(attr_value),
                            count=row["count"],
                        )
                    )

            if buckets:
                facets[attr_code] = buckets

        # 3. Фасет для категорий
        categories_stmt = (
            select(t_categories.c.title, func.count(t_offers.c.id).label("count"))
            .select_from(t_offers)
            .join(t_products, t_offers.c.product_id == t_products.c.id)
            .outerjoin(t_categories, t_products.c.category_id == t_categories.c.id)
            .where(t_offers.c.id == func.any_(offer_ids))
            .where(t_categories.c.title.isnot(None))
            .group_by(t_categories.c.title)
            .having(func.count(t_offers.c.id) > 0)
        )
        categories_rows = s.execute(categories_stmt).mappings().all()

        if categories_rows:
            category_buckets = []
            for row in categories_rows:
                category_title = row["title"]
                category_slug = normalize_slug(category_title) if category_title else ""
                category_buckets.append(
                    FacetBucket(
                        value_slug=category_slug,
                        value_label_ru=category_title or "",
                        count=row["count"],
                    )
                )
            facets["category"] = category_buckets

        # 4. Фасет для цен (диапазоны)
        slug = retail_slug(t_prices)
        counts = dict(s.execute(
            select(slug, func.count()).where(
                t_prices.c.offer_id == func.any_(offer_ids), t_prices.c.price_type == "retail",
            ).group_by(slug)
        ).all())
        price_buckets = [
            FacetBucket(value_slug=key, value_label_ru=f"Прайс retail · {label}", count=counts[key])
            for _, key, label in RETAIL_RANGES if key in counts
        ]

        if price_buckets:
            facets["price"] = price_buckets

        return FacetsResponse(facets=facets, total_offers=len(offer_ids))
