"""Cleanup tasks for Celery"""
from __future__ import annotations

import os
import json
from pathlib import Path
from datetime import datetime, timezone
from sqlalchemy import MetaData, Table, delete, text

from ..celery_app import celery_app
from ..db import session_scope
from ..media_client import get_media_client
from ..media_config import media_config
from ..media_scope import lock_media_store, media_prefix, owns_media_key, retained_media_key
from ..mw.tenant import integration_access_mode, tenant_var
from ..repositories.tenants import maintenance_tenants
from ..services.ttl_cleanup import cleanup_carts_once


@celery_app.task(name="src.core.tasks.cleanup.cleanup_old_carts")
def cleanup_old_carts() -> dict:
    """
    Удаляет старые корзины, которые не обновлялись больше TTL_DAYS дней.
    Возвращает количество удалённых записей.
    """
    ttl_days = int(os.getenv("CART_TTL_DAYS", "30"))
    
    try:
        deleted_count = 0
        for tenant_id in maintenance_tenants():
            with session_scope(tenant_id=tenant_id) as session:
                deleted_count += cleanup_carts_once(session, ttl_days)
        return {"status": "success", "deleted_count": deleted_count, "ttl_days": ttl_days}
    except Exception as e:
        return {
            "status": "error",
            "error": str(e),
        }


@celery_app.task(name="src.core.tasks.cleanup.cleanup_expired_coupons")
def cleanup_expired_coupons() -> dict:
    """
    Деактивирует истекшие купоны (где valid_until < now).
    Возвращает количество деактивированных купонов.
    """
    try:
        deactivated_count = 0
        now = datetime.now(timezone.utc)
        for tenant_id in maintenance_tenants():
            with session_scope(tenant_id=tenant_id) as session:
                coupons = Table("coupons", MetaData(), autoload_with=session.connection())
                result = session.execute(
                    coupons.update()
                    .where(
                        coupons.c.tenant_id == text("current_setting('app.tenant_id')"),
                        coupons.c.valid_until < now,
                        coupons.c.active.is_(True),
                    )
                    .values(active=False, updated_at=now)
                )
                deactivated_count += result.rowcount or 0
        return {"status": "success", "deactivated_count": deactivated_count}
    except Exception as e:
        return {
            "status": "error",
            "error": str(e),
        }


@celery_app.task(name="src.core.tasks.cleanup.cleanup_idempotency_keys")
def cleanup_idempotency_keys() -> dict:
    """
    Удаляет истекшие ключи идемпотентности.
    Возвращает количество удалённых записей.
    """
    try:
        deleted_count = 0
        now = datetime.now(timezone.utc)
        for tenant_id in maintenance_tenants():
            with session_scope(tenant_id=tenant_id) as session:
                for name in ("idempotency", "idempotency_keys"):
                    table = Table(name, MetaData(), autoload_with=session.connection())
                    deleted_count += session.execute(
                        delete(table).where(
                            table.c.tenant_id == text("current_setting('app.tenant_id')"),
                            table.c.expires_at < now,
                        )
                    ).rowcount or 0
        return {"status": "success", "deleted_count": deleted_count}
    except Exception as e:
        return {
            "status": "error",
            "error": str(e),
        }


@celery_app.task(name="src.core.tasks.cleanup.cleanup_old_cart_items")
def cleanup_old_cart_items() -> dict:
    """
    Удаляет позиции корзин, которые связаны с несуществующими корзинами.
    Это вспомогательная задача для очистки orphaned записей.
    """
    try:
        with session_scope() as s:
            result = s.execute(
                text("""
                    DELETE FROM cart_items 
                    WHERE tenant_id = current_setting('app.tenant_id', true)
                      AND cart_id NOT IN (SELECT id FROM carts)
                """)
            )
            deleted_count = result.rowcount or 0
            
            return {
                "status": "success",
                "deleted_count": deleted_count,
            }
    except Exception as e:
        return {
            "status": "error",
            "error": str(e),
        }



@celery_app.task(name="src.core.tasks.cleanup.cleanup_orphaned_media")
def cleanup_orphaned_media() -> dict:
    """
    Удаляет осиротевшие медиа объекты из хранилища.
    Осиротевшие объекты - это файлы, которые не привязаны ни к одному продукту или предложению.
    """
    deleted_count = 0
    errors = []
    fatal_errors = []
    if media_config.is_local_backend():
        root = Path(media_config.local_path)
        saas = integration_access_mode() == "saas"
        for tenant_id in maintenance_tenants():
            scope = tenant_var.set(tenant_id or "default")
            try:
                references = set()
                with session_scope(tenant_id=tenant_id) as session:
                    lock_media_store(session, tenant_id)
                    offer_fields = set(session.execute(text("""
                        SELECT attname FROM pg_catalog.pg_attribute
                        WHERE attrelid = to_regclass('offers')
                          AND attnum > 0 AND NOT attisdropped
                          AND attname IN ('images', 'videos')
                    """)).scalars())
                    columns = [("products", "images")]
                    columns.extend(("offers", field) for field in ("images", "videos") if field in offer_fields)
                    for table, field in columns:
                        rows = session.execute(text(f"SELECT {field} FROM {table} WHERE {field} IS NOT NULL")).fetchall()
                        for (media,) in rows:
                            try:
                                items = json.loads(media) if isinstance(media, str) else media
                            except json.JSONDecodeError:
                                if saas:
                                    raise
                                continue
                            if isinstance(items, list):
                                references.update(
                                    retained_media_key(url, tenant_id) for url in items if isinstance(url, str)
                                )

                    appearance_images = session.execute(text("""
                        WITH settings AS (
                            SELECT draft AS data FROM storefront_appearance WHERE tenant_id = :tenant
                            UNION ALL
                            SELECT settings AS data FROM storefront_appearance_publications WHERE tenant_id = :tenant
                        )
                        SELECT data ->> 'logo_url' FROM settings UNION SELECT data ->> 'cover_url' FROM settings
                    """), {"tenant": tenant_id or "default"}).scalars()
                    references.update(retained_media_key(url, tenant_id) for url in appearance_images if url)

                    media_client = get_media_client()
                    prefix = root / media_prefix(tenant_id) if saas else root
                    for path in prefix.rglob("*"):
                        key = path.relative_to(root).as_posix()
                        if path.is_file() and key not in references and owns_media_key(key, tenant_id or "default"):
                            try:
                                deleted_count += int(media_client.delete_object(key))
                            except Exception as exc:
                                errors.append(f"Failed to delete {key}: {exc}")
            except Exception as exc:
                fatal_errors.append(str(exc))
            finally:
                tenant_var.reset(scope)
    result = {
        "status": "error" if fatal_errors else "success",
        "deleted_count": deleted_count,
        "errors": fatal_errors + errors,
        "backend": media_config.backend.value,
    }
    if fatal_errors:
        result["error"] = fatal_errors[0]
    return result
