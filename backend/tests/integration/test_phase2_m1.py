"""M1 acceptance: prompt templates, CHAT app type, market tabs and department scopes."""

import json
import secrets
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.agents.entities import Agent
from app.analysis.datasources import DatasourceService
from app.analysis.schemas import DatasourceInput
from app.auth.entities import DataScopeGrant, Department, User, UserDepartment
from app.auth.principal import Principal
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.main import create_app
from app.settings import Settings

PASSWORD = secrets.token_urlsafe(20)


@pytest.fixture
async def app_client(tmp_path):
    from cryptography.fernet import Fernet

    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "m1.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            for username in ('alice', 'bob'):
                db.add(User(
                    organization_id='org_default', username=username, status=1,
                    password_hash=hash_password(PASSWORD),
                ))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, database, settings


async def login(client, username):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def user_id(database, username):
    async with database.sessions() as db:
        return await db.scalar(select(User.id).where(User.username == username))


async def create_prompt(client, headers, **overrides):
    payload = {'name': '问候模板', 'content': '你好 {{name}}', 'variables': [
        {'name': 'name', 'type': 'STRING', 'required': True},
    ]}
    payload.update(overrides)
    return await client.post('/api/v1/aigc/prompts', headers=headers, json=payload)


async def test_prompt_revisions_and_typed_interpolation(app_client):
    client, database, _ = app_client
    alice = await login(client, 'alice')

    created = await create_prompt(client, alice)
    assert created.status_code == 200, created.text
    body = created.json()['data']
    prompt_id = body['id']
    assert body['currentRevisionId']
    assert body['content'] == '你好 {{name}}'

    updated = await client.put(
        f'/api/v1/aigc/prompts/{prompt_id}', headers=alice, json={'content': '您好 {{name}}'},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()['data']['content'] == '您好 {{name}}'

    revisions = await client.get(f'/api/v1/aigc/prompts/{prompt_id}/revisions', headers=alice)
    assert revisions.status_code == 200, revisions.text
    rows = revisions.json()['data']
    assert [row['revisionNo'] for row in rows] == [2, 1]
    # The first revision is immutable: its content never changes.
    assert rows[1]['content'] == '你好 {{name}}'

    instantiated = await client.post(
        f'/api/v1/aigc/prompts/{prompt_id}/instantiate',
        headers=alice, json={'variables': {'name': '张三'}},
    )
    assert instantiated.status_code == 200, instantiated.text
    agent = instantiated.json()['data']
    assert agent['appType'] == 'CHAT'
    assert agent['systemPrompt'] == '您好 张三'


async def test_prompt_variable_and_instantiation_validation(app_client):
    client, _, _ = app_client
    alice = await login(client, 'alice')

    bad_name = await create_prompt(client, alice, variables=[
        {'name': '1bad', 'type': 'STRING'},
    ])
    assert bad_name.status_code == 400, bad_name.text

    undeclared = await create_prompt(client, alice, content='{{missing}}', variables=[])
    assert undeclared.status_code == 400, undeclared.text

    illegal = await create_prompt(client, alice, content='{% if x %}', variables=[])
    assert illegal.status_code == 400, illegal.text

    created = await create_prompt(client, alice)
    prompt_id = created.json()['data']['id']
    missing = await client.post(
        f'/api/v1/aigc/prompts/{prompt_id}/instantiate', headers=alice, json={'variables': {}},
    )
    assert missing.status_code == 400, missing.text

    wrong_type = await client.post(
        f'/api/v1/aigc/prompts/{prompt_id}/instantiate',
        headers=alice, json={'variables': {'name': 123}},
    )
    assert wrong_type.status_code == 400, wrong_type.text

    workflow = await client.post(
        f'/api/v1/aigc/prompts/{prompt_id}/instantiate',
        headers=alice, json={'variables': {'name': 'x'}, 'appType': 'WORKFLOW'},
    )
    assert workflow.status_code == 400
    assert workflow.json()['code'] == 'WORKFLOW_REVISION_REQUIRED'


async def test_agent_app_type_create_guard_and_publish_owner_only(app_client):
    client, database, settings = app_client
    alice = await login(client, 'alice')
    bob = await login(client, 'bob')

    for app_type in ('WORKFLOW', 'AGENTIC'):
        response = await client.post('/api/v1/aigc/agents', headers=alice, json={
            'agentName': app_type, 'appType': app_type,
        })
        assert response.status_code == 400
        assert response.json()['code'] == 'WORKFLOW_REVISION_REQUIRED'

    created = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': 'CHAT助手', 'appType': 'CHAT', 'systemPrompt': 'hi',
    })
    assert created.status_code == 200, created.text
    agent_id = (await client.get('/api/v1/aigc/agents', headers=alice)).json()['data'][0]['id']
    assert (await client.get('/api/v1/aigc/agents', headers=alice)).json()['data'][0]['appType'] == 'CHAT'

    published = await client.put(
        f'/api/v1/aigc/agents/{agent_id}', headers=alice, json={'status': 'PUBLISHED'},
    )
    assert published.status_code == 200, published.text
    not_owner = await client.put(
        f'/api/v1/aigc/agents/{agent_id}', headers=bob, json={'status': 'DRAFT'},
    )
    assert not_owner.status_code == 403

    unbublished = await client.put(
        f'/api/v1/aigc/agents/{agent_id}', headers=alice, json={'status': 'DRAFT'},
    )
    assert unbublished.status_code == 200, unbublished.text


