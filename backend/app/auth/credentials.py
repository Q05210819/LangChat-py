from dataclasses import dataclass, field

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import Credential
from app.auth.principal import Principal
from app.settings import Settings


@dataclass(frozen=True)
class EncryptedSecret:
    ciphertext: str = field(repr=False)
    key_version: str


class CredentialService:
    def __init__(self, settings: Settings):
        self.version = settings.encryption_key_version
        key = settings.encryption_master_key
        self.cipher = None
        if key and key.get_secret_value():
            try:
                self.cipher = Fernet(key.get_secret_value().encode())
            except (ValueError, TypeError) as exc:
                raise ValueError('加密主密钥必须是 URL-safe base64 编码的 32 字节密钥') from exc

    def encrypt(self, value: str) -> EncryptedSecret:
        if self.cipher is None:
            raise ValueError('未配置加密主密钥')
        return EncryptedSecret(self.cipher.encrypt(value.encode()).decode(), self.version)

    def decrypt(self, secret: EncryptedSecret) -> str:
        if self.cipher is None:
            raise ValueError('未配置加密主密钥')
        if secret.key_version != self.version:
            raise ValueError('凭据解密失败：密钥版本不匹配')
        try:
            return self.cipher.decrypt(secret.ciphertext.encode()).decode()
        except (InvalidToken, ValueError, UnicodeError) as exc:
            raise ValueError('凭据解密失败') from exc

    def update(
        self, current: EncryptedSecret | None, value: str | None, *, clear: bool = False,
    ) -> EncryptedSecret | None:
        if clear:
            if value:
                raise ValueError('清除与更新凭据不能同时进行')
            return None
        return self.encrypt(value) if value else current

    async def save(
        self, db: AsyncSession, principal: Principal, *, purpose: str,
        credential_id: str | None = None, value: str | None = None, clear: bool = False,
    ) -> Credential | None:
        # Internal service only: domain callers authorize their resource before invoking it.
        from app.api.errors import PlatformError

        current = await db.get(Credential, credential_id) if credential_id else None
        if credential_id and (current is None or current.organization_id != principal.organization_id):
            raise PlatformError('AUTH_403', '无权限访问', 403)
        if current is not None and current.purpose != purpose:
            raise PlatformError('AUTH_403', '凭据用途不匹配', 403)
        encrypted = self.update(
            EncryptedSecret(current.ciphertext, current.key_version) if current else None,
            value, clear=clear,
        )
        if encrypted is None:
            if current:
                await db.delete(current)
            return None
        if current is None:
            current = Credential(organization_id=principal.organization_id, purpose=purpose,
                                 creator=principal.subject_id)
            db.add(current)
        current.ciphertext, current.key_version = encrypted.ciphertext, encrypted.key_version
        current.updater = principal.subject_id
        await db.flush()
        return current
