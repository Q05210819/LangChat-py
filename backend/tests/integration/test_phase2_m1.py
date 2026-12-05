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
from app.api.errors import PlatformError
from app.auth.data_scope import visible_predicate
from app.auth.entities import DataScopeGrant, Department, User, UserDepartment
from app.auth.policy import ResourceRef, authorize
from app.auth.principal import Principal
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.knowledge.entities import KnowledgeBase
from app.main import create_app
from app.settings import Settings
from app.skills.entities import Skill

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
        db.add(UserDepartment(
            organization_id='org_default', user_id=alice_id,
            department_id=child_id, is_primary=True,
        ))
        db.add(UserDepartment(
            organization_id='org_default', user_id=bob_id,
            department_id=root_id, is_primary=True,
        ))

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
        db.add(UserDepartment(
            organization_id='org_default', user_id=alice_id,
            department_id=dept_id, is_primary=True,
        ))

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


def _make_principal(user_id: str) -> Principal:
    return Principal(
        kind='USER', subject_id=user_id, organization_id='org_default',
        user_id=user_id, permissions=frozenset(),
    )


async def _visible_agent_ids(database, principal: Principal) -> set[str]:
    async with database.sessions() as db:
        predicate = await visible_predicate(db, Agent, principal, 'read', kind='agent')
        rows = await db.scalars(select(Agent.id).where(
            Agent.organization_id == 'org_default', predicate,
        ))
        return set(rows)


async def test_scope_predicate_matrix_all_five_types_and_fail_closed(app_client):
    """Prove each scope compiles to a real filter; ALL/SELF add nothing; invalid fails closed."""
    _, database, _ = app_client
    alice_id = await user_id(database, 'alice')
    bob_id = await user_id(database, 'bob')

    root, child, grand, sibling = (uuid4().hex for _ in range(4))
    async with database.sessions.begin() as db:
        db.add(Department(id=root, organization_id='org_default', name='研发中心',
                          ancestor_path=f'/{root}/', status=1))
        db.add(Department(id=child, organization_id='org_default', name='后端组',
                          parent_id=root, ancestor_path=f'/{root}/{child}/', status=1))
        db.add(Department(id=grand, organization_id='org_default', name='基础平台',
                          parent_id=child, ancestor_path=f'/{root}/{child}/{grand}/',
                          status=1))
        db.add(Department(id=sibling, organization_id='org_default', name='市场部',
                          ancestor_path=f'/{sibling}/', status=1))
        # Bob belongs to the root only; Alice owns every agent below.
        db.add(UserDepartment(
            organization_id='org_default', user_id=bob_id,
            department_id=root, is_primary=True,
        ))
        db.add_all([
            Agent(organization_id='org_default', owner_id=alice_id, agent_name='root',
                  department_id=root, visibility='PRIVATE'),
            Agent(organization_id='org_default', owner_id=alice_id, agent_name='child',
                  department_id=child, visibility='PRIVATE'),
            Agent(organization_id='org_default', owner_id=alice_id, agent_name='grand',
                  department_id=grand, visibility='PRIVATE'),
            Agent(organization_id='org_default', owner_id=alice_id, agent_name='sibling',
                  department_id=sibling, visibility='PRIVATE'),
            Agent(organization_id='org_default', owner_id=alice_id, agent_name='nulldepl',
                  department_id=None, visibility='PRIVATE'),
            Agent(organization_id='org_default', owner_id=alice_id, agent_name='org',
                  department_id=sibling, visibility='ORG'),
        ])
    async with database.sessions() as db:
        rows = await db.scalars(select(Agent).where(Agent.organization_id == 'org_default'))
        ids = {row.agent_name: row.id for row in rows}

    async def set_grant(scope_type: str, custom=None) -> None:
        async with database.sessions.begin() as db:
            existing = await db.scalar(select(DataScopeGrant).where(
                DataScopeGrant.subject_id == bob_id,
                DataScopeGrant.resource_kind == 'agent',
            ))
            if existing is not None:
                await db.delete(existing)
            db.add(DataScopeGrant(
                organization_id='org_default', subject_type='USER', subject_id=bob_id,
                resource_kind='agent', scope_type=scope_type,
                custom_scope_json=json.dumps(custom) if custom is not None else None,
                creator=bob_id, updater=bob_id,
            ))

    bob_principal = _make_principal(bob_id)

    # No grant: phase-1 base -> only the ORG-visible agent (nothing owned by Bob).
    assert await _visible_agent_ids(database, bob_principal) == {ids['org']}

    # ALL / SELF: no widening beyond the base; ALL never bypasses another owner's PRIVATE.
    await set_grant('ALL')
    assert await _visible_agent_ids(database, bob_principal) == {ids['org']}
    await set_grant('SELF')
    assert await _visible_agent_ids(database, bob_principal) == {ids['org']}

    # DEPT: exactly Bob's membership (root); the child/grand subtree stays hidden.
    await set_grant('DEPT')
    assert await _visible_agent_ids(database, bob_principal) == {ids['org'], ids['root']}

    # DEPT_AND_SUB: root + the whole materialized subtree (child, grand), not sibling.
    await set_grant('DEPT_AND_SUB')
    assert await _visible_agent_ids(database, bob_principal) == {
        ids['org'], ids['root'], ids['child'], ids['grand'],
    }

    # CUSTOM by department ids filters to the listed department only.
    await set_grant('CUSTOM', {'departmentIds': [child]})
    assert await _visible_agent_ids(database, bob_principal) == {ids['org'], ids['child']}

    # CUSTOM by explicit resource ids reaches a cross-department resource.
    await set_grant('CUSTOM', {'ids': [ids['sibling']]})
    assert await _visible_agent_ids(database, bob_principal) == {ids['org'], ids['sibling']}

    # Malformed CUSTOM and unknown scope types fail closed (no widening past the base).
    await set_grant('CUSTOM', {})
    assert await _visible_agent_ids(database, bob_principal) == {ids['org']}
    await set_grant('BOGUS')
    assert await _visible_agent_ids(database, bob_principal) == {ids['org']}

    # A NULL department_id never matches a department predicate, but the owner still sees
    # it via the base owner clause (NULL -> owner/self only).
    alice_visible = await _visible_agent_ids(database, _make_principal(alice_id))
    assert {ids[name] for name in ('root', 'child', 'grand', 'sibling', 'nulldepl', 'org')} <= alice_visible
    assert ids['nulldepl'] not in await _visible_agent_ids(database, bob_principal)

    # Empty membership: a user with no department rows gets no DEPT widening.
    async with database.sessions.begin() as db:
        db.add(User(organization_id='org_default', username='empty', status=1,
                    password_hash=hash_password(PASSWORD)))
    empty_id = await user_id(database, 'empty')
    async with database.sessions.begin() as db:
        db.add(DataScopeGrant(
            organization_id='org_default', subject_type='USER', subject_id=empty_id,
            resource_kind='agent', scope_type='DEPT', creator=empty_id, updater=empty_id,
        ))
    assert await _visible_agent_ids(database, _make_principal(empty_id)) == {ids['org']}


