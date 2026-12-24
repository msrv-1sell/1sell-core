import hashlib
import json
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import DataError, IntegrityError

from ..db import session_scope
from ..mw.tenant import get_tenant_id
from ..repositories.offer_batch import OfferBatchRepository
from ..services.hosting import HostingSkuLimitReached
from ..services.unf_stock_reconciliation import StockReconciliationError
from .validation_errors import public_batch_replay, public_validation_errors


class BatchError(BaseModel):
    index: int
    code: str
    message: str
    details: dict[str, Any] | None = None


class BatchResult(BaseModel):
    succeeded: int
    failed: int
    errors: list[BatchError] | None = None


def persist_batch(items, idempotency_key, model, item_name, write, *, prepare=None):
    operation = f"{item_name}s:batch"
    tenant_id = get_tenant_id()
    with session_scope(tenant_id=tenant_id) as session:
        repository = OfferBatchRepository(session, tenant_id, operation)
        repository.lock()
        if idempotency_key:
            normalized = json.dumps(items, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            body_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
            replay = repository.get_replay(idempotency_key)
            if replay is not None:
                if replay.body_hash != body_hash:
                    raise HTTPException(status_code=409, detail="Idempotency key conflict: different request body")
                return public_batch_replay(json.loads(bytes(replay.content)), model)

        if prepare is not None:
            prepare(repository, items)
        errors = []
        for index, raw in enumerate(items):
            try:
                item = model.model_validate(raw)
                with session.begin_nested():
                    write(repository, item)
            except ValidationError as exc:
                errors.append(BatchError(
                    index=index, code="validation_error", message=f"Invalid {item_name}",
                    details={"errors": public_validation_errors(exc.errors(), model)},
                ))
            except HostingSkuLimitReached:
                errors.append(BatchError(
                    index=index, code="hosting_sku_limit_reached", message="Hosting SKU limit reached",
                ))
            except StockReconciliationError as error:
                errors.append(BatchError(index=index, code=str(error), message="UNF stock reconciliation required"))
            except (DataError, IntegrityError, ValueError):
                errors.append(BatchError(
                    index=index, code="validation_error", message=f"Invalid {item_name}",
                ))

        result = BatchResult(succeeded=len(items) - len(errors), failed=len(errors), errors=errors or None)
        response = result.model_dump_json()
        if idempotency_key:
            repository.save_replay(idempotency_key, body_hash, response.encode())
        return json.loads(response)
