"""Encryption at rest for backup artifacts.

Nothing this tool writes is allowed to be plaintext. The default encryptor is a chunked
AES-256-GCM stream built from :mod:`cryptography` (already a hard dependency of the
application, so no install is needed). ``age`` is used automatically when its binary is
present *and* a recipient is configured; a recipient is mandatory because age cannot
encrypt without one. If neither is available the tool refuses to run rather than write
plaintext.

The AES format is self-describing and chunk-verifying::

    header:  magic(8) | version(1) | nonce(12) | chunk_size(4)
    frames:  ciphertext_length(4) | ciphertext | tag(16)   (repeated)

Each frame uses ``nonce[:4] || counter(8)``, so decryption authenticates one bounded
chunk at a time instead of buffering the whole artifact. The artifact digest recorded in
the manifest is the real whole-file integrity check; GCM only makes a tampered frame
unreadable. Keys are never printed, logged or included in error messages.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import shutil
import struct
import subprocess
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b'LCHATBK'
VERSION = 1
_NONCE_BYTES = 12
_TAG_BYTES = 16
_CHUNK_BYTES = 1 << 20
_HEADER = struct.Struct('>7sB12sI')
_LENGTH = struct.Struct('>I')
_HEX_KEY = re.compile(r'[0-9a-fA-F]{64}')

ENCRYPTOR_AES = 'aes-256-gcm'
ENCRYPTOR_AGE = 'age'
ENCRYPTOR_AUTO = 'auto'
_SUFFIX = {ENCRYPTOR_AES: '.enc', ENCRYPTOR_AGE: '.age'}


class BackupCryptoError(RuntimeError):
    """A key, ciphertext or encryptor is unusable; the message never contains a key."""


@dataclass(frozen=True)
class EncryptionResult:
    encryptor: str
    suffix: str
    stored_bytes: int
    stored_sha256: str
    plaintext_bytes: int
    plaintext_sha256: str


@dataclass(frozen=True)
class EncryptorSpec:
    """The resolved encryptor for one backup run."""

    kind: str
    key: bytes | None = None
    age_recipient: str = ''
    age_identity: str = ''

    def __post_init__(self) -> None:
        if self.kind not in (ENCRYPTOR_AES, ENCRYPTOR_AGE):
            raise BackupCryptoError(f'未知加密方式：{self.kind}')
        if self.kind == ENCRYPTOR_AES and not self.key:
            raise BackupCryptoError('AES-256-GCM 需要 32 字节备份加密密钥')
        # A decrypt-only age spec carries an identity and no recipient; encrypt callers go
        # through ``resolve_encryptor``, which refuses to build one without a recipient.


def _secret_text(value: object) -> str:
    getter = getattr(value, 'get_secret_value', None)
    if callable(getter):
        value = getter()
    return str(value or '').strip()


def parse_key(value: object) -> bytes:
    """Parse a 32-byte key from 64 hex characters or URL-safe/base64 text."""
    text = _secret_text(value)
    if not text:
        raise BackupCryptoError('未配置备份加密密钥（LANGNEXA_BACKUP_ENCRYPTION_KEY）')
    if _HEX_KEY.fullmatch(text):
        return bytes.fromhex(text)
    padded = text + '=' * (-len(text) % 4)
    normalized = padded.replace('-', '+').replace('_', '/')
    try:
        raw = base64.b64decode(normalized.encode('ascii'), validate=True)
    except (binascii.Error, UnicodeError, ValueError) as exc:
        raise BackupCryptoError(
            '备份加密密钥格式无效：需要 64 位十六进制或 base64 编码的 32 字节密钥',
        ) from exc
    if len(raw) != 32:
        raise BackupCryptoError('备份加密密钥长度无效：需要 32 字节')
    return raw


def age_available() -> bool:
    return shutil.which('age') is not None


def resolve_encryptor(
    requested: str,
    *,
    key_value: object = None,
    age_recipient: str = '',
    age_identity: str = '',
) -> EncryptorSpec:
    """Resolve ``auto``/``aes``/``age`` to a concrete encryptor, failing closed."""
    requested = (requested or ENCRYPTOR_AUTO).strip().lower()
    recipient = (age_recipient or '').strip()
    identity = (age_identity or '').strip()
    if requested == ENCRYPTOR_AGE or (
        requested == ENCRYPTOR_AUTO and age_available() and recipient
    ):
        if not (age_available() and recipient):
            raise BackupCryptoError(
                '请求使用 age 加密，但 age 未安装或未配置 LANGNEXA_BACKUP_AGE_RECIPIENT',
            )
        return EncryptorSpec(ENCRYPTOR_AGE, age_recipient=recipient, age_identity=identity)
    if requested not in (ENCRYPTOR_AES, ENCRYPTOR_AUTO):
        raise BackupCryptoError(f'未知加密方式：{requested}')
    return EncryptorSpec(ENCRYPTOR_AES, key=parse_key(key_value))


_FINGERPRINT_DOMAIN = b'langnexa-backup-key-fingerprint-v1\x00'


def key_fingerprint(spec: EncryptorSpec) -> str:
    """Return a non-sensitive fingerprint identifying the backup key/recipient.

    The value is a domain-separated SHA-256 digest truncated to 128 bits. It is safe to
    store in a manifest: it cannot be used to recover a 256-bit random key and it never
    contains key bytes. An age *identity* is secret and is deliberately not fingerprinted;
    a decrypt-only age spec therefore returns ``''`` (the decrypt attempt is the check).
    """
    if spec.kind == ENCRYPTOR_AES and spec.key:
        material = _FINGERPRINT_DOMAIN + b'aes\x00' + spec.key
    elif spec.kind == ENCRYPTOR_AGE and spec.age_recipient:
        material = _FINGERPRINT_DOMAIN + b'age\x00' + spec.age_recipient.encode('utf-8')
    else:
        return ''
    return 'sha256:' + hashlib.sha256(material).hexdigest()[:32]


def require_matching_key(expected_fingerprint: str, spec: EncryptorSpec) -> None:
    """Fail when the configured key is not the one that produced the backup.

    Legacy manifests carry no fingerprint and keep their historical behaviour. The error
    names fingerprints only — never a key value.
    """
    expected = (expected_fingerprint or '').strip()
    if not expected:
        return
    actual = key_fingerprint(spec)
    if not actual:
        # Cannot derive a fingerprint from a decrypt-only age identity; the decryption
        # itself will fail closed if the identity does not match.
        return
    if actual != expected:
        raise BackupCryptoError(
            f'备份密钥指纹不匹配：manifest={expected}，当前配置={actual}；'
            '请使用生成该备份时配置的备份密钥',
        )


def artifact_suffix(encryptor: str) -> str:
    try:
        return _SUFFIX[encryptor]
    except KeyError as exc:
        raise BackupCryptoError(f'未知加密方式：{encryptor}') from exc


def _chunked(chunks: Iterable[bytes]) -> Iterator[bytes]:
    pending = bytearray()
    for chunk in chunks:
        if not chunk:
            continue
        pending.extend(chunk)
        while len(pending) >= _CHUNK_BYTES:
            yield bytes(pending[:_CHUNK_BYTES])
            del pending[:_CHUNK_BYTES]
    if pending:
        yield bytes(pending)


def _frame_nonce(base: bytes, counter: int) -> bytes:
    return base[:4] + struct.pack('>Q', counter)


def _file_digest(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as handle:
        while True:
            data = handle.read(1 << 20)
            if not data:
                break
            size += len(data)
            digest.update(data)
    return size, digest.hexdigest()


def _write_aes(chunks: Iterable[bytes], path: Path, key: bytes) -> tuple[int, int, str, str]:
    plain = hashlib.sha256()
    stored = hashlib.sha256()
    plain_bytes = 0
    nonce = os.urandom(_NONCE_BYTES)

    def emit(handle, payload: bytes) -> None:
        handle.write(payload)
        stored.update(payload)

    with path.open('wb') as handle:
        emit(handle, _HEADER.pack(MAGIC, VERSION, nonce, _CHUNK_BYTES))
        cipher = AESGCM(key)
        counter = 0
        wrote_frame = False
        for chunk in _chunked(chunks):
            plain_bytes += len(chunk)
            plain.update(chunk)
            sealed = cipher.encrypt(_frame_nonce(nonce, counter), chunk, None)
            emit(handle, _LENGTH.pack(len(sealed) - _TAG_BYTES) + sealed)
            counter += 1
            wrote_frame = True
        if not wrote_frame:
            # An empty artifact still carries one authenticated empty frame, so a
            # zero-length file can never be mistaken for a truncated ciphertext.
            sealed = AESGCM(key).encrypt(_frame_nonce(nonce, 0), b'', None)
            emit(handle, _LENGTH.pack(0) + sealed)
        handle.flush()
        os.fsync(handle.fileno())
    return _file_digest(path)[0], plain_bytes, plain.hexdigest(), stored.hexdigest()


def _write_age(chunks: Iterable[bytes], path: Path, recipient: str) -> tuple[int, int, str, str]:
    age = shutil.which('age')
    if age is None:
        raise BackupCryptoError('age 未安装')
    digest = hashlib.sha256()
    plain_bytes = 0
    process = subprocess.Popen(
        [age, '--recipient', recipient, '--output', str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    assert process.stdin is not None and process.stderr is not None
    try:
        for chunk in chunks:
            plain_bytes += len(chunk)
            digest.update(chunk)
            process.stdin.write(chunk)
        process.stdin.close()
        process.stderr.read()
        process.wait(timeout=7200)
    except BaseException:
        process.kill()
        process.wait()
        raise
    if process.returncode != 0:
        path.unlink(missing_ok=True)
        raise BackupCryptoError('age 加密失败，未生成备份产物')
    stored_bytes, stored_sha = _file_digest(path)
    return stored_bytes, plain_bytes, digest.hexdigest(), stored_sha


def encrypt_stream(
    chunks: Iterable[bytes], path: Path, spec: EncryptorSpec,
) -> EncryptionResult:
    """Encrypt ``chunks`` into ``path`` and return digests of both sides."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if spec.kind == ENCRYPTOR_AES:
            assert spec.key is not None
            stored_bytes, plain_bytes, plain_sha, stored_sha = _write_aes(
                chunks, path, spec.key,
            )
        else:
            stored_bytes, plain_bytes, plain_sha, stored_sha = _write_age(
                chunks, path, spec.age_recipient,
            )
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return EncryptionResult(
        encryptor=spec.kind,
        suffix=artifact_suffix(spec.kind),
        stored_bytes=stored_bytes,
        stored_sha256=stored_sha,
        plaintext_bytes=plain_bytes,
        plaintext_sha256=plain_sha,
    )


def _read_exact(handle, size: int) -> bytes:
    data = handle.read(size)
    if len(data) != size:
        raise BackupCryptoError('备份密文被截断或损坏')
    return data


def _decrypt_aes(path: Path, key: bytes) -> Iterator[bytes]:
    with path.open('rb') as handle:
        header = handle.read(_HEADER.size)
        if len(header) != _HEADER.size:
            raise BackupCryptoError('备份密文头不完整')
        magic, version, nonce, chunk_size = _HEADER.unpack(header)
        if magic != MAGIC or version != VERSION:
            raise BackupCryptoError('备份密文版本不受支持')
        if chunk_size != _CHUNK_BYTES:
            raise BackupCryptoError('备份密文分块大小不受支持')
        cipher = AESGCM(key)
        counter = 0
        saw_frame = False
        while True:
            prefix = handle.read(_LENGTH.size)
            if not prefix:
                break
            if len(prefix) != _LENGTH.size:
                raise BackupCryptoError('备份密文帧长度不完整')
            (length,) = _LENGTH.unpack(prefix)
            sealed = _read_exact(handle, length + _TAG_BYTES)
            try:
                plain = cipher.decrypt(_frame_nonce(nonce, counter), sealed, None)
            except Exception as exc:  # InvalidTag and lower-level failures
                raise BackupCryptoError('备份密文校验失败：密钥错误或被篡改') from exc
            counter += 1
            saw_frame = True
            if plain:
                yield plain
        if not saw_frame:
            raise BackupCryptoError('备份密文没有任何数据帧')


