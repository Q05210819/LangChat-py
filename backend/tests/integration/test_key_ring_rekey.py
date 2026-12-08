"""M1 acceptance: versioned key ring, re-encryption CLI semantics and plaintext repair.

All keys and plaintexts here are generated per test. Assertions never print them; reports
are only inspected for counts and version labels, which is exactly the contract the CLIs
promise to operators.
"""

import json

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr, ValidationError

import app.main  # noqa: F401  loads every ORM module so Base.metadata is complete
from app.a2a.entities import A2APeer
from app.analysis.entities import Datasource, QueryReview
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.entities import Account, Credential, Organization, User
from app.connectors.entities import CustomTool, OpenApiConnector
from app.db import Base, Database
from app.governance.entities import ContentCheck
from app.settings import Settings, parse_key_ring
from app.tenancy.rekey import rekey_secrets
from app.tenancy.secret_audit import fix_secrets

ORG = 'org_keyring'


def _settings(tmp_path, *, keys: str, active: str, name: str = 'keyring.db') -> Settings:
    return Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / name}',
        encryption_keys=SecretStr(keys),
        encryption_active_version=active,
    )


def _plain_master(key: str) -> Settings:
    return Settings(_env_file=None, encryption_master_key=SecretStr(key))


# -- key-ring configuration ----------------------------------------------------------


def test_key_ring_parses_multiple_versions_and_trims_whitespace():
    first, second = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    ring = parse_key_ring(f' v1:{first} , v2:{second} ')
    assert list(ring) == ['v1', 'v2']
    assert ring['v1'] == first and ring['v2'] == second


@pytest.mark.parametrize(
    ('raw', 'message'),
    [
        ('', '为空'),
        (',v1:key', '第 1 项为空'),
        ('v1', '应为 version:key'),
        (':key', '应为 version:key'),
        ('v1:', '应为 version:key'),
        ('bad version:key', '版本号不合法'),
        ('v1:a,v1:b', '重复'),
    ],
)
def test_key_ring_rejects_malformed_input(raw, message):
    with pytest.raises(ValueError, match=message):
        parse_key_ring(raw)
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, encryption_keys=SecretStr(raw))


def test_legacy_master_key_is_treated_as_its_key_version():
    key = Fernet.generate_key().decode()
    default = _plain_master(key)
    assert list(default.encryption_key_ring) == ['v1']
    assert default.active_encryption_version == 'v1'

    labelled = Settings(
        _env_file=None,
        encryption_master_key=SecretStr(key),
        encryption_key_version='legacy',
    )
    assert list(labelled.encryption_key_ring) == ['legacy']
    assert labelled.active_encryption_version == 'legacy'


def test_ring_and_legacy_master_key_are_mutually_exclusive():
    key = Fernet.generate_key().decode()
    with pytest.raises(ValidationError, match='不能同时配置'):
        Settings(
            _env_file=None,
            encryption_keys=SecretStr(f'v1:{key}'),
            encryption_master_key=SecretStr(key),
        )


def test_active_version_must_exist_in_ring():
    key = Fernet.generate_key().decode()
    with pytest.raises(ValidationError, match='必须存在于'):
        Settings(
            _env_file=None,
            encryption_keys=SecretStr(f'v1:{key}'),
            encryption_active_version='v2',
        )
    with pytest.raises(ValidationError, match='未配置加密密钥环'):
        Settings(_env_file=None, encryption_active_version='v1')


# -- CredentialService selection ------------------------------------------------------


def test_decrypt_uses_row_version_and_encrypt_uses_active_version():
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    old_service = Settings(
        _env_file=None,
        encryption_keys=SecretStr(f'v1:{old}'),
        encryption_active_version='v1',
    )
    stored = CredentialService(old_service).encrypt('secret-value')

    rotated = Settings(
        _env_file=None,
        encryption_keys=SecretStr(f'v1:{old},v2:{new}'),
        encryption_active_version='v2',
    )
    service = CredentialService(rotated)

    # Old ciphertext still decrypts even after the active version moved on.
    assert service.decrypt(stored) == 'secret-value'
    fresh = service.encrypt('new-value')
    assert fresh.key_version == 'v2'
    assert service.decrypt(fresh) == 'new-value'


