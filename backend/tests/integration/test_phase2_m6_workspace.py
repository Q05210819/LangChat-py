"""M6 WS7 acceptance: conversation workspaces, their logical file tree, artifact events and
signed, authorization-checked downloads.

Everything runs against a real SQLite file, the real ``FileService``/local storage and the
real resource-authorization layer. No external object store is required.
"""

import json
import secrets

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select

import app.runtime.entities  # noqa: F401  registers aigc_conversation/aigc_run for create_all
import app.workspace.entities  # noqa: F401
from app.auth.entities import User
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.main import create_app
from app.runtime.entities import Run, RunEventRow
from app.settings import Settings

PASSWORD = secrets.token_urlsafe(20)


@pytest.fixture
async def ws_app(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "workspace.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        file_root=tmp_path / 'files',
        max_file_bytes=2048,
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
            yield client, database


async def login(client, username):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def create_workspace(client, headers, name='默认工作空间', conversation_id=None):
    response = await client.post('/api/v1/aigc/workspaces', headers=headers, json={
        'name': name, 'conversationId': conversation_id,
    })
    assert response.status_code == 200, response.text
    return response.json()['data']


async def upload_file(client, headers, workspace_id, *, name='hello.txt', content=b'hello',
                      path='hello.txt', kind='INPUT', run_id=None):
    data = {'path': path, 'kind': kind}
    if run_id:
        data['runId'] = run_id
    return await client.post(
        f'/api/v1/aigc/workspaces/{workspace_id}/files', headers=headers,
        files={'file': (name, content, 'text/plain')}, data=data,
    )


async def test_workspace_crud_tree_upload_delete_and_signed_download(ws_app):
    client, _ = ws_app
    alice = await login(client, 'alice')

    workspace = await create_workspace(client, alice)
    assert workspace['name'] == '默认工作空间'
    assert workspace['status'] == 'ACTIVE'
    assert workspace['ownerId']

    listed = (await client.get('/api/v1/aigc/workspaces', headers=alice)).json()['data']
    assert [item['id'] for item in listed] == [workspace['id']]

    response = await upload_file(
        client, alice, workspace['id'], content='你好'.encode(), path='notes/a.txt',
        name='a.txt',
    )
    assert response.status_code == 200, response.text
    entry = response.json()['data']
    assert entry['path'] == 'notes/a.txt'
    assert entry['kind'] == 'INPUT'
    assert entry['url'].startswith('/api/v1/aigc/oss/')
    # The DTO never leaks the OSS object key / server path.
    assert 'objectKey' not in entry and 'filename' not in entry
    assert '/' not in entry['name']

    tree = (await client.get(
        f"/api/v1/aigc/workspaces/{workspace['id']}/files", headers=alice,
    )).json()['data']
    assert [item['path'] for item in tree] == ['notes/a.txt']

    prefix = (await client.get(
        f"/api/v1/aigc/workspaces/{workspace['id']}/files",
        headers=alice, params={'pathPrefix': 'notes/'},
    )).json()['data']
    assert [item['path'] for item in prefix] == ['notes/a.txt']
    none = (await client.get(
        f"/api/v1/aigc/workspaces/{workspace['id']}/files",
        headers=alice, params={'pathPrefix': 'other/'},
    )).json()['data']
    assert none == []

    # Signed URL works without the platform token, and expires/revokes safely.
    preview = await client.get(entry['url'])
    assert preview.status_code == 200
    assert preview.content == '你好'.encode()

    deleted = await client.delete(
        f"/api/v1/aigc/workspaces/{workspace['id']}/files/{entry['id']}", headers=alice,
    )
    assert deleted.json()['data'] is True
    empty = (await client.get(
        f"/api/v1/aigc/workspaces/{workspace['id']}/files", headers=alice,
    )).json()['data']
    assert empty == []
    # Revoked signed URL no longer serves bytes.
    assert (await client.get(entry['url'])).status_code == 404


async def test_workspace_cross_owner_and_path_traversal_denied(ws_app):
    client, _ = ws_app
    alice = await login(client, 'alice')
    bob = await login(client, 'bob')
    workspace = await create_workspace(client, alice)
    upload = await upload_file(client, alice, workspace['id'], path='secret.txt')
    assert upload.status_code == 200, upload.text

    # Bob is neither owner nor a department member: every access path is denied.
    assert (await client.get('/api/v1/aigc/workspaces', headers=bob)).json()['data'] == []
    assert (await client.get(
        f"/api/v1/aigc/workspaces/{workspace['id']}/files", headers=bob,
    )).status_code == 403
    assert (await upload_file(client, bob, workspace['id'], path='x.txt')).status_code == 403
    assert (await client.delete(
        f"/api/v1/aigc/workspaces/{workspace['id']}/files/nope", headers=bob,
    )).status_code == 403

    # Path traversal is rejected before any row is created.
    traversal = await upload_file(client, alice, workspace['id'], path='../../etc/passwd')
    assert traversal.status_code == 400, traversal.text
    assert traversal.json()['code'] == 'WORKSPACE_PATH_INVALID'
    tree = (await client.get(
        f"/api/v1/aigc/workspaces/{workspace['id']}/files", headers=alice,
    )).json()['data']
    assert [item['path'] for item in tree] == ['secret.txt']


async def test_artifact_upload_emits_artifact_created_event(ws_app):
    client, database = ws_app
    alice = await login(client, 'alice')
    async with database.sessions.begin() as db:
        user = await db.scalar(select(User).where(User.username == 'alice'))
        run = Run(organization_id='org_default', principal_id=user.id, status='RUNNING')
        db.add(run)
        await db.flush()
        run_id = run.id

    workspace = await create_workspace(client, alice)
    response = await upload_file(
        client, alice, workspace['id'], path='out/result.png', name='result.png',
        content=b'\x89PNG', kind='ARTIFACT', run_id=run_id,
    )
    assert response.status_code == 200, response.text
    entry = response.json()['data']
    assert entry['kind'] == 'ARTIFACT'
    assert entry['runId'] == run_id

    async with database.sessions.begin() as db:
        events = list(await db.scalars(select(RunEventRow).where(
            RunEventRow.run_id == run_id,
        )))
    assert [e.type for e in events] == ['artifact.created']
    payload = json.loads(events[0].payload)
    assert payload['filename'] == 'result.png'
    assert payload['mimeType'] == 'text/plain'
    assert payload['fileId']
    # No private content or object key in the event payload.
    assert set(payload) == {'fileId', 'filename', 'mimeType'}
    assert 'objectKey' not in payload

    # An ARTIFACT without a run is rejected rather than recorded silently.
    missing = await upload_file(
        client, alice, workspace['id'], path='out/orphan.txt', kind='ARTIFACT',
    )
    assert missing.status_code == 400
    assert missing.json()['code'] == 'WORKSPACE_ARTIFACT_RUN_REQUIRED'


async def test_upload_size_limit_and_reference_existing_oss_file(ws_app):
    client, _ = ws_app
    alice = await login(client, 'alice')
    workspace = await create_workspace(client, alice)

    # Oversized upload is rejected by the size guard.
    big = await upload_file(client, alice, workspace['id'], content=b'x' * 4096)
    assert big.status_code == 413
    assert big.json()['code'] == 'FILE_413'

    # Register an already-uploaded OSS object as a workspace file by reference.
    oss = await client.post(
        '/api/v1/aigc/oss/upload', headers=alice,
        files={'file': ('shared.txt', b'data', 'text/plain')},
    )
    assert oss.status_code == 200, oss.text
    oss_id = oss.json()['data']['id']
    created = await client.post(
        f"/api/v1/aigc/workspaces/{workspace['id']}/files", headers=alice,
        json={'fileId': oss_id, 'path': 'ref/shared.txt'},
    )
    assert created.status_code == 200, created.text
    entry = created.json()['data']
    assert entry['path'] == 'ref/shared.txt'
    assert entry['size'] == 4

    # Registering the same path twice fails without creating a duplicate row.
    duplicate = await client.post(
        f"/api/v1/aigc/workspaces/{workspace['id']}/files", headers=alice,
        json={'fileId': oss_id, 'path': 'ref/shared.txt'},
    )
    assert duplicate.status_code == 400
    assert duplicate.json()['code'] == 'WORKSPACE_FILE_EXISTS'
