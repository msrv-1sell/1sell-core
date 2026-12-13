"""Статический endpoint для медиа файлов"""
from __future__ import annotations

from pathlib import Path
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response

from ..catalog_media import catalog_media_kind
from ..media_config import media_config
from ..media_scope import owns_media_key
from ..mw.tenant import get_tenant_id, integration_access_mode
from ..s3_client import get_s3_client


router = APIRouter(prefix="/media", tags=["media"])


@router.get(
    "/{file_path:path}",
    response_model=None,
    summary="Получить медиа файл",
    description=(
        "English: Serves media files in local mode.\n\n"
        "Русский: Отдает медиа файлы в локальном режиме."
    ),
    responses={
        200: {"description": "Media file"},
        404: {"description": "File not found"},
    },
)
def get_media_file(
    file_path: str,
    request: Request,
) -> Response:
    """Отдает медиа файл в локальном режиме"""
    if integration_access_mode() == "saas":
        if not owns_media_key(file_path, get_tenant_id()):
            raise HTTPException(404, detail="media_not_found")
        if media_config.is_s3_backend():
            client = get_s3_client()
            if client is None or not client.object_exists(file_path):
                raise HTTPException(404, detail="media_not_found")
            return RedirectResponse(
                client.s3_client.generate_presigned_url(
                    "get_object", Params={"Bucket": client.bucket, "Key": file_path}, ExpiresIn=60,
                ),
                headers={"Cache-Control": "private, no-store"},
            )

    # Проверяем, что используется локальный режим
    if not media_config.is_local_backend():
        raise HTTPException(
            status_code=404,
            detail={
                "code": "media_not_found",
                "message": "Медиа файлы недоступны в S3 режиме"
            }
        )
    
    # Безопасность: проверяем путь
    if ".." in file_path or file_path.startswith("/"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_path",
                "message": "Некорректный путь к файлу"
            }
        )
    
    # Формируем полный путь к файлу
    full_path = Path(media_config.local_path) / file_path
    
    # Проверяем существование файла
    if not full_path.exists() or not full_path.is_file():
        raise HTTPException(
            status_code=404,
            detail={
                "code": "media_not_found",
                "message": "Медиа файл не найден"
            }
        )
    
    # Проверяем, что файл находится в разрешенной директории
    try:
        full_path.resolve().relative_to(Path(media_config.local_path).resolve())
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_path",
                "message": "Файл находится вне разрешенной директории"
            }
        )
    
    # Определяем MIME тип
    import mimetypes
    content_type, _ = mimetypes.guess_type(str(full_path))
    if not content_type:
        content_type = "image/webp" if full_path.suffix.lower() == ".webp" else "application/octet-stream"
    
    video = catalog_media_kind(file_path) == "video"
    return FileResponse(
        path=str(full_path),
        media_type=content_type,
        filename=Path(file_path).name,
        content_disposition_type="inline" if video else "attachment",
        headers={"X-Content-Type-Options": "nosniff"} if video else None,
    )
