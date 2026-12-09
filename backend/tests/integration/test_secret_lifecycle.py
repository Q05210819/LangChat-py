"""Wave C: ``secret_audit --fix`` must compare an existing credential before reusing it.

The previous fixer assumed an existing credential held the plaintext found in the
configuration column. These tests prove it now decrypts first: a matching value is
reused, a different value or an undecryptable ciphertext leaves the row untouched and is
reported under a distinct reason code. Every value here is a fake fixture, and the CLI
capture asserts that neither plaintext nor ciphertext reaches stdout/stderr.
"""

import argparse
import json

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select

import app.main  # noqa: F401  registers every ORM module for Base.metadata.create_all
from app.a2a.entities import A2APeer
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.entities import Account, Credential, Organization, User
from app.connectors.entities import CustomTool, OpenApiConnector
from app.connectors.service import credential_purpose
from app.db import Base, Database
from app.settings import Settings
from app.tenancy.secret_audit import (
    CREDENTIAL_UNDECRYPTABLE,
    CREDENTIAL_VALUE_MISMATCH,
    a2a_credential_purpose,
    fix_secrets,
)
from app.tenancy.secret_audit import _main_async as fix_main_async

ORG = 'org_lifecycle'
CONNECTOR_SECRET = 'fake-operator-secret'
A2A_SECRET = 'fake-user:fake-pass'
STALE_SECRET = 'fake-stale-secret'
KINDS = ('connector', 'custom_tool', 'a2a')

TABLE = {
    'connector': 'aigc_openapi_connector',
    'custom_tool': 'aigc_custom_tool',
    'a2a': 'aigc_a2a_peer',
}
MODEL = {
    'connector': OpenApiConnector,
    'custom_tool': CustomTool,
    'a2a': A2APeer,
}
ROW_ID = {
    'connector': 'conn-life',
    'custom_tool': 'tool-life',
    'a2a': 'peer-life',
}


def _secret(kind: str) -> str:
    return A2A_SECRET if kind == 'a2a' else CONNECTOR_SECRET


def _purpose(kind: str) -> str:
    if kind == 'a2a':
        return a2a_credential_purpose(ROW_ID[kind])
    return credential_purpose(ROW_ID[kind])


def _row(kind: str, credential_id: str | None):
    if kind == 'connector':
        return OpenApiConnector(
            id=ROW_ID[kind], organization_id=ORG, owner_id='user-life', name='conn',
            base_url='https://example.invalid',
            spec_json=json.dumps({'components': {'securitySchemes': {
                'key': {'type': 'apiKey', 'apiKeyValue': CONNECTOR_SECRET},
            }}}),
            credential_id=credential_id,
        )
    if kind == 'custom_tool':
        return CustomTool(
            id=ROW_ID[kind], organization_id=ORG, owner_id='user-life', name='tool',
            http_method='POST', url_template='https://example.invalid/tool',
            parameters_json=json.dumps({'type': 'object', 'properties': {
                'apiKey': {'type': 'string', 'default': CONNECTOR_SECRET},
            }}),
        )
    return A2APeer(
        id=ROW_ID[kind], organization_id=ORG, owner_id='user-life', name='peer',
        card_url=f'https://{A2A_SECRET}@example.invalid/card',
        interface_url=f'https://{A2A_SECRET}@example.invalid/api',
        credential_id=credential_id,
    )


def _snapshot(kind: str, row) -> tuple:
    if kind == 'connector':
        return (row.spec_json, row.credential_id)
    if kind == 'custom_tool':
        return (row.parameters_json,)
    return (row.card_url, row.interface_url, row.credential_id)


async def _make_stack(tmp_path, name: str):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / name}',
        encryption_keys=SecretStr(f'v2:{Fernet.generate_key().decode()}'),
        encryption_active_version='v2',
    )
    database = Database(settings)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return database, settings


async def _seed_org(db) -> None:
    db.add(Organization(id=ORG, name=ORG, slug=ORG))
    await db.flush()
    db.add(Account(id='acct-life', email='lifecycle@example.invalid',
                   password_hash='fixture-not-a-real-hash'))
    await db.flush()
    db.add(User(id='user-life', organization_id=ORG, username='life',
                account_id='acct-life'))
    await db.flush()


async def _seed_row(
    db, settings: Settings, kind: str, *, stored_value: str, key_version: str = 'v2',
) -> str:
    """Store one credential and the configuration row that references/uses it.

    Returns the ciphertext so callers can assert it never reaches the CLI output.
    """
    ciphertext = CredentialService(settings).encrypt(stored_value).ciphertext
    db.add(Credential(
        id='cred-life', organization_id=ORG, purpose=_purpose(kind),
        ciphertext=ciphertext, key_version=key_version,
    ))
    await db.flush()
    # Custom tools look their credential up by purpose; connector/A2A rows point at it.
    db.add(_row(kind, 'cred-life' if kind != 'custom_tool' else None))
    await db.flush()
    return ciphertext


async def _read_credentials(db) -> list[Credential]:
    return list(await db.scalars(select(Credential)))


@pytest.mark.parametrize('kind', KINDS)
async def test_fix_reuses_credential_only_when_value_matches(tmp_path, kind):
    database, settings = await _make_stack(tmp_path, f'match-{kind}.db')
    try:
        async with database.sessions.begin() as db:
            await _seed_org(db)
            await _seed_row(db, settings, kind, stored_value=_secret(kind))

        report = await fix_secrets(settings, database)

        assert report.failed == 0
        assert report.migrated == {TABLE[kind]: 1}
        assert report.skipped == {}
        async with database.sessions() as db:
            rows = await _read_credentials(db)
            row = await db.get(MODEL[kind], ROW_ID[kind])
            stored = await db.get(Credential, 'cred-life')
        assert len(rows) == 1, 'a matching credential must be reused, not duplicated'
        assert CredentialService(settings).decrypt(
            EncryptedSecret(stored.ciphertext, stored.key_version)
        ) == _secret(kind)
        if kind == 'custom_tool':
            assert row.parameters_json.count('$credential') == 1
            assert CONNECTOR_SECRET not in row.parameters_json
        else:
            assert row.credential_id == 'cred-life'
        if kind == 'connector':
            assert CONNECTOR_SECRET not in row.spec_json
            scheme = json.loads(row.spec_json)['components']['securitySchemes']['key']
            assert scheme['apiKeyValue'] == {'$credential': 'cred-life'}
        if kind == 'a2a':
            assert '@' not in row.card_url and '@' not in row.interface_url
            assert row.card_url == 'https://example.invalid/card'
    finally:
        await database.close()


@pytest.mark.parametrize('kind', KINDS)
async def test_fix_refuses_mismatched_credential_and_leaves_row_untouched(
    tmp_path, kind, capsys,
):
    database, settings = await _make_stack(tmp_path, f'mismatch-{kind}.db')
    try:
        async with database.sessions.begin() as db:
            await _seed_org(db)
            ciphertext = await _seed_row(db, settings, kind, stored_value=STALE_SECRET)
        async with database.sessions() as db:
            before = _snapshot(kind, await db.get(MODEL[kind], ROW_ID[kind]))

        report = await fix_secrets(settings, database)

        assert report.migrated == {}
        assert report.skipped == {TABLE[kind]: {CREDENTIAL_VALUE_MISMATCH: 1}}
        assert report.failed == 1
        async with database.sessions() as db:
            after = _snapshot(kind, await db.get(MODEL[kind], ROW_ID[kind]))
            rows = await _read_credentials(db)
            stored = await db.get(Credential, 'cred-life')
        assert after == before, 'a mismatch must not rewrite the configuration row'
        assert len(rows) == 1, 'a mismatch must not store the operator plaintext'
        assert CredentialService(settings).decrypt(
            EncryptedSecret(stored.ciphertext, stored.key_version)
        ) == STALE_SECRET

        rc = await fix_main_async(
            argparse.Namespace(fix=True), settings, Database(settings),
        )
        captured = capsys.readouterr()
        assert rc == 1
        assert CREDENTIAL_VALUE_MISMATCH in captured.out
        for value in (_secret(kind), STALE_SECRET, ciphertext):
            assert value not in captured.out + captured.err
    finally:
        await database.close()


@pytest.mark.parametrize('kind', KINDS)
async def test_fix_refuses_undecryptable_credential_and_leaves_row_untouched(
    tmp_path, kind, capsys,
):
    database, settings = await _make_stack(tmp_path, f'undecryptable-{kind}.db')
    try:
        async with database.sessions.begin() as db:
            await _seed_org(db)
            # The ciphertext was produced with v2 but the row claims an unknown version:
            # exactly the shape a lost/rotated key ring leaves behind.
            ciphertext = await _seed_row(
                db, settings, kind, stored_value=_secret(kind), key_version='v9',
            )
        async with database.sessions() as db:
            before = _snapshot(kind, await db.get(MODEL[kind], ROW_ID[kind]))

        report = await fix_secrets(settings, database)

        assert report.migrated == {}
        assert report.skipped == {TABLE[kind]: {CREDENTIAL_UNDECRYPTABLE: 1}}
        assert report.failed == 1
        async with database.sessions() as db:
            after = _snapshot(kind, await db.get(MODEL[kind], ROW_ID[kind]))
            rows = await _read_credentials(db)
        assert after == before, 'an undecryptable credential must not be replaced'
        assert len(rows) == 1, 'the operator plaintext must not be stored as a new value'

        rc = await fix_main_async(
            argparse.Namespace(fix=True), settings, Database(settings),
        )
        captured = capsys.readouterr()
        assert rc == 1
        assert CREDENTIAL_UNDECRYPTABLE in captured.out
        for value in (_secret(kind), ciphertext):
            assert value not in captured.out + captured.err
    finally:
        await database.close()