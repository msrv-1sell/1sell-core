from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Header
from pydantic import BaseModel, ConfigDict, FiniteFloat

from ..repositories.offer_batch import OfferBatchRepository
from .offer_batch_common import persist_batch


class StockModel(BaseModel):
    warehouse_id: str
    offer_id: str
    qty: FiniteFloat

    updated_at: Optional[str] = None

    model_config = ConfigDict(extra="allow")


router = APIRouter(tags=["stocks"])


@router.post(
    "/stocks:batch",
    summary="Batch upsert stocks / Пакетный апдейт остатков",
    description=(
        "English: Upserts stock quantities by (warehouse_id, offer_id). Idempotent via Idempotency-Key.\n\n"
        "Русский: Выполняет upsert остатков по (warehouse_id, offer_id). Идемпотентность через Idempotency-Key."
    ),
    responses={200: {"description": "Batch result"}, 409: {"description": "Conflict"}, 422: {"description": "Validation error"}},
)
def stocks_batch(
    items: List[Dict[str, Any]],
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    return persist_batch(
        items, idempotency_key, StockModel, "stock", OfferBatchRepository.upsert_stock,
        prepare=OfferBatchRepository.prepare_stock_updates,
    )
