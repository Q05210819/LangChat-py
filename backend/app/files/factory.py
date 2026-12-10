"""Select the file storage backend from configuration.

Local volume storage is the default and needs no external service. S3 is opt-in and must
carry a complete endpoint/bucket/credential set; a partial configuration fails closed
rather than falling back to the local disk (which would split files across two stores).
"""

from __future__ import annotations

from app.api.errors import PlatformError
from app.files.s3 import S3Storage
from app.files.storage import LocalStorage
from app.settings import Settings


def _secret(value) -> str:
    return value.get_secret_value() if value is not None else ''


def create_storage(settings: Settings) -> LocalStorage | S3Storage:
    backend = (settings.file_storage or 'LOCAL').strip().upper()
    if backend == 'LOCAL':
        return LocalStorage(settings.file_root)
    if backend != 'S3':
        raise PlatformError(
            'FILE_STORAGE_NOT_CONFIGURED', f'不支持的文件存储后端：{backend}', 503,
        )
    access_key = _secret(settings.s3_access_key)
    secret_key = _secret(settings.s3_secret_key)
    missing = [
        name for name, value in (
            ('LANGNEXA_S3_ENDPOINT', settings.s3_endpoint),
            ('LANGNEXA_S3_BUCKET', settings.s3_bucket),
            ('LANGNEXA_S3_ACCESS_KEY', access_key),
            ('LANGNEXA_S3_SECRET_KEY', secret_key),
        ) if not (value or '').strip()
    ]
    if missing:
        raise PlatformError(
            'FILE_STORAGE_NOT_CONFIGURED',
            f'S3 存储配置不完整，缺少：{", ".join(missing)}',
            503,
        )
    return S3Storage(
        endpoint=settings.s3_endpoint,
        bucket=settings.s3_bucket,
        region=settings.s3_region,
        access_key=access_key,
        secret_key=secret_key,
        prefix=settings.s3_prefix,
        force_path_style=settings.s3_force_path_style,
        timeout_seconds=settings.s3_timeout_seconds,
    )
