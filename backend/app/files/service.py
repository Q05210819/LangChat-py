import hashlib
import hmac
import mimetypes
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.auth.policy import ResourceRef, authorize, register_resource
from app.auth.principal import Principal, require_user
from app.billing import entitlements, metering
from app.billing.entities import (
    METRIC_STORAGE_BYTE,
    OVERAGE_HARD_BLOCK,
    SOURCE_FILE,
)
from app.files.entities import StoredFile
from app.files.s3 import S3Storage
from app.files.schemas import FileDTO
from app.files.storage import LocalStorage, file_ext, safe_filename
from app.settings import Settings
from app.tenancy.context import tenant_bypass

register_resource('file', StoredFile)


async def _iter_bytes(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), 64 * 1024):
        yield data[start:start + 64 * 1024]


@dataclass(frozen=True)
class UploadMetadata:
    purpose: str
    original_filename: str | None = None
    media_type: str | None = None


@dataclass(frozen=True)
class FileRef:
    id: str
    object_key: str
    media_type: str
    size: int
    sha256: str


class FileService:
    def __init__(self, settings: Settings, storage: LocalStorage | S3Storage):
        self.settings = settings
        self.storage = storage

    @staticmethod
    def now_ms() -> int:
        return int(datetime.now(UTC).timestamp() * 1000)

    def _signing_key(self) -> bytes | None:
        secret = self.settings.file_signing_secret
        if secret is not None:
            return secret.get_secret_value().encode()
        # Fall back to the active key-ring entry so a ``LANGNEXA_ENCRYPTION_KEYS``-only
        # deployment can still sign download URLs. Rotating the active version changes the
        # signing key, so deployments that need URLs to survive rotation should set
        # ``LANGNEXA_FILE_SIGNING_SECRET`` explicitly.
        master = self.settings.encryption_key_ring.get(
            self.settings.active_encryption_version,
        )
        if master is not None:
            return hashlib.sha256(
                b'langnexa-file-url:' + master.get_secret_value().encode()
            ).digest()
        return None

    def _require_signing_key(self) -> bytes:
        key = self._signing_key()
        if key is None:
            raise PlatformError(
                'FILE_SIGNING_NOT_CONFIGURED',
                '文件签名密钥未配置，无法生成受控下载地址',
                500,
            )
        return key

    @staticmethod
    def _digest(key: bytes, file_id: str, organization_id: str, expires: int) -> str:
        return hmac.new(
            key, f'{file_id}:{organization_id}:{expires}'.encode(), hashlib.sha256,
        ).hexdigest()

    @staticmethod
    def _content_path(file_id: str) -> str:
        return f'/api/v1/aigc/oss/{file_id}/content'

    def signature(self, file_id: str, organization_id: str, expires: int) -> str:
        return self._digest(
            self._require_signing_key(), file_id, organization_id, expires,
        )

    def signed_url(self, file_id: str, organization_id: str, *, now: int | None = None) -> str:
        expires = (now if now is not None else self.now_ms()) + (
            self.settings.file_url_ttl_seconds * 1000
        )
        signature = self.signature(file_id, organization_id, expires)
        return f'{self._content_path(file_id)}?expires={expires}&signature={signature}'

    def verify_signature(
        self, file_id: str, organization_id: str, expires: int | None, signature: str | None, *,
        now: int | None = None,
    ) -> bool:
        key = self._signing_key()
        if key is None or expires is None or not signature:
            return False
        current = now if now is not None else self.now_ms()
        if current > expires:
            return False
        expected = self._digest(key, file_id, organization_id, expires)
        return hmac.compare_digest(expected, signature)

    def dto(self, row: StoredFile) -> FileDTO:
        return FileDTO(
            id=row.id,
            filename=row.object_key,
            original_filename=row.original_filename,
            url=self.signed_url(row.id, row.organization_id),
            path=self._content_path(row.id),
            size=row.size,
            ext=row.ext,
            content_type=row.media_type,
            platform=row.platform,
            create_time=row.create_time,
            update_time=row.update_time,
        )

    async def put(
        self, db: AsyncSession, principal: Principal,
        upload: AsyncIterator[bytes], metadata: UploadMetadata,
    ) -> FileRef:
        require_user(principal, message='无权限上传文件')
        # Fail closed before writing bytes when signed URLs cannot be produced.
        self._require_signing_key()

        original = safe_filename(metadata.original_filename)
        media_type = (
            (metadata.media_type or '').split(';', 1)[0].strip()
            or mimetypes.guess_type(original)[0]
            or 'application/octet-stream'
        )[:255]
        # A HARD_BLOCK storage quota caps this upload at the remaining bytes, so the
        # stream is rejected before the excess is ever written.
        await entitlements.status_gate(db, principal.organization_id)
        max_bytes = self.settings.max_file_bytes
        quota = await entitlements.get_quota(
            db,
            await entitlements.resolve_plan(db, principal.organization_id),
            metric=METRIC_STORAGE_BYTE,
        )
        if (
            quota is not None
            and quota.overage_policy == OVERAGE_HARD_BLOCK
            and quota.limit_value >= 0
        ):
            used = await entitlements.current_used(
                db, principal.organization_id, METRIC_STORAGE_BYTE, quota,
            )
            remaining = int(quota.limit_value) - int(used)
            if remaining <= 0:
                raise PlatformError(
                    'QUOTA_EXCEEDED',
                    f'存储空间已达套餐上限（{int(quota.limit_value)} 字节）',
                    402,
                )
            max_bytes = min(max_bytes, remaining)
        object_key = self.storage.new_object_key(original)
        size, sha256 = await self.storage.write(object_key, upload, max_bytes)
        row = StoredFile(
            organization_id=principal.organization_id,
            owner_id=principal.user_id,
            creator=principal.user_id,
            purpose=metadata.purpose[:100],
            object_key=object_key,
            original_filename=original,
            media_type=media_type,
            size=size,
            sha256=sha256,
            ext=file_ext(original),
            platform=self.storage.platform,
        )
        db.add(row)
        try:
            await db.flush()
        except BaseException:
            self.storage.delete(object_key)
            raise
        await metering.record(
            metric=METRIC_STORAGE_BYTE,
            quantity=size,
            organization_id=principal.organization_id,
            source=SOURCE_FILE,
            resource_type='file',
            resource_id=row.id,
            idempotency_key=f'file:{row.id}:put',
            db=db,
            enforce=False,
        )
        return FileRef(
            id=row.id, object_key=object_key, media_type=media_type, size=size, sha256=sha256,
        )

    async def list_owned(self, db: AsyncSession, principal: Principal) -> list[StoredFile]:
        require_user(principal)
        rows = await db.scalars(select(StoredFile).where(
            StoredFile.organization_id == principal.organization_id,
            StoredFile.owner_id == principal.user_id,
            StoredFile.revoked_at.is_(None),
        ).order_by(StoredFile.create_time.desc(), StoredFile.id.desc()))
        return list(rows)

    async def load(
        self, db: AsyncSession, principal: Principal, file_id: str, *, action: str = 'read',
    ) -> StoredFile:
        await authorize(db, principal, action, ResourceRef('file', file_id))
        row = await db.scalar(select(StoredFile).where(
            StoredFile.id == file_id,
            StoredFile.organization_id == principal.organization_id,
            StoredFile.revoked_at.is_(None),
        ))
        if row is None:
            raise PlatformError('COMMON_404', '文件不存在', 404)
        return row

    async def load_signed(
        self, db: AsyncSession, file_id: str, expires: int | None, signature: str | None,
    ) -> StoredFile:
        """Resolve a signed download without a platform token.

        The signature is checked against the file's own organization, so a URL
        signed for another tenant (or for a file that does not exist) is a 403
        and never reveals whether the id exists. Runs without tenant context;
        the HMAC is the capability (listed in tenancy/BYPASS_INVENTORY.md).
        """
        with tenant_bypass('files.load_signed: HMAC capability authorises cross-tenant read'):
            row = await db.scalar(select(StoredFile).where(StoredFile.id == file_id))
        if row is None or not self.verify_signature(
            file_id, row.organization_id, expires, signature,
        ):
            raise PlatformError('FILE_403', '下载链接无效或已过期', 403)
        if row.revoked_at is not None:
            raise PlatformError('COMMON_404', '文件不存在', 404)
        return row

    def chunks(self, row: StoredFile) -> Iterator[bytes]:
        if not self.storage.exists(row.object_key):
            raise PlatformError('COMMON_404', '文件内容不存在', 404)
        return self.storage.iter_chunks(row.object_key)

    async def open(
        self, db: AsyncSession, principal: Principal, file_id: str, *, action: str = 'read',
    ) -> AsyncIterator[bytes]:
        """Authorized byte stream for document parsing and other server-side consumers."""
        row = await self.load(db, principal, file_id, action=action)
        if not self.storage.exists(row.object_key):
            raise PlatformError('COMMON_404', '文件内容不存在', 404)
        for chunk in self.storage.iter_chunks(row.object_key):
            yield chunk

    def disposition(self, row: StoredFile, kind: str = 'inline') -> str:
        return f"{kind}; filename*=UTF-8''{quote(row.original_filename)}"

    async def revoke(self, db: AsyncSession, principal: Principal, file_id: str) -> bool:
        row = await self.load(db, principal, file_id, action='delete')
        row.revoked_at = now_ms()
        row.updater = principal.user_id
        await db.flush()
        self.storage.delete(row.object_key)
        # Free the bytes on the ledger; a negative quantity never trips a HARD check.
        await metering.record(
            metric=METRIC_STORAGE_BYTE,
            quantity=-int(row.size),
            organization_id=principal.organization_id,
            source=SOURCE_FILE,
            resource_type='file',
            resource_id=row.id,
            idempotency_key=f'file:{row.id}:revoke',
            db=db,
            enforce=False,
        )
        return True
