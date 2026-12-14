"""Локальный клиент для медиа"""
from __future__ import annotations

import mimetypes
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Optional, Dict, Any
from urllib.parse import urljoin

from .media_config import media_config


class LocalMediaClient:
    """Клиент для локального хранения медиа"""
    
    def __init__(self):
        if not media_config.is_local_backend():
            raise ValueError("LocalMediaClient может использоваться только с MEDIA_BACKEND=local")
        
        self.base_path = Path(media_config.local_path)
        self.base_url = media_config.base_url
        
        # Создаем директорию, если она не существует
        self.base_path.mkdir(parents=True, exist_ok=True)
    
    def generate_presigned_upload_url(
        self, 
        object_key: str, 
        content_type: Optional[str] = None,
        ttl_minutes: Optional[int] = None
    ) -> Dict[str, Any]:
        """Генерирует URL для загрузки файла (в локальном режиме это просто публичный URL)"""
        if ttl_minutes is None:
            ttl_minutes = media_config.presigned_ttl_minutes
        
        # В локальном режиме "presigned URL" - это просто путь к файлу
        file_path = self.base_path / object_key
        
        # Генерируем публичный URL
        public_url = urljoin(self.base_url.rstrip('/') + '/', object_key)
        
        return {
            'upload_url': public_url,  # В локальном режиме используем тот же URL
            'public_url': public_url,
            'object_key': object_key,
            'expires_in': ttl_minutes * 60,
            'content_type': content_type,
            'file_path': str(file_path)
        }
    
    def delete_object(self, object_key: str) -> bool:
        """Удаляет файл"""
        try:
            file_path = self.base_path / object_key
            if file_path.exists():
                file_path.unlink()
                return True
            return False
        except Exception as e:
            print(f"Ошибка удаления файла {object_key}: {e}")
            return False

    def write_object(self, object_key: str, data: bytes) -> None:
        path = self.base_path / object_key
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(data)
            temporary_path.replace(path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
    
    def object_exists(self, object_key: str) -> bool:
        """Проверяет существование файла"""
        file_path = self.base_path / object_key
        return file_path.exists()
    
    def read_object(self, object_key: str, max_bytes: int) -> bytes:
        path = (self.base_path / object_key).resolve()
        with path.open("rb") as file:
            data = file.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("Media object exceeds the read limit")
        return data

    def get_object_metadata(self, object_key: str) -> Optional[Dict[str, Any]]:
        """Получает метаданные файла"""
        file_path = self.base_path / object_key
        if not file_path.exists():
            return None
        
        try:
            stat = file_path.stat()
            content_type, _ = mimetypes.guess_type(str(file_path))
            
            return {
                'size': stat.st_size,
                'content_type': content_type or 'application/octet-stream',
                'last_modified': datetime.fromtimestamp(stat.st_mtime),
                'etag': f'"{stat.st_mtime}-{stat.st_size}"'
            }
        except Exception as e:
            print(f"Ошибка получения метаданных файла {object_key}: {e}")
            return None
    
    def ensure_directory_exists(self, object_key: str) -> None:
        """Создает директорию для файла, если она не существует"""
        file_path = self.base_path / object_key
        file_path.parent.mkdir(parents=True, exist_ok=True)


def get_local_client() -> Optional[LocalMediaClient]:
    """Получает локальный клиент, если доступен"""
    if not media_config.is_local_backend():
        return None
    
    try:
        return LocalMediaClient()
    except Exception as e:
        print(f"Ошибка создания локального клиента: {e}")
        return None
