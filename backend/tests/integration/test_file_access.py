import secrets

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.auth.entities import User
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.files.entities import StoredFile
from app.files.storage import LocalStorage
from app.main import create_app
from app.settings import Settings

PASSWORD = secrets.token_urlsafe(20)


@pytest.fixture
async def files_app(tmp_path):
    from cryptography.fernet import Fernet

    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "files.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        file_root=tmp_path / 'files',
        max_file_bytes=1024,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            for username in ('alice', 'bob'):
                db.add(User(organization_id='org_default', username=username, status=1,
                            password_hash=hash_password(PASSWORD)))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test'
        ) as client:
            yield client, database, settings, tmp_path / 'files'


async def login(client, username):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def upload(client, headers, name='你好.txt', content=b'hello world'):
    return await client.post(
        '/api/v1/aigc/oss/upload', headers=headers,
        files={'file': (name, content, 'text/plain')},
    )


async def test_upload_returns_upstream_shape_and_owner_only_access(files_app):
    client, database, _, root = files_app
    alice = await login(client, 'alice')
    bob = await login(client, 'bob')

    response = await upload(client, alice, content='你好世界'.encode())
    assert response.status_code == 200, response.text
    data = response.json()['data']
    assert data['originalFilename'] == '你好.txt'
    assert data['contentType'] == 'text/plain'
    assert data['ext'] == 'txt'
    assert data['size'] == len('你好世界'.encode())
    assert data['platform'] == 'LOCAL'
    assert data['filename'].endswith('你好.txt')
    assert data['id'] and data['url'].startswith('/api/v1/aigc/oss/')
    assert 'createTime' in data and 'updateTime' in data
    file_id = data['id']

    content = await client.get(f'/api/v1/aigc/oss/{file_id}/content', headers=alice)
    assert content.status_code == 200
    assert content.content == '你好世界'.encode()
    assert content.headers['content-type'].startswith('text/plain')

    # Bob cannot read another user's private file through authenticated endpoints.
    assert (await client.get(f'/api/v1/aigc/oss/{file_id}', headers=bob)).status_code == 403
    assert (await client.get(f'/api/v1/aigc/oss/{file_id}/content', headers=bob)).status_code == 403
    listed = (await client.get('/api/v1/aigc/oss', headers=bob)).json()['data']
    assert listed == []
    assert (await client.get('/api/v1/aigc/oss', headers=alice)).json()['data'][0]['id'] == file_id

    # A signed preview URL is a short-lived capability and works without the platform token.
    signed = data['url']
    preview = await client.get(signed)
    assert preview.status_code == 200
    assert preview.content == '你好世界'.encode()
    assert 'inline' in preview.headers['content-disposition']

    assert (await client.delete(f'/api/v1/aigc/oss/{file_id}', headers=alice)).json()['data'] is True
    assert (await client.get(f'/api/v1/aigc/oss/{file_id}/content', headers=alice)).status_code == 404
    async with database.sessions() as db:
        row = await db.get(StoredFile, file_id)
        assert row.revoked_at is not None
        assert await db.scalar(select(func.count()).select_from(StoredFile)) == 1


async def test_expired_signature_and_revoked_file_cannot_download(files_app):
    client, _, settings, _ = files_app
    alice = await login(client, 'alice')
    data = (await upload(client, alice)).json()['data']
    service = client._transport.app.state.file_service

    expired = service.signed_url(
        data['id'], 'org_default',
        now=service.now_ms() - settings.file_url_ttl_seconds * 1000 - 1,
    )
    assert (await client.get(expired)).status_code == 403
    tampered = data['url'].replace('signature=', 'signature=00')
    assert (await client.get(tampered)).status_code == 403
    # Unknown ids get the same 403 as bad signatures, so existence is not probeable.
    assert (await client.get(service.signed_url('file_missing', 'org_default'))).status_code == 403

    assert (await client.delete(f'/api/v1/aigc/oss/{data["id"]}', headers=alice)).status_code == 200
    revoked = service.signed_url(data['id'], 'org_default')
    assert (await client.get(revoked)).status_code == 404


async def test_signature_for_another_organization_is_rejected(files_app):
    client, _, _, _ = files_app
    alice = await login(client, 'alice')
    data = (await upload(client, alice)).json()['data']
    service = client._transport.app.state.file_service

    # A URL signed under another tenant's id must not unlock this tenant's file.
    foreign = service.signed_url(data['id'], 'org_other')
    assert (await client.get(foreign)).status_code == 403
    assert (await client.get(service.signed_url(data['id'], 'org_default'))).status_code == 200


async def test_oversize_upload_is_rejected_and_temp_file_cleaned(files_app):
    client, database, settings, root = files_app
    alice = await login(client, 'alice')

    too_big = b'x' * (settings.max_file_bytes + 1)
    response = await upload(client, alice, name='big.bin', content=too_big)
    assert response.status_code == 413, response.text
    assert response.json()['code'] == 'FILE_413'
    assert list(root.glob('*')) == []
    async with database.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(StoredFile)) == 0

    assert (await upload(client, alice, name='empty.txt', content=b'')).status_code == 400


async def test_object_keys_are_server_generated_and_confined(files_app):
    client, _, _, root = files_app
    alice = await login(client, 'alice')
    response = await upload(client, alice, name='../../escape.txt', content=b'payload')
    assert response.status_code == 200, response.text
    data = response.json()['data']
    assert data['originalFilename'] == 'escape.txt'
    assert '/' not in data['filename'] and '\\' not in data['filename']
    stored = list(root.iterdir())
    assert len(stored) == 1
    assert stored[0].resolve().parent == root.resolve()

    storage = LocalStorage(root)
    for key in ('../outside', 'a/b', 'a\\b', '', '.', '..'):
        with pytest.raises(ValueError):
            storage.path_for(key)


async def test_missing_signing_key_fails_closed(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "nokey.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        file_root=tmp_path / 'files',
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test'
        ) as client:
            admin = {'Authorization': (await client.post('/api/v1/auth/login', json={
                'username': 'admin', 'password': PASSWORD,
            })).json()['data']['tokenValue']}
            response = await upload(client, admin, content=b'payload')
            assert response.status_code == 500
            assert response.json()['code'] == 'FILE_SIGNING_NOT_CONFIGURED'
            assert list((tmp_path / 'files').glob('*')) == []