def _decrypt_age(path: Path, identity: str) -> Iterator[bytes]:
    age = shutil.which('age')
    if age is None:
        raise BackupCryptoError('age 未安装，无法解密备份')
    if not identity:
        raise BackupCryptoError('解密 age 备份需要 LANGNEXA_BACKUP_AGE_IDENTITY')
    process = subprocess.Popen(
        [age, '--decrypt', '--identity', identity, str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert process.stdout is not None
    try:
        while True:
            chunk = process.stdout.read(1 << 20)
            if not chunk:
                break
            yield chunk
        process.wait(timeout=7200)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    if process.returncode != 0:
        raise BackupCryptoError('age 解密失败：身份文件错误或密文损坏')


def decrypt_stream(
    path: Path, spec: EncryptorSpec,
) -> Iterator[bytes]:
    """Yield decrypted chunks; verifies every AES frame before releasing it."""
    if not path.is_file():
        raise BackupCryptoError(f'备份产物不存在：{path.name}')
    if spec.kind == ENCRYPTOR_AES:
        assert spec.key is not None
        yield from _decrypt_aes(path, spec.key)
        return
    yield from _decrypt_age(path, spec.age_identity)


def decrypt_to_path(
    path: Path, target: Path, spec: EncryptorSpec, *, chunk_size: int = 1 << 20,
) -> tuple[int, str]:
    """Decrypt a whole artifact to ``target`` and return (bytes, sha256).

    Used only for drill staging in a private temporary directory; callers remove it.
    """
    digest = hashlib.sha256()
    size = 0
    with target.open('wb') as handle:
        for chunk in decrypt_stream(path, spec):
            digest.update(chunk)
            size += len(chunk)
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())
    return size, digest.hexdigest()


__all__ = [
    'ENCRYPTOR_AES',
    'ENCRYPTOR_AGE',
    'ENCRYPTOR_AUTO',
    'BackupCryptoError',
    'EncryptionResult',
    'EncryptorSpec',
    'age_available',
    'artifact_suffix',
    'decrypt_stream',
    'decrypt_to_path',
    'encrypt_stream',
    'key_fingerprint',
    'parse_key',
    'require_matching_key',
    'resolve_encryptor',
]