import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.auth.credentials import CredentialService
from app.settings import Settings


def cipher():
    return CredentialService(Settings(_env_file=None, encryption_master_key=SecretStr(
        Fernet.generate_key().decode()
    )))


def test_credentials_roundtrip_wrong_key_blank_keep_and_explicit_clear():
    service = cipher()
    secret = service.encrypt('provider-secret-你好')
    assert secret.ciphertext != 'provider-secret-你好'
    assert service.decrypt(secret) == 'provider-secret-你好'
    assert 'provider-secret' not in repr(secret)
    assert service.update(secret, None) == secret
    assert service.update(secret, '') == secret
    assert service.update(secret, '', clear=True) is None
    assert service.decrypt(service.update(secret, 'rotated')) == 'rotated'
    with pytest.raises(ValueError, match='解密'):
        cipher().decrypt(secret)
    with pytest.raises(ValueError):
        service.update(secret, 'ambiguous', clear=True)


def test_master_key_must_be_configured_and_valid():
    with pytest.raises(ValueError, match='主密钥'):
        CredentialService(Settings(_env_file=None)).encrypt('secret')
    with pytest.raises(ValueError, match='主密钥'):
        CredentialService(Settings(_env_file=None, encryption_master_key=SecretStr('invalid')))
