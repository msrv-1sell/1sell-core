"""S3/MinIO клиент для медиа"""
from __future__ import annotations

from typing import Optional, Dict, Any
from urllib.parse import urljoin

try:
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
    BOTO3_AVAILABLE = True
except ImportError:
    BOTO3_AVAILABLE = False
    boto3 = None
    BotoCoreError = Exception
    ClientError = Exception
    NoCredentialsError = Exception

from .media_config import media_config


class S3MediaClient:
    """Клиент для работы с S3/MinIO"""
    
    def __init__(self):
        if not BOTO3_AVAILABLE:
            raise ImportError("boto3 не установлен. Установите: pip install boto3")
        
        if not media_config.is_s3_backend():
            raise ValueError("S3MediaClient может использоваться только с MEDIA_BACKEND=s3")
        
        # Создаем S3 клиент
        self.s3_client = boto3.client(
            's3',
            endpoint_url=media_config.s3_endpoint,
            aws_access_key_id=media_config.s3_access_key,
            aws_secret_access_key=media_config.s3_secret_key,
            region_name=media_config.s3_region
        )
        
        self.bucket = media_config.s3_bucket
        self._ensure_bucket_exists()
    
    def _ensure_bucket_exists(self) -> None:
        """Создает бакет, если он не существует"""
        try:
            self.s3_client.head_bucket(Bucket=self.bucket)
        except ClientError as e:
            error_code = e.response['Error']['Code']
            if error_code == '404':
                # Бакет не существует, создаем его
                try:
                    if media_config.s3_region == 'us-east-1':
                        # us-east-1 не требует LocationConstraint
                        self.s3_client.create_bucket(Bucket=self.bucket)
                    else:
                        self.s3_client.create_bucket(
                            Bucket=self.bucket,
                            CreateBucketConfiguration={'LocationConstraint': media_config.s3_region}
                        )
                except ClientError as create_error:
                    raise RuntimeError(f"Не удалось создать бакет {self.bucket}: {create_error}")
            else:
                raise RuntimeError(f"Ошибка доступа к бакету {self.bucket}: {e}")
    
    def upload_object(
        self, 
        object_key: str, 
        data: bytes, 
        content_type: Optional[str] = None
    ) -> Optional[str]:
        """Загружает объект в S3 и возвращает публичный URL"""
        try:
            # Загружаем объект в S3
            self.s3_client.put_object(
                Bucket=self.bucket,
                Key=object_key,
                Body=data,
                ContentType=content_type or 'application/octet-stream'
            )
            
            # Генерируем публичный URL
            public_url = urljoin(media_config.base_url.rstrip('/') + '/', object_key)
            return public_url
            
        except (ClientError, NoCredentialsError) as e:
            print(f"Ошибка загрузки объекта {object_key}: {e}")
            return None
    
    def generate_presigned_upload_url(
        self, 
        object_key: str, 
        content_type: Optional[str] = None,
        ttl_minutes: Optional[int] = None
    ) -> Dict[str, Any]:
        """Генерирует presigned URL для загрузки файла"""
        if ttl_minutes is None:
            ttl_minutes = media_config.presigned_ttl_minutes
        
        try:
            # Генерируем presigned URL для PUT запроса
            presigned_url = self.s3_client.generate_presigned_url(
                'put_object',
                Params={
                    'Bucket': self.bucket,
                    'Key': object_key,
                    'ContentType': content_type or 'application/octet-stream'
                },
                ExpiresIn=ttl_minutes * 60  # конвертируем минуты в секунды
            )
            
            # Генерируем публичный URL для доступа к файлу
            public_url = urljoin(media_config.base_url.rstrip('/') + '/', object_key)
            
            return {
                'upload_url': presigned_url,
                'public_url': public_url,
                'object_key': object_key,
                'expires_in': ttl_minutes * 60,
                'content_type': content_type
            }
            
        except (ClientError, NoCredentialsError) as e:
            raise RuntimeError(f"Ошибка генерации presigned URL: {e}")
    
    def delete_object(self, object_key: str) -> bool:
        """Удаляет объект из S3"""
        try:
            self.s3_client.delete_object(Bucket=self.bucket, Key=object_key)
            return True
        except ClientError as e:
            print(f"Ошибка удаления объекта {object_key}: {e}")
            return False
    
    def object_exists(self, object_key: str) -> bool:
        """Проверяет существование объекта в S3"""
        try:
            self.s3_client.head_object(Bucket=self.bucket, Key=object_key)
            return True
        except ClientError as e:
            if e.response['Error']['Code'] == '404':
                return False
            raise
    
    def read_object(self, object_key: str, max_bytes: int) -> bytes:
        try:
            response = self.s3_client.get_object(Bucket=self.bucket, Key=object_key, Range=f"bytes=0-{max_bytes}")
            body = response["Body"]
            try:
                data = body.read(max_bytes + 1)
            finally:
                body.close()
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "InvalidRange"}:
                raise FileNotFoundError("Media object unavailable") from None
            raise OSError("Media storage read failed") from None
        except BotoCoreError:
            raise OSError("Media storage read failed") from None
        if len(data) > max_bytes:
            raise ValueError("Media object exceeds the read limit")
        return data

    def get_object_metadata(self, object_key: str) -> Optional[Dict[str, Any]]:
        """Получает метаданные объекта"""
        try:
            response = self.s3_client.head_object(Bucket=self.bucket, Key=object_key)
            return {
                'size': response['ContentLength'],
                'content_type': response.get('ContentType'),
                'last_modified': response.get('LastModified'),
                'etag': response.get('ETag', '').strip('"')
            }
        except ClientError as e:
            if e.response['Error']['Code'] == '404':
                return None
            raise


def get_s3_client() -> Optional[S3MediaClient]:
    """Получает S3 клиент, если доступен"""
    if not media_config.is_s3_backend():
        return None
    
    try:
        return S3MediaClient()
    except ImportError:
        return None
