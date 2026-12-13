"""Тесты для задачи очистки осиротевших медиа объектов"""
from __future__ import annotations

import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock

from src.core.tasks.cleanup import cleanup_orphaned_media
from src.core.media_config import MediaBackend, media_config


@pytest.fixture(autouse=True)
def set_local_media_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(media_config, "backend", MediaBackend.LOCAL)
    monkeypatch.setattr(media_config, "base_url", "http://localhost:8000/media")
    monkeypatch.setattr(media_config, "local_path", str(tmp_path))


def test_cleanup_orphaned_media_no_orphaned_files():
    """Тест очистки когда нет осиротевших файлов"""
    # Создаем тестовые файлы
    media_path = Path(media_config.local_path)
    (media_path / "test1.jpg").write_text("test content 1")
    (media_path / "test2.jpg").write_text("test content 2")
    
    # Мокаем базу данных - все файлы привязаны к продуктам
    with patch('src.core.tasks.cleanup.session_scope') as mock_session_scope:
        mock_session = MagicMock()
        mock_session_scope.return_value.__enter__.return_value = mock_session
        
        # Мокаем результат запроса - все файлы привязаны
        mock_session.execute.return_value.fetchall.return_value = [
            ('["http://localhost:8000/media/test1.jpg", "http://localhost:8000/media/test2.jpg"]',)
        ]
        
        # Мокаем media_client
        with patch('src.core.tasks.cleanup.get_media_client') as mock_get_client:
            mock_client = MagicMock()
            mock_get_client.return_value = mock_client
            
            result = cleanup_orphaned_media()
            
            assert result["status"] == "success"
            assert result["deleted_count"] == 0
            assert result["backend"] == "local"
            assert len(result["errors"]) == 0


def test_cleanup_orphaned_media_with_orphaned_files():
    """Тест очистки с осиротевшими файлами"""
    # Создаем тестовые файлы
    media_path = Path(media_config.local_path)
    (media_path / "attached.jpg").write_text("attached content")
    (media_path / "orphaned.jpg").write_text("orphaned content")
    (media_path / "orphaned2.jpg").write_text("orphaned content 2")
    
    # Мокаем базу данных - только один файл привязан
    with patch('src.core.tasks.cleanup.session_scope') as mock_session_scope:
        mock_session = MagicMock()
        mock_session_scope.return_value.__enter__.return_value = mock_session
        
        # Мокаем результат запроса - только один файл привязан
        mock_session.execute.return_value.fetchall.return_value = [
            ('["http://localhost:8000/media/attached.jpg"]',)
        ]
        
        # Мокаем media_client
        with patch('src.core.tasks.cleanup.get_media_client') as mock_get_client:
            mock_client = MagicMock()
            mock_get_client.return_value = mock_client
            
            result = cleanup_orphaned_media()
            
            assert result["status"] == "success"
            assert result["deleted_count"] == 2  # Два осиротевших файла
            assert result["backend"] == "local"
            assert len(result["errors"]) == 0
            
            # Проверяем, что delete_object был вызван для осиротевших файлов
            assert mock_client.delete_object.call_count == 2
            mock_client.delete_object.assert_any_call("orphaned.jpg")
            mock_client.delete_object.assert_any_call("orphaned2.jpg")


def test_saas_cleanup_keeps_referenced_media_after_domain_changes(monkeypatch, tmp_path):
    tenant = "demo-store"
    prefix = f"tenants/{tenant.encode().hex()}/"
    directory = tmp_path / prefix
    directory.mkdir(parents=True)
    (directory / "linked.webp").write_bytes(b"synthetic referenced cover")
    (directory / "abandoned.webp").write_bytes(b"synthetic orphan")
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", '{"new.example.test":"demo-store"}')
    monkeypatch.setattr("src.core.tasks.cleanup.maintenance_tenants", lambda: [tenant])
    with patch("src.core.tasks.cleanup.session_scope") as scope:
        db = scope.return_value.__enter__.return_value
        db.execute.return_value.fetchall.return_value = [(f'["https://old.example.test/media/{prefix}linked.webp"]',)]
        result = cleanup_orphaned_media()
    assert result["status"] == "success"
    assert result["deleted_count"] == 1
    assert (directory / "linked.webp").is_file()
    assert not (directory / "abandoned.webp").exists()