async def test_dept_scope_filters_exact_membership_not_subtree(app_client):
    """DEPT grants visibility only for the caller's own department, not its subtree."""
    client, database, _ = app_client
    alice_id = await user_id(database, 'alice')
    bob_id = await user_id(database, 'bob')

    root_id, child_id = uuid4().hex, uuid4().hex
    async with database.sessions.begin() as db:
        db.add(Department(id=root_id, organization_id='org_default', name='研发中心',
                          ancestor_path=f'/{root_id}/', status=1))
        db.add(Department(id=child_id, organization_id='org_default', name='后端组',
                          parent_id=root_id, ancestor_path=f'/{root_id}/{child_id}/',
                          status=1))
        db.add(UserDepartment(
            organization_id='org_default', user_id=bob_id,
            department_id=root_id, is_primary=True,
        ))
        db.add(UserDepartment(
            organization_id='org_default', user_id=alice_id,
            department_id=child_id, is_primary=True,
        ))
        carol = User(organization_id='org_default', username='carol', status=1,
                     password_hash=hash_password(PASSWORD))
        db.add(carol)
        await db.flush()
        carol_id = carol.id
        db.add(UserDepartment(
            organization_id='org_default', user_id=carol_id,
            department_id=root_id, is_primary=True,
        ))

    alice = await login(client, 'alice')
    carol = await login(client, 'carol')
    bob = await login(client, 'bob')

    # Private agents: one in the child department (Alice), one in the root (Carol).
    assert (await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': '子部门私有', 'visibility': 'PRIVATE', 'status': 'ENABLED',
    })).status_code == 200
    assert (await client.post('/api/v1/aigc/agents', headers=carol, json={
        'agentName': '根部门私有', 'visibility': 'PRIVATE', 'status': 'ENABLED',
    })).status_code == 200
    async with database.sessions() as db:
        child_agent = await db.scalar(select(Agent).where(Agent.owner_id == alice_id))
        root_agent = await db.scalar(select(Agent).where(Agent.owner_id == carol_id))
        assert child_agent.department_id == child_id
        assert root_agent.department_id == root_id
        child_agent_id, root_agent_id = child_agent.id, root_agent.id

    # No grant -> both private agents stay invisible (base is owner-only).
    assert (await client.get(f'/api/v1/aigc/agents/{root_agent_id}', headers=bob)).status_code == 403
    assert (await client.get(f'/api/v1/aigc/agents/{child_agent_id}', headers=bob)).status_code == 403

    async with database.sessions.begin() as db:
        db.add(DataScopeGrant(
            organization_id='org_default', subject_type='USER', subject_id=bob_id,
            resource_kind='agent', scope_type='DEPT', creator=bob_id, updater=bob_id,
        ))

    # DEPT: Bob's own department (root) widens visibility to Carol's root agent only.
    assert (await client.get(f'/api/v1/aigc/agents/{root_agent_id}', headers=bob)).status_code == 200
    listed = (await client.get('/api/v1/aigc/agents', headers=bob)).json()['data']
    assert {row['id'] for row in listed} == {root_agent_id}

    # DEPT negative: a private agent in a child department Bob does not belong to stays
    # hidden, because DEPT is exact membership and does not include descendants.
    denied = await client.get(f'/api/v1/aigc/agents/{child_agent_id}', headers=bob)
    assert denied.status_code == 403, denied.text

    # Contrast: upgrading the grant to DEPT_AND_SUB reaches the child subtree.
    async with database.sessions.begin() as db:
        grant = await db.scalar(select(DataScopeGrant).where(
            DataScopeGrant.subject_id == bob_id,
            DataScopeGrant.resource_kind == 'agent',
        ))
        grant.scope_type = 'DEPT_AND_SUB'
    assert (await client.get(
        f'/api/v1/aigc/agents/{child_agent_id}', headers=bob,
    )).status_code == 200


