from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import func
from sqlalchemy.exc import DataError, IntegrityError

from ..db import session_scope
from ..mw.tenant import get_tenant_id
from ..media_scope import validate_managed_media
from ..repositories.products_batch import ProductBatchRepository
from ..utils.slug import normalize_slug
from .validation_errors import public_batch_replay, public_validation_errors


class ProductModel(BaseModel):
    """Pydantic-модель для валидации отдельного Product согласно контракту.

    Разрешаем дополнительные поля, чтобы не падать на неизвестных атрибутах.
    """

    external_id: str
    title: str

    # Опциональные поля контракта; делаем их необязательными для простоты
    id: Optional[str] = None
    description: Optional[str] = None
    brand: Optional[str] = None
    category: Optional[str] = None
    images: Optional[List[str]] = None
    attributes: Optional[Dict[str, Any]] = None
    updated_at: Optional[str] = None

    model_config = ConfigDict(extra="allow")


class BatchError(BaseModel):
    index: int
    code: str
    message: str
    details: Optional[Dict[str, Any]] = None


class BatchResult(BaseModel):
    succeeded: int
    failed: int
    errors: Optional[List[BatchError]] = None


router = APIRouter(tags=["products"], dependencies=[])


def _product_values(product: ProductModel) -> dict[str, Any]:
    validate_managed_media(product.images, get_tenant_id())
    values = product.model_dump(include={"title", "category", "images", "attributes"}, exclude_unset=True)
    if "description" in product.model_fields_set:
        values["description_md"] = product.description
    if product.brand is not None:
        attributes = dict(product.attributes or {})
        attributes.setdefault("brand", {"value": product.brand, "value_slug": normalize_slug(product.brand)})
        values["attributes"] = attributes
    values["updated_at"] = func.clock_timestamp()
    return values


def _hash_body(items: List[Dict[str, Any]]) -> str:
    # Стабильный хэш по нормализованному JSON
    normalized = json.dumps(items, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


@router.post(
    "/products:batch",
    summary="Batch upsert products / Пакетный апдейт продуктов",
    description=(
        "English: Validates and upserts a list of products by external_id. Supports idempotency via Idempotency-Key header.\n\n"
        "Русский: Валидирует и выполняет upsert списка продуктов по external_id. Поддерживает идемпотентность через заголовок Idempotency-Key."
    ),
    responses={
        200: {
            "description": "Batch result",
            "content": {"application/json": {"examples": {"ok": {"value": {"succeeded": 1, "failed": 0}}}}},
        },
        409: {"description": "Idempotency conflict"},
        422: {"description": "Validation error"},
    },
)
def products_batch(
    items: List[Dict[str, Any]],
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    succeeded = 0
    errors: List[BatchError] = []
    tenant_id = get_tenant_id()
    with session_scope(tenant_id=tenant_id) as session:
        repository = ProductBatchRepository(session, tenant_id)
        repository.lock()
        if idempotency_key:
            body_hash = _hash_body(items)
            replay = repository.get_replay(idempotency_key)
            if replay is not None:
                if replay.body_hash != body_hash:
                    raise HTTPException(status_code=409, detail="Idempotency key conflict: different request body")
                return public_batch_replay(json.loads(bytes(replay.content)), ProductModel)

        for idx, raw in enumerate(items):
            try:
                product = ProductModel.model_validate(raw)
                with session.begin_nested():
                    repository.upsert(product.external_id, product.id, _product_values(product))
            except ValidationError as exc:
                errors.append(BatchError(
                    index=idx,
                    code="validation_error",
                    message="Invalid product",
                    details={"errors": public_validation_errors(exc.errors(), ProductModel)},
                ))
            except (DataError, IntegrityError, ValueError):
                errors.append(BatchError(
                    index=idx,
                    code="validation_error",
                    message="Product values cannot be stored",
                ))
            else:
                succeeded += 1

        result = BatchResult(succeeded=succeeded, failed=len(errors), errors=errors or None)
        response = result.model_dump_json()
        if idempotency_key:
            repository.save_replay(idempotency_key, body_hash, response.encode())
        return json.loads(response)


app_router = router