def test_cleanup_orphaned_media_with_errors():
    """Тест очистки с ошибками при удалении"""
    # Создаем тестовые файлы
    media_path = Path(media_config.local_path)
    (media_path / "orphaned.jpg").write_text("orphaned content")
    
    # Мокаем базу данных - файл не привязан
    with patch('src.core.tasks.cleanup.session_scope') as mock_session_scope:
        mock_session = MagicMock()
        mock_session_scope.return_value.__enter__.return_value = mock_session
        
        # Мокаем результат запроса - файл не привязан
        mock_session.execute.return_value.fetchall.return_value = []
        
        # Мокаем media_client с ошибкой
        with patch('src.core.tasks.cleanup.get_media_client') as mock_get_client:
            mock_client = MagicMock()
            mock_client.delete_object.side_effect = Exception("Delete failed")
            mock_get_client.return_value = mock_client
            
            result = cleanup_orphaned_media()
            
            assert result["status"] == "success"
            assert result["deleted_count"] == 0
            assert len(result["errors"]) == 1
            assert "Delete failed" in result["errors"][0]


def test_cleanup_orphaned_media_database_error():
    """Тест очистки с ошибкой базы данных"""
    # Мокаем ошибку базы данных
    with patch('src.core.tasks.cleanup.session_scope') as mock_session_scope:
        mock_session_scope.side_effect = Exception("Database error")
        
        result = cleanup_orphaned_media()
        
        assert result["status"] == "error"
        assert "Database error" in result["error"]


def test_cleanup_orphaned_media_invalid_json():
    """Тест очистки с некорректным JSON в базе данных"""
    # Создаем тестовые файлы
    media_path = Path(media_config.local_path)
    (media_path / "orphaned.jpg").write_text("orphaned content")
    
    # Мокаем базу данных с некорректным JSON
    with patch('src.core.tasks.cleanup.session_scope') as mock_session_scope:
        mock_session = MagicMock()
        mock_session_scope.return_value.__enter__.return_value = mock_session
        
        # Мокаем результат запроса с некорректным JSON
        mock_session.execute.return_value.fetchall.return_value = [
            ('invalid json',)
        ]
        
        # Мокаем media_client
        with patch('src.core.tasks.cleanup.get_media_client') as mock_get_client:
            mock_client = MagicMock()
            mock_get_client.return_value = mock_client
            
            result = cleanup_orphaned_media()
            
            assert result["status"] == "success"
            assert result["deleted_count"] == 1  # Файл должен быть удален как осиротевший
            assert len(result["errors"]) == 0


def test_cleanup_orphaned_media_s3_backend():
    """Тест очистки для S3 бэкенда (пока не реализовано)"""
    # Устанавливаем S3 бэкенд
    media_config.backend = MediaBackend.S3
    
    # Мокаем базу данных
    with patch('src.core.tasks.cleanup.session_scope') as mock_session_scope:
        mock_session = MagicMock()
        mock_session_scope.return_value.__enter__.return_value = mock_session
        
        # Мокаем результат запроса
        mock_session.execute.return_value.fetchall.return_value = []
        
        # Мокаем media_client
        with patch('src.core.tasks.cleanup.get_media_client') as mock_get_client:
            mock_client = MagicMock()
            mock_get_client.return_value = mock_client
            
            result = cleanup_orphaned_media()
            
            assert result["status"] == "success"
            assert result["deleted_count"] == 0  # S3 пока не реализовано
            assert result["backend"] == "s3"
            assert len(result["errors"]) == 0