def test_unknown_key_version_error_names_only_the_version():
    key = Fernet.generate_key().decode()
    service = CredentialService(
        Settings(
            _env_file=None,
            encryption_keys=SecretStr(f'v1:{key}'),
            encryption_active_version='v1',
        )
    )
    secret = service.encrypt('value')
    with pytest.raises(ValueError) as info:
        service.decrypt(EncryptedSecret(secret.ciphertext, 'v9'))
    message = str(info.value)
    assert '未知密钥版本 v9' in message
    assert key not in message
    assert secret.ciphertext not in message
    with pytest.raises(ValueError, match='未知密钥版本 v9'):
        service.encrypt('value', version='v9')


# -- rekey ---------------------------------------------------------------------------


async def _make_db(tmp_path, *, name: str = 'rekey.db') -> tuple[Database, Settings, str, str]:
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    settings = _settings(tmp_path, keys=f'v1:{old},v2:{new}', active='v2', name=name)
    database = Database(settings)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return database, settings, old, new


async def _seed_org(db) -> None:
    db.add(Organization(id=ORG, name=ORG, slug=ORG))
    await db.flush()
    db.add(Account(id='acct-1', email='owner@example.invalid',
                   password_hash='fixture-not-a-real-hash'))
    db.add(User(id='user-1', organization_id=ORG, username='owner', account_id='acct-1'))


async def _seed_old_rows(settings: Settings, database: Database) -> dict[str, str]:
    old_service = CredentialService(
        Settings(
            _env_file=None,
            encryption_keys=settings.encryption_keys,
            encryption_active_version='v1',
        )
    )
    plaintexts = {
        'credential': 'provider-key-value',
        'query': '{"tenant_id":"t-1"}',
        'content': 'text held for review',
    }
    async with database.sessions.begin() as db:
        await _seed_org(db)
        db.add(Datasource(id='ds-old', organization_id=ORG, name='ds', db_type='sqlite'))
        await db.flush()
        db.add(Credential(
            id='cred-old', organization_id=ORG, purpose='test-provider',
            ciphertext=old_service.encrypt(plaintexts['credential']).ciphertext,
            key_version='v1',
        ))
        db.add(QueryReview(
            id='qr-old', organization_id=ORG, datasource_id='ds-old', requester_id='user-1',
            status='PENDING', risk_reasons_json='[]',
            sql_template_with_bind_names='SELECT :tenant_id',
            sql_hash='a' * 64,
            bind_params_ciphertext=old_service.encrypt(plaintexts['query']).ciphertext,
            bind_params_key_version='v1',
        ))
        db.add(ContentCheck(
            id='cc-old', organization_id=ORG, direction='INPUT', category='policy',
            provider='local', action='FLAG', status='PENDING', content_hash='b' * 64,
            payload_ciphertext=old_service.encrypt(plaintexts['content']).ciphertext,
            payload_key_version='v1',
        ))
    return plaintexts


async def _read_versions(database: Database) -> dict[str, tuple[str, str]]:
    async with database.sessions() as db:
        credential = await db.get(Credential, 'cred-old')
        query = await db.get(QueryReview, 'qr-old')
        content = await db.get(ContentCheck, 'cc-old')
        return {
            'credentials': (credential.ciphertext, credential.key_version),
            'aigc_query_review': (query.bind_params_ciphertext, query.bind_params_key_version),
            'aigc_content_check': (content.payload_ciphertext, content.payload_key_version),
        }


async def test_rekey_dry_run_only_counts_and_changes_nothing(tmp_path):
    database, settings, _, _ = await _make_db(tmp_path, name='dryrun.db')
    try:
        await _seed_old_rows(settings, database)
        before = await _read_versions(database)

        report = await rekey_secrets(
            settings, database, from_version='v1', to_version='v2', dry_run=True,
        )

        assert report.dry_run is True
        assert {name: stats['affected'] for name, stats in report.tables.items()} == {
            'credentials': 1, 'aigc_query_review': 1, 'aigc_content_check': 1,
        }
        assert all(stats['updated'] == 0 for stats in report.tables.values())
        assert await _read_versions(database) == before
    finally:
        await database.close()


