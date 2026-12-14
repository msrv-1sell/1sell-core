"""Универсальный медиа клиент"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional, Dict, Any
from pathlib import Path

from .media_config import media_config
from .media_scope import media_prefix, media_public_url, owns_media_key
from .mw.tenant import get_tenant_id, integration_access_mode
from .s3_client import get_s3_client, S3MediaClient
from .local_client import get_local_client, LocalMediaClient


class MediaClient:
    """Универсальный клиент для работы с медиа"""
    
    def __init__(self):
        self.config = media_config
        self._s3_client: Optional[S3MediaClient] = None
        self._local_client: Optional[LocalMediaClient] = None
        
        # Инициализируем соответствующий клиент
        if self.config.is_s3_backend():
            self._s3_client = get_s3_client()
        elif self.config.is_local_backend():
            self._local_client = get_local_client()
        else:
            raise ValueError(f"Неподдерживаемый бэкенд: {self.config.backend}")
    
    def generate_presigned_upload_url(
        self, 
        filename: str,
        content_type: Optional[str] = None,
        ttl_minutes: Optional[int] = None
    ) -> Dict[str, Any]:
        """Генерирует presigned URL для загрузки файла"""
        # Генерируем уникальный ключ для файла
        object_key = self._generate_object_key(filename)
        
        if self._s3_client:
            result = self._s3_client.generate_presigned_upload_url(
                object_key, content_type, ttl_minutes
            )
        elif self._local_client:
            result = self._local_client.generate_presigned_upload_url(
                object_key, content_type, ttl_minutes
            )
        else:
            raise RuntimeError("Медиа клиент не инициализирован")
    
        result["public_url"] = self.get_public_url(object_key)
        return result

    def write_object(self, object_key: str, data: bytes, content_type: str, *, tenant_id: str) -> None:
        if not owns_media_key(object_key, tenant_id):
            raise ValueError("Media does not belong to the store")
        if self._local_client:
            self._local_client.write_object(object_key, data)
        elif not self._s3_client or self._s3_client.upload_object(object_key, data, content_type) is None:
            raise OSError("Media storage write failed")

    def read_object(self, object_key: str, max_bytes: int, *, tenant_id: str) -> bytes:
        if not owns_media_key(object_key, tenant_id):
            raise ValueError("Media does not belong to the store")
        client = self._local_client or self._s3_client
        if client is None:
            raise OSError("Media storage unavailable")
        return client.read_object(object_key, max_bytes)

    def delete_object(self, object_key: str) -> bool:
        """Удаляет объект"""
        if not owns_media_key(object_key, get_tenant_id()):
            return False
        if self._s3_client:
            return self._s3_client.delete_object(object_key)
        elif self._local_client:
            return self._local_client.delete_object(object_key)
        else:
            raise RuntimeError("Медиа клиент не инициализирован")
    
    def object_exists(self, object_key: str, *, tenant_id: str | None = None) -> bool:
        """Проверяет существование объекта"""
        if not owns_media_key(object_key, tenant_id or get_tenant_id()):
            return False
        if self._s3_client:
            return self._s3_client.object_exists(object_key)
        elif self._local_client:
            return self._local_client.object_exists(object_key)
        else:
            raise RuntimeError("Медиа клиент не инициализирован")
    
    def get_object_metadata(self, object_key: str) -> Optional[Dict[str, Any]]:
        """Получает метаданные объекта"""
        if not owns_media_key(object_key, get_tenant_id()):
            return None
        if self._s3_client:
            return self._s3_client.get_object_metadata(object_key)
        elif self._local_client:
            return self._local_client.get_object_metadata(object_key)
        else:
            raise RuntimeError("Медиа клиент не инициализирован")
    
    def get_public_url(self, object_key: str) -> str:
        """Получает публичный URL для объекта"""
        return media_public_url(object_key, get_tenant_id())
    
    def _generate_object_key(self, filename: str) -> str:
        """Генерирует уникальный ключ для файла"""
        # Извлекаем расширение
        path = Path(filename)
        extension = path.suffix.lower()
        
        # Генерируем уникальный ID
        unique_id = uuid.uuid4().hex
        
        # Создаем структуру папок по дате
        now = datetime.now()
        date_path = now.strftime("%Y/%m/%d")
        
        # Формируем ключ: media/YYYY/MM/DD/unique_id.ext
        object_key = f"media/{date_path}/{unique_id}{extension}"
        
        if integration_access_mode() == "saas":
            return media_prefix(get_tenant_id()) + object_key
        return object_key
    
    def validate_file(self, filename: str, content_type: Optional[str] = None) -> Dict[str, Any]:
        """Валидирует файл перед загрузкой"""
        errors = []
        
        # Проверяем расширение
        path = Path(filename)
        extension = path.suffix.lower()
        if extension not in self.config.allowed_extensions:
            errors.append(f"Неподдерживаемое расширение: {extension}")
        
        # Проверяем имя файла
        if not filename or len(filename) > 255:
            errors.append("Некорректное имя файла")
        
        # Проверяем наличие запрещенных символов
        forbidden_chars = ['<', '>', ':', '"', '|', '?', '*', '\\', '/']
        if any(char in filename for char in forbidden_chars):
            errors.append("Имя файла содержит запрещенные символы")
        
        return {
            'valid': len(errors) == 0,
            'errors': errors,
            'extension': extension,
            'content_type': content_type
        }


# Глобальный экземпляр медиа клиента
def get_media_client() -> MediaClient:
    """Получает глобальный экземпляр медиа клиента"""
    return MediaClient()