async def test_market_app_type_filter(app_client):
    client, database, _ = app_client
    alice = await login(client, 'alice')

    # A workflow row can only exist via a data path, never via the CHAT-only API.
    async with database.sessions.begin() as db:
        db.add(Agent(
            organization_id='org_default', owner_id=await user_id(database, 'alice'),
            agent_name='工作流应用', status='PUBLISHED', visibility='ORG',
            app_type='WORKFLOW',
        ))
    created = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': '聊天应用', 'status': 'PUBLISHED', 'visibility': 'ORG',
    })
    assert created.status_code == 200, created.text

    everything = await client.get('/api/v1/market/agents', headers=alice)
    assert everything.status_code == 200, everything.text
    assert {row['appType'] for row in everything.json()['data']} == {'CHAT', 'WORKFLOW'}

    chat_only = await client.get('/api/v1/market/agents?appType=CHAT', headers=alice)
    assert chat_only.status_code == 200
    assert [row['appType'] for row in chat_only.json()['data']] == ['CHAT']

    invalid = await client.get('/api/v1/market/agents?appType=BOGUS', headers=alice)
    assert invalid.status_code == 400


async def test_department_scope_widens_but_all_does_not_bypass_private(app_client):
    client, database, _ = app_client
    alice_id = await user_id(database, 'alice')
    bob_id = await user_id(database, 'bob')

    root_id, child_id = uuid4().hex, uuid4().hex
    async with database.sessions.begin() as db:
        db.add(Department(
            id=root_id, organization_id='org_default', name='研发中心',
            ancestor_path=f'/{root_id}/', status=1,
        ))
        db.add(Department(
            id=child_id, organization_id='org_default', name='后端组',
            parent_id=root_id, ancestor_path=f'/{root_id}/{child_id}/', status=1,
        ))
        db.add(UserDepartment(user_id=alice_id, department_id=child_id, is_primary=True))
        db.add(UserDepartment(user_id=bob_id, department_id=root_id, is_primary=True))

    alice = await login(client, 'alice')
    bob = await login(client, 'bob')

    created = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': '私有助手', 'visibility': 'PRIVATE', 'status': 'ENABLED',
    })
    assert created.status_code == 200, created.text
    async with database.sessions() as db:
        agent = await db.scalar(select(Agent).where(Agent.owner_id == alice_id))
        assert agent.department_id == child_id

    # No grant: a private agent in another department is invisible.
    assert (await client.get(f'/api/v1/aigc/agents/{agent.id}', headers=bob)).status_code == 403

    # ALL only widens to the phase-1 base; it must not bypass PRIVATE.
    async with database.sessions.begin() as db:
        db.add(DataScopeGrant(
            organization_id='org_default', subject_type='USER', subject_id=bob_id,
            resource_kind='agent', scope_type='ALL',
            creator=bob_id, updater=bob_id,
        ))
    assert (await client.get(f'/api/v1/aigc/agents/{agent.id}', headers=bob)).status_code == 403

    # DEPT_AND_SUB from the root department reaches the child department.
    async with database.sessions.begin() as db:
        grant = await db.scalar(select(DataScopeGrant).where(
            DataScopeGrant.subject_id == bob_id,
        ))
        grant.scope_type = 'DEPT_AND_SUB'
    visible = await client.get(f'/api/v1/aigc/agents/{agent.id}', headers=bob)
    assert visible.status_code == 200, visible.text
    listed = await client.get('/api/v1/aigc/agents', headers=bob)
    assert any(row['id'] == agent.id for row in listed.json()['data'])


async def test_datasource_create_records_owner_and_department(app_client):
    _, database, settings = app_client
    alice_id = await user_id(database, 'alice')
    dept_id = uuid4().hex
    async with database.sessions.begin() as db:
        db.add(Department(
            id=dept_id, organization_id='org_default', name='数据组',
            ancestor_path=f'/{dept_id}/', status=1,
        ))
        db.add(UserDepartment(user_id=alice_id, department_id=dept_id, is_primary=True))

    principal = Principal(
        kind='USER', subject_id=alice_id, organization_id='org_default',
        user_id=alice_id, permissions=frozenset(),
    )
    service = DatasourceService(settings)
    async with database.sessions.begin() as db:
        row = await service.create(db, principal, DatasourceInput(
            name='本地库', db_type='POSTGRESQL', host='localhost', database_name='demo',
        ))
        assert row.owner_id == alice_id
        assert row.department_id == dept_id