async def test_rekey_moves_all_rows_and_is_idempotent(tmp_path):
    database, settings, _, _ = await _make_db(tmp_path, name='rekey.db')
    try:
        plaintexts = await _seed_old_rows(settings, database)

        first = await rekey_secrets(
            settings, database, from_version='v1', to_version='v2', batch_size=1,
        )
        assert first.failed == 0
        assert first.verified == 3
        assert {
            name: (stats['affected'], stats['updated'])
            for name, stats in first.tables.items()
        } == {
            'credentials': (1, 1),
            'aigc_query_review': (1, 1),
            'aigc_content_check': (1, 1),
        }

        service = CredentialService(settings)
        async with database.sessions() as db:
            credential = await db.get(Credential, 'cred-old')
            query = await db.get(QueryReview, 'qr-old')
            content = await db.get(ContentCheck, 'cc-old')
        assert credential.key_version == query.bind_params_key_version == 'v2'
        assert content.payload_key_version == 'v2'
        assert service.decrypt(
            EncryptedSecret(credential.ciphertext, credential.key_version)
        ) == plaintexts['credential']
        assert service.decrypt(
            EncryptedSecret(query.bind_params_ciphertext, query.bind_params_key_version)
        ) == plaintexts['query']
        assert service.decrypt(
            EncryptedSecret(content.payload_ciphertext, content.payload_key_version)
        ) == plaintexts['content']

        second = await rekey_secrets(
            settings, database, from_version='v1', to_version='v2', batch_size=1,
        )
        assert second.failed == 0
        assert second.verified == 0
        assert all(stats['affected'] == 0 for stats in second.tables.values())
        assert all(stats['updated'] == 0 for stats in second.tables.values())
    finally:
        await database.close()


async def test_rekey_rejects_versions_outside_the_ring(tmp_path):
    database, settings, _, _ = await _make_db(tmp_path, name='badring.db')
    try:
        with pytest.raises(ValueError, match='--to 指定的密钥版本不在当前密钥环中：v9'):
            await rekey_secrets(settings, database, from_version='v1', to_version='v9')
        with pytest.raises(ValueError, match='不能相同'):
            await rekey_secrets(settings, database, from_version='v1', to_version='v1')
    finally:
        await database.close()


# -- secret_audit --fix --------------------------------------------------------------


async def test_secret_fix_migrates_plaintext_config_and_is_idempotent(tmp_path):
    database, settings, _, _ = await _make_db(tmp_path, name='fix.db')
    secret = 'sk-abcdefghijklmnop123456'
    try:
        async with database.sessions.begin() as db:
            await _seed_org(db)
            await db.flush()
            db.add(OpenApiConnector(
                id='conn-1', organization_id=ORG, owner_id='user-1', name='conn',
                base_url='https://example.com',
                spec_json=json.dumps({
                    'components': {
                        'securitySchemes': {'key': {'type': 'apiKey', 'apiKeyValue': secret}},
                    },
                }),
            ))
            db.add(CustomTool(
                id='tool-1', organization_id=ORG, owner_id='user-1', name='tool',
                http_method='POST', url_template='https://example.com/tool',
                parameters_json=json.dumps({
                    'type': 'object',
                    'properties': {'apiKey': {'type': 'string', 'default': secret}},
                }),
            ))
            db.add(A2APeer(
                id='peer-1', organization_id=ORG, owner_id='user-1', name='peer',
                card_url='https://user:pass@example.com/card',
                interface_url='https://user:pass@example.com/api',
            ))

        report = await fix_secrets(settings, database)
        assert report.failed == 0
        assert report.migrated == {
            'aigc_openapi_connector': 1, 'aigc_custom_tool': 1, 'aigc_a2a_peer': 1,
        }

        service = CredentialService(settings)
        async with database.sessions() as db:
            connector = await db.get(OpenApiConnector, 'conn-1')
            tool = await db.get(CustomTool, 'tool-1')
            peer = await db.get(A2APeer, 'peer-1')
            connector_credential = await db.get(Credential, connector.credential_id)
            tool_credential_row = await service.by_purpose(db, ORG, 'connector:tool-1')
            tool_credential = await db.get(Credential, tool_credential_row.id)
            peer_credential = await db.get(Credential, peer.credential_id)

        assert secret not in connector.spec_json
        assert secret not in tool.parameters_json
        assert '@' not in peer.card_url and '@' not in peer.interface_url
        assert peer.card_url == 'https://example.com/card'
        for row in (connector_credential, tool_credential, peer_credential):
            assert row.key_version == 'v2'
            assert service.decrypt(
                EncryptedSecret(row.ciphertext, row.key_version)
            ) == (secret if row is not peer_credential else 'user:pass')

        again = await fix_secrets(settings, database)
        assert again.migrated == {}
        assert again.failed == 0
        assert again.skipped == {
            'aigc_openapi_connector': {'no-plaintext-secret': 1},
            'aigc_custom_tool': {'no-plaintext-secret': 1},
            'aigc_a2a_peer': {'no-embedded-credential': 1},
        }
    finally:
        await database.close()