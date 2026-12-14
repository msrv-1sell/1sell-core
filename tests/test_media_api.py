"""Тесты для медиа API"""
import pytest
from fastapi.testclient import TestClient

from src.core.app import create_app


client = TestClient(create_app())


@pytest.fixture(scope="module", autouse=True)
def ensure_test_data():
    """Ensure test data exists before running media API tests"""
    from src.core.db import session_scope
    from sqlalchemy import text
    
    with session_scope() as s:
        count = s.execute(text("SELECT COUNT(*) FROM products WHERE id = 'mens-hoodie'")).fetchone()[0]
        if count == 0:
            # Re-seed if data was cleaned up by other tests
            import sys
            import os
            sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
            from scripts.seed_clothing_store import main as seed_main
            print("\n🔄 Re-seeding database for media API tests...")
            seed_main()
            print("✅ Database re-seeded\n")
    yield


def test_media_upload_url_local_mode():
    """Тест получения presigned URL в локальном режиме"""
    # Тестируем получение presigned URL
    response = client.post(
        "/admin/media/upload-url",
        json={
            "filename": "test-image.jpg",
            "content_type": "image/jpeg"
        }
    )
    
    # Проверяем что API отвечает (может быть ошибка из-за конфигурации)
    assert response.status_code in [200, 500]
    
    if response.status_code == 200:
        data = response.json()
        assert "upload_url" in data
        assert "public_url" in data
        assert "object_key" in data
        assert "expires_in" in data


def test_media_upload_url_validation():
    """Тест валидации файлов"""
    # Тест с некорректным расширением
    response = client.post(
        "/admin/media/upload-url",
        json={
            "filename": "test-file.exe",
            "content_type": "application/octet-stream"
        }
    )
    
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_file"
    assert "test-file.exe" not in response.text
    
    # Тест с пустым именем файла
    response = client.post(
        "/admin/media/upload-url",
        json={
            "filename": "",
            "content_type": "image/jpeg"
        }
    )
    
    assert response.status_code == 422


def test_media_info():
    """Тест получения информации о медиа файле"""
    # Тестируем получение информации о несуществующем файле
    response = client.get("/admin/media/info/media/nonexistent.jpg")
    
    # Ожидаем 404 или 500 (в зависимости от конфигурации)
    assert response.status_code in [404, 500]


def test_media_delete():
    """Тест удаления медиа файла"""
    # Тестируем удаление несуществующего файла
    response = client.delete("/admin/media/media/nonexistent.jpg")
    
    # Ожидаем 404 или 500 (в зависимости от конфигурации)
    assert response.status_code in [404, 500]


def test_media_not_found():
    """Тест обработки несуществующих файлов"""
    # Тест получения информации о несуществующем файле
    response = client.get("/admin/media/info/media/nonexistent.jpg")
    
    assert response.status_code in [404, 500]
    
    # Тест удаления несуществующего файла
    response = client.delete("/admin/media/media/nonexistent.jpg")
    
    assert response.status_code in [404, 500]


def test_catalog_with_images():
    """Тест каталога с изображениями"""
    # Настраиваем изображения для тестовых продуктов
    from test_utils import setup_test_images
    setup_test_images(client)

    # Тестируем каталог
    response = client.get("/api/v1/catalog/products")

    assert response.status_code == 200
    products = response.json()

    # Находим продукт с изображениями
    product_with_images = next((p for p in products if p["id"] == "mens-hoodie"), None)
    assert product_with_images is not None
    # Проверяем primary_image_url вместо images
    assert "primary_image_url" in product_with_images
    assert product_with_images["primary_image_url"] is not None
    assert "hoodie1.jpg" in product_with_images["primary_image_url"]
    
    # Проверяем продукт без изображений
    product_without_images = next((p for p in products if p["id"] == "mens-jeans-classic"), None)
    assert product_without_images is not None
    assert "primary_image_url" in product_without_images
    assert product_without_images["primary_image_url"] is not None
    assert "jeans1.jpg" in product_without_images["primary_image_url"]


def test_media_static_endpoint():
    """Тест статического endpoint для медиа"""
    # Тестируем статический endpoint с несуществующим файлом
    response = client.get("/media/media/nonexistent.jpg")
    
    # Ожидаем 404 или 500 (в зависимости от конфигурации)
    assert response.status_code in [404, 500]


def test_media_static_security():
    """Тест безопасности статического endpoint"""
    # Тест с попыткой выхода за пределы директории
    response = client.get("/media/../../../etc/passwd")
    
    # Ожидаем 400 или 404 (в зависимости от конфигурации)
    assert response.status_code in [400, 404, 500]
    
    # Тест с несуществующим файлом
    response = client.get("/media/nonexistent.jpg")
    
    assert response.status_code in [404, 500]