async def test_authorize_applies_department_scope_to_read_use_only(app_client):
    """The point-check helper must use the same scope-aware predicate as list/get."""
    _, database, _ = app_client
    alice_id = await user_id(database, 'alice')
    bob_id = await user_id(database, 'bob')

    root_id, child_id = uuid4().hex, uuid4().hex
    async with database.sessions.begin() as db:
        db.add(Department(id=root_id, organization_id='org_default', name='研发中心',
                          ancestor_path=f'/{root_id}/', status=1))
        db.add(Department(id=child_id, organization_id='org_default', name='后端组',
                          parent_id=root_id, ancestor_path=f'/{root_id}/{child_id}/',
                          status=1))
        db.add(UserDepartment(
            organization_id='org_default', user_id=bob_id,
            department_id=root_id, is_primary=True,
        ))
        kb = KnowledgeBase(organization_id='org_default', owner_id=alice_id,
                           name='子部门知识库', visibility='PRIVATE', department_id=child_id)
        skill = Skill(organization_id='org_default', owner_id=alice_id,
                      name='private-skill', visibility='PRIVATE')
        db.add_all([kb, skill])
        await db.flush()
        kb_id, skill_id = kb.id, skill.id

    bob_principal = _make_principal(bob_id)

    # No grant: Bob cannot read Alice's private knowledge base.
    async with database.sessions() as db:
        with pytest.raises(PlatformError) as no_grant:
            await authorize(db, bob_principal, 'read', ResourceRef('knowledge', kb_id))
    assert no_grant.value.code == 'AUTH_403'

    async with database.sessions.begin() as db:
        db.add(DataScopeGrant(
            organization_id='org_default', subject_type='USER', subject_id=bob_id,
            resource_kind='knowledge', scope_type='DEPT_AND_SUB',
            creator=bob_id, updater=bob_id,
        ))
        db.add(DataScopeGrant(
            organization_id='org_default', subject_type='USER', subject_id=bob_id,
            resource_kind='skill', scope_type='DEPT',
            creator=bob_id, updater=bob_id,
        ))

    # read: DEPT_AND_SUB widens to the child-subtree knowledge base -> allowed.
    async with database.sessions() as db:
        await authorize(db, bob_principal, 'read', ResourceRef('knowledge', kb_id))

    # update: writes never widen -> still owner-only -> denied.
    async with database.sessions() as db:
        with pytest.raises(PlatformError) as write_denied:
            await authorize(db, bob_principal, 'update', ResourceRef('knowledge', kb_id))
    assert write_denied.value.code == 'AUTH_403'

    # Skill has no department_id column: a DEPT grant fails closed instead of erroring.
    async with database.sessions() as db:
        with pytest.raises(PlatformError) as skill_denied:
            await authorize(db, bob_principal, 'use', ResourceRef('skill', skill_id))
    assert skill_denied.value.code == 'AUTH_403'

