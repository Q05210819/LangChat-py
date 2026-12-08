from dataclasses import dataclass, field

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import Credential
from app.auth.principal import Principal
from app.settings import Settings


@dataclass(frozen=True)
class EncryptedSecret:
    ciphertext: str = field(repr=False)
    key_version: str


class CredentialService:
    """Version-aware encryption.

    Every configured key can decrypt; only the *active* version encrypts new values. A row's
    ``key_version`` selects the key, so rotating the active version does not break existing
    ciphertext and a rekey pass can move rows to the new key at its own pace.
    """

    def __init__(self, settings: Settings):
        self.version = settings.active_encryption_version
        self.ciphers: dict[str, Fernet] = {}
        for version, secret in settings.encryption_key_ring.items():
            raw = secret.get_secret_value() if hasattr(secret, 'get_secret_value') else str(secret)
            if not raw:
                continue
            try:
                self.ciphers[version] = Fernet(raw.encode())
            except (ValueError, TypeError) as exc:
                # The version label is not key material; the key itself is never echoed.
                raise ValueError(
                    f'加密主密钥（版本 {version}）必须是 URL-safe base64 编码的 32 字节密钥'
                ) from exc
        # Compatibility attribute: callers use it to decide whether encryption is available.
        self.cipher = self.ciphers.get(self.version)

    def encrypt(self, value: str, *, version: str | None = None) -> EncryptedSecret:
        target = version or self.version
        cipher = self.ciphers.get(target)
        if cipher is None:
            if not self.ciphers:
                raise ValueError('未配置加密主密钥')
            raise ValueError(f'加密失败：未知密钥版本 {target}')
        return EncryptedSecret(cipher.encrypt(value.encode()).decode(), target)

    def decrypt(self, secret: EncryptedSecret) -> str:
        if not self.ciphers:
            raise ValueError('未配置加密主密钥')
        cipher = self.ciphers.get(secret.key_version)
        if cipher is None:
            raise ValueError(f'凭据解密失败：未知密钥版本 {secret.key_version}')
        try:
            return cipher.decrypt(secret.ciphertext.encode()).decode()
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

    async def by_purpose(
        self, db: AsyncSession, organization_id: str, purpose: str,
    ) -> Credential | None:
        """Look up a credential by its stable purpose inside one organization only."""
        return await db.scalar(
            select(Credential).where(
                Credential.organization_id == organization_id,
                Credential.purpose == purpose,
            )
        )

    async def read(
        self, db: AsyncSession, organization_id: str, credential_id: str,
    ) -> str | None:
        """Decrypt a credential for internal use.

        Returns ``None`` when the row is missing or belongs to another organization, so a
        leaked or guessed id from a foreign tenant can never be resolved. Decryption
        failures raise ``ValueError`` so callers surface them explicitly instead of using
        an empty secret.
        """
        row = await db.get(Credential, credential_id)
        if row is None or row.organization_id != organization_id:
            return None
        return self.decrypt(EncryptedSecret(row.ciphertext, row.key_version))
