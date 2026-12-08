"""Backup artifact encryption: round-trip, tamper detection, key parsing, no plaintext."""

import base64
import hashlib
import secrets

import pytest

from app.backup import crypto
from app.backup.crypto import (
    ENCRYPTOR_AES,
    ENCRYPTOR_AGE,
    ENCRYPTOR_AUTO,
    BackupCryptoError,
    EncryptorSpec,
    age_available,
    decrypt_stream,
    decrypt_to_path,
    encrypt_stream,
    parse_key,
    resolve_encryptor,
)

KEY_HEX = '11' * 32
KEY_BYTES = bytes.fromhex(KEY_HEX)


def _spec() -> EncryptorSpec:
    return EncryptorSpec(ENCRYPTOR_AES, key=KEY_BYTES)


def _chunks(*parts: bytes):
    yield from parts


def test_aes_roundtrip_large_and_multichunk(tmp_path):
    payload = b'alpha' + secrets.token_bytes(2_500_000) + b'omega'
    target = tmp_path / 'database.dump.enc'

    result = encrypt_stream(_chunks(payload[:7], b'', payload[7:]), target, _spec())

    assert result.encryptor == ENCRYPTOR_AES
    assert result.suffix == '.enc'
    assert result.plaintext_bytes == len(payload)
    assert result.plaintext_sha256 == hashlib.sha256(payload).hexdigest()
    assert result.stored_bytes > len(payload)
    assert (result.stored_bytes, result.stored_sha256) == (
        target.stat().st_size, hashlib.sha256(target.read_bytes()).hexdigest(),
    )

    ciphertext = target.read_bytes()
    assert b'alpha' not in ciphertext
    assert b'omega' not in ciphertext
    assert b''.join(decrypt_stream(target, _spec())) == payload


def test_aes_empty_artifact_roundtrips(tmp_path):
    target = tmp_path / 'empty.enc'
    result = encrypt_stream(_chunks(), target, _spec())

    assert result.plaintext_bytes == 0
    assert target.is_file()
    assert b''.join(decrypt_stream(target, _spec())) == b''


def test_aes_wrong_key_and_tamper_are_rejected(tmp_path):
    target = tmp_path / 'x.enc'
    encrypt_stream(_chunks(b'secret-ish payload'), target, _spec())

    with pytest.raises(BackupCryptoError):
        list(decrypt_stream(target, EncryptorSpec(ENCRYPTOR_AES, key=b'\x22' * 32)))

    data = bytearray(target.read_bytes())
    data[-1] ^= 0x01
    target.write_bytes(bytes(data))
    with pytest.raises(BackupCryptoError):
        list(decrypt_stream(target, _spec()))


def test_truncated_ciphertext_is_rejected(tmp_path):
    target = tmp_path / 'short.enc'
    encrypt_stream(_chunks(b'payload'), target, _spec())
    body = target.read_bytes()
    target.write_bytes(body[:-5])

    with pytest.raises(BackupCryptoError):
        list(decrypt_stream(target, _spec()))


def test_decrypt_to_path_matches_stream(tmp_path):
    source = tmp_path / 'a.enc'
    encrypt_stream(_chunks(b'abc'), source, _spec())
    out = tmp_path / 'a.plain'
    size, sha = decrypt_to_path(source, out, _spec())
    assert out.read_bytes() == b'abc'
    assert size == 3
    assert sha == hashlib.sha256(b'abc').hexdigest()


def test_failed_encryption_does_not_leave_partial_artifact(tmp_path):
    target = tmp_path / 'broken.enc'

    def explode():
        yield b'first'
        raise RuntimeError('source failed')

    with pytest.raises(RuntimeError):
        encrypt_stream(explode(), target, _spec())
    assert not target.exists()


def test_parse_key_accepts_hex_and_base64_and_rejects_bad_values():
    assert parse_key(KEY_HEX) == KEY_BYTES
    assert parse_key(base64.urlsafe_b64encode(KEY_BYTES).decode()) == KEY_BYTES
    for bad in ('', 'abc', 'zz' * 32, KEY_HEX[:-2]):
        with pytest.raises(BackupCryptoError):
            parse_key(bad)


def test_parse_key_accepts_pydantic_secret():
    from pydantic import SecretStr

    assert parse_key(SecretStr(KEY_HEX)) == KEY_BYTES


def test_auto_uses_aes_when_age_absent_or_recipient_missing(monkeypatch):
    monkeypatch.setattr(crypto, 'age_available', lambda: False)
    spec = resolve_encryptor(ENCRYPTOR_AUTO, key_value=KEY_HEX, age_recipient='age1xyz')
    assert spec.kind == ENCRYPTOR_AES


def test_auto_prefers_age_when_installed_and_recipient_configured(monkeypatch):
    monkeypatch.setattr(crypto, 'age_available', lambda: True)
    spec = resolve_encryptor(
        ENCRYPTOR_AUTO, key_value=KEY_HEX, age_recipient='age1xyz',
        age_identity='/tmp/id',
    )
    assert spec.kind == ENCRYPTOR_AGE
    assert spec.age_recipient == 'age1xyz'


def test_explicit_age_without_binary_fails_closed(monkeypatch):
    monkeypatch.setattr(crypto, 'age_available', lambda: False)
    with pytest.raises(BackupCryptoError):
        resolve_encryptor(ENCRYPTOR_AGE, age_recipient='age1xyz')


def test_explicit_aes_requires_key():
    with pytest.raises(BackupCryptoError):
        resolve_encryptor(ENCRYPTOR_AES, key_value=None)


def test_decrypt_only_age_spec_does_not_require_recipient():
    spec = EncryptorSpec(ENCRYPTOR_AGE, age_identity='identity.txt')
    assert spec.age_identity == 'identity.txt'


def test_age_available_reports_a_boolean():
    assert isinstance(age_available(), bool)