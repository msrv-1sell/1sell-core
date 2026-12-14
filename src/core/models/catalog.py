from __future__ import annotations

from datetime import datetime
from typing import Optional, List, Dict, Any, Literal
from pydantic import BaseModel, Field


class Money(BaseModel):
    """Денежная сумма с валютой"""

    amount: float = Field(description="Сумма")
    currency: str = Field(default="RUB", description="Валюта")


class Price(BaseModel):
    """Цена предложения"""

    offer_id: str = Field(description="ID предложения")
    price_type: str = Field(description="Тип цены (regular, sale, etc.)")
    amount: float = Field(description="Сумма")
    currency: str = Field(default="RUB", description="Валюта")
    updated_at: Optional[datetime] = Field(default=None, description="Обновлено")


class GalleryMedia(BaseModel):
    kind: Literal["image", "video"]
    url: str
    alt: str | None = Field(default=None, exclude_if=lambda value: value is None)


Specification = str | bool | int | float


class ProductDetail(BaseModel):
    """Детальная информация о продукте для PDP"""

    id: str = Field(description="ID продукта")
    external_id: Optional[str] = Field(default=None, description="Внешний ID")
    title: str = Field(description="Название")
    category: Optional[str] = Field(default=None, description="Категория")
    primary_category_path: Optional[str] = Field(
        default=None, description="Путь основной категории (apparel/men/...)"
    )
    updated_at: Optional[datetime] = Field(default=None, description="Обновлено")
    min_price: Optional[Money] = Field(default=None, description="Минимальная цена")
    primary_image_url: Optional[str] = Field(
        default=None, description="URL основного изображения"
    )
    images: List[str] = Field(
        default_factory=list, description="Список URL изображений продукта"
    )
    gallery: list[GalleryMedia] = Field(default_factory=list, description="Фото и видео товара в порядке витрины")
    attributes: Optional[Dict[str, Any]] = Field(
        default=None, description="Атрибуты продукта (бренд, материал и т.д.)"
    )
    specifications: dict[str, Specification | list[Specification]] = Field(
        default_factory=dict, description="Характеристики для отображения в карточке товара"
    )
    description_md: Optional[str] = Field(
        default=None, description="Описание продукта в Markdown"
    )
    description_html: Optional[str] = Field(
        default=None, description="Описание продукта в HTML"
    )
    offers: List[OfferPublic] = Field(
        default_factory=list, description="Список офферов продукта"
    )


class ProductPublic(BaseModel):
    """Публичная информация о продукте"""

    id: str = Field(description="ID продукта")
    external_id: Optional[str] = Field(default=None, description="Внешний ID")
    title: str = Field(description="Название")
    category: Optional[str] = Field(default=None, description="Категория")
    primary_category_path: Optional[str] = Field(
        default=None, description="Путь основной категории (apparel/men/...)"
    )
    updated_at: Optional[datetime] = Field(default=None, description="Обновлено")
    min_price: Optional[Money] = Field(default=None, description="Минимальная цена")
    primary_image_url: Optional[str] = Field(
        default=None, description="URL основного изображения"
    )
    attributes: Optional[Dict[str, Any]] = Field(
        default=None, description="Атрибуты продукта (бренд, материал и т.д.)"
    )


class OfferPublic(BaseModel):
    """Публичная информация о предложении"""

    id: str = Field(description="ID предложения")
    product_id: str = Field(description="ID продукта")
    sku: str = Field(description="SKU")
    updated_at: Optional[datetime] = Field(default=None, description="Обновлено")
    price: Optional[Price] = Field(default=None, description="Цена")
    in_stock: bool = Field(default=False, description="Есть остаток на основном складе")
    available_quantity: float = Field(
        default=0.0, ge=0, description="Доступное количество на основном складе"
    )
    images: List[str] = Field(
        default_factory=list, description="Список URL изображений варианта"
    )
    gallery: list[GalleryMedia] = Field(default_factory=list, description="Фото и видео варианта в порядке витрины")
    videos: List[str] = Field(
        default_factory=list, description="Список URL видео (YouTube/Vimeo)"
    )
    attributes: Optional[Dict[str, Any]] = Field(
        default=None, description="Атрибуты варианта (цвет, размер и т.д.)"
    )
    specifications: dict[str, Specification | list[Specification]] = Field(
        default_factory=dict, description="Характеристики варианта для отображения на витрине"
    )
    description_md: Optional[str] = Field(
        default=None, description="Описание оффера в Markdown"
    )
    description_html: Optional[str] = Field(
        default=None, description="Описание оффера в HTML"
    )
