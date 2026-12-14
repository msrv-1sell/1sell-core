"""API для работы с медиа"""
from __future__ import annotations

from typing import Optional
from fastapi import APIRouter, HTTPException, Header
from pydantic import BaseModel, Field

from ..media_client import get_media_client


router = APIRouter(prefix="/admin/media", tags=["admin", "media"])


class UploadUrlRequest(BaseModel):
    """Запрос на получение presigned URL для загрузки"""
    filename: str = Field(..., min_length=1, max_length=255, description="Имя файла")
    content_type: Optional[str] = Field(None, description="MIME тип файла")


class UploadUrlResponse(BaseModel):
    """Ответ с presigned URL для загрузки"""
    upload_url: str = Field(..., description="URL для загрузки файла")
    public_url: str = Field(..., description="Публичный URL файла")
    object_key: str = Field(..., description="Ключ объекта в хранилище")
    expires_in: int = Field(..., description="Время жизни URL в секундах")
    content_type: Optional[str] = Field(None, description="MIME тип файла")


class MediaInfoResponse(BaseModel):
    """Информация о медиа файле"""
    object_key: str = Field(..., description="Ключ объекта")
    public_url: str = Field(..., description="Публичный URL")
    size: Optional[int] = Field(None, description="Размер файла в байтах")
    content_type: Optional[str] = Field(None, description="MIME тип")
    last_modified: Optional[str] = Field(None, description="Дата последнего изменения")


@router.post(
    "/upload-url",
    summary="Получить presigned URL для загрузки файла",
    description=(
        "English: Generates presigned URL for file upload with TTL.\n\n"
        "Русский: Генерирует presigned URL для загрузки файла с TTL."
    ),
    response_model=UploadUrlResponse,
    responses={
        200: {"description": "Presigned URL generated", "model": UploadUrlResponse},
        400: {"description": "Invalid request"},
        422: {"description": "Validation error"},
        500: {"description": "Media service error"},
    },
)
def get_upload_url(
    request: UploadUrlRequest,
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
    x_request_id: Optional[str] = Header(default=None, alias="X-Request-Id"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> UploadUrlResponse:
    """Генерирует presigned URL для загрузки файла"""
    try:
        media_client = get_media_client()
        
        # Валидируем файл
        validation = media_client.validate_file(request.filename, request.content_type)
        if not validation['valid']:
            raise HTTPException(
                status_code=422, 
                detail={
                    "code": "invalid_file", 
                    "message": "Некорректный файл",
                }
            )
        
        # Генерируем presigned URL
        upload_data = media_client.generate_presigned_upload_url(
            request.filename, 
            request.content_type
        )
        
        return UploadUrlResponse(
            upload_url=upload_data['upload_url'],
            public_url=upload_data['public_url'],
            object_key=upload_data['object_key'],
            expires_in=upload_data['expires_in'],
            content_type=upload_data.get('content_type')
        )
        
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "media_service_error",
                "message": "Ошибка медиа сервиса",
            }
        ) from None


@router.get(
    "/info/{object_key:path}",
    summary="Получить информацию о медиа файле",
    description=(
        "English: Returns metadata for media file.\n\n"
        "Русский: Возвращает метаданные медиа файла."
    ),
    response_model=MediaInfoResponse,
    responses={
        200: {"description": "Media info returned", "model": MediaInfoResponse},
        404: {"description": "Media file not found"},
        500: {"description": "Media service error"},
    },
)
def get_media_info(
    object_key: str,
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
    x_request_id: Optional[str] = Header(default=None, alias="X-Request-Id"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> MediaInfoResponse:
    """Получает информацию о медиа файле"""
    try:
        media_client = get_media_client()
        
        # Проверяем существование файла
        if not media_client.object_exists(object_key):
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "media_not_found",
                    "message": "Медиа файл не найден"
                }
            )
        
        # Получаем метаданные
        metadata = media_client.get_object_metadata(object_key)
        public_url = media_client.get_public_url(object_key)
        
        return MediaInfoResponse(
            object_key=object_key,
            public_url=public_url,
            size=metadata.get('size') if metadata else None,
            content_type=metadata.get('content_type') if metadata else None,
            last_modified=metadata.get('last_modified').isoformat() if metadata and metadata.get('last_modified') else None
        )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "media_service_error",
                "message": f"Ошибка медиа сервиса: {str(e)}"
            }
        )


@router.delete(
    "/{object_key:path}",
    summary="Удалить медиа файл",
    description=(
        "English: Deletes media file from storage.\n\n"
        "Русский: Удаляет медиа файл из хранилища."
    ),
    responses={
        204: {"description": "Media file deleted"},
        404: {"description": "Media file not found"},
        500: {"description": "Media service error"},
    },
)
def delete_media(
    object_key: str,
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
    x_request_id: Optional[str] = Header(default=None, alias="X-Request-Id"),
    x_trace_id: Optional[str] = Header(default=None, alias="X-Trace-Id"),
) -> None:
    """Удаляет медиа файл"""
    try:
        media_client = get_media_client()
        
        # Проверяем существование файла
        if not media_client.object_exists(object_key):
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "media_not_found",
                    "message": "Медиа файл не найден"
                }
            )
        
        # Удаляем файл
        success = media_client.delete_object(object_key)
        if not success:
            raise HTTPException(
                status_code=500,
                detail={
                    "code": "delete_failed",
                    "message": "Не удалось удалить файл"
                }
            )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "media_service_error",
                "message": f"Ошибка медиа сервиса: {str(e)}"
            }
        )
