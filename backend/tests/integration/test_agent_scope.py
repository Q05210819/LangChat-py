"""Agent visibility/status rules, immutable revisions and knowledge scope checks."""

import json
import secrets

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.agents.service import resolve_agent
from app.api.errors import PlatformError
from app.auth import service as auth_service
from app.auth.entities import Credential, User
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.knowledge.entities import KnowledgeBase
from app.main import create_app
from app.models.entities import Model
from app.settings import Settings

PASSWORD = secrets.token_urlsafe(20)


@pytest.fixture
async def agents_app(tmp_path):
    from cryptography.fernet import Fernet

    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "agents.db"}',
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
                db.add(User(organization_id='org_default', username=username, status=1,
                            password_hash=hash_password(PASSWORD)))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test'
        ) as client:
            yield client, database, settings


async def login(client, username):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    token = response.json()['data']['tokenValue']
    return {'Authorization': token}, token


async def user_id(database, username):
    async with database.sessions() as db:
        return await db.scalar(select(User.id).where(User.username == username))


async def principal(database, settings, token):
    async with database.sessions() as db:
        return (await auth_service.authenticate(db, token, settings)).principal


async def create_agent(client, headers, **overrides):
    payload = {
        'agentName': '测试助手',
        'status': 'ENABLED',
        'visibility': 'PRIVATE',
        'systemPrompt': '你是测试助手',
        'knowledgeIds': '[]',
    }
    payload.update(overrides)
    return await client.post('/api/v1/aigc/agents', headers=headers, json=payload)


async def list_agents(client, headers):
    response = await client.get('/api/v1/aigc/agents', headers=headers)
    assert response.status_code == 200, response.text
    return response.json()['data']


async def test_private_agent_invisible_and_status_visibility_independent(agents_app):
    client, database, settings = agents_app
    alice, alice_token = await login(client, 'alice')
    bob, bob_token = await login(client, 'bob')

    assert (await create_agent(client, alice)).json()['data'] is True
    agents = await list_agents(client, alice)
    assert len(agents) == 1
    agent_id = agents[0]['id']
    assert agents[0]['visibility'] == 'PRIVATE'
    assert agents[0]['status'] == 'ENABLED'

    # Private means invisible and unusable for another organization member.
    assert await list_agents(client, bob) == []
    assert (await client.get(f'/api/v1/aigc/agents/{agent_id}', headers=bob)).status_code == 403
    assert (await client.put(
        f'/api/v1/aigc/agents/{agent_id}', headers=bob, json={'agentName': 'x'},
    )).status_code == 403
    assert (await client.delete(f'/api/v1/aigc/agents/{agent_id}', headers=bob)).status_code == 403

    # Sharing is a visibility change and does not silently enable a disabled agent.
    response = await client.put(f'/api/v1/aigc/agents/{agent_id}', headers=alice, json={
        'visibility': 'ORG', 'status': 'DISABLED',
    })
    assert response.json()['data'] is True
    bob_view = await list_agents(client, bob)
    assert [item['id'] for item in bob_view] == [agent_id]
    assert bob_view[0]['status'] == 'DISABLED'
    assert bob_view[0]['visibility'] == 'ORG'
    assert (await client.get(
        f'/api/v1/aigc/agents/{agent_id}', headers=bob,
    )).status_code == 200

    bob_principal = await principal(database, settings, bob_token)
    async with database.sessions() as db:
        with pytest.raises(PlatformError) as error:
            await resolve_agent(db, bob_principal, agent_id)
    assert error.value.code == 'AGENT_DISABLED'
    assert error.value.http_status == 403

    # Enabling is independent of visibility; now the shared agent is runnable.
    assert (await client.put(
        f'/api/v1/aigc/agents/{agent_id}', headers=alice, json={'status': 'PUBLISHED'},
    )).json()['data'] is True
    async with database.sessions() as db:
        revision = await resolve_agent(db, bob_principal, agent_id)
    assert revision.agent_id == agent_id
    assert revision.definition['systemPrompt'] == '你是测试助手'
    assert revision.schema_version == 1

    # A private agent remains unusable for Bob even while enabled.
    assert (await client.put(
        f'/api/v1/aigc/agents/{agent_id}', headers=alice, json={'visibility': 'PRIVATE'},
    )).json()['data'] is True
    async with database.sessions() as db:
        with pytest.raises(PlatformError) as error:
            await resolve_agent(db, bob_principal, agent_id)
    assert error.value.code == 'AUTH_403'
    assert await list_agents(client, bob) == []


async def test_org_agent_cannot_publish_private_knowledge(agents_app):
    client, database, _ = agents_app
    alice, _ = await login(client, 'alice')
    bob, _ = await login(client, 'bob')
    alice_id = await user_id(database, 'alice')
    bob_id = await user_id(database, 'bob')

    async with database.sessions.begin() as db:
        private = KnowledgeBase(organization_id='org_default', owner_id=alice_id,
                                name='Alice 私有库', visibility='PRIVATE')
        shared = KnowledgeBase(organization_id='org_default', owner_id=alice_id,
                               name='组织共享库', visibility='ORG')
        bobs_private = KnowledgeBase(organization_id='org_default', owner_id=bob_id,
                                     name='Bob 私有库', visibility='PRIVATE')
        db.add_all([private, shared, bobs_private])
        await db.flush()
        private_id, shared_id, bobs_id = private.id, shared.id, bobs_private.id

    rejected = await create_agent(
        client, alice, visibility='ORG', knowledgeIds=json.dumps([private_id]),
    )
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()['code'] == 'AGENT_KB_SCOPE'
    assert await list_agents(client, alice) == []

    foreign = await create_agent(
        client, alice, visibility='ORG', knowledgeIds=json.dumps([bobs_id]),
    )
    assert foreign.status_code == 403, foreign.text

    unknown = await create_agent(
        client, alice, visibility='ORG', knowledgeIds=json.dumps(['kb_missing']),
    )
    assert unknown.status_code == 400
    assert unknown.json()['code'] == 'AGENT_KB_NOT_FOUND'

    assert (await create_agent(
        client, alice, visibility='ORG', knowledgeIds=json.dumps([shared_id]),
    )).json()['data'] is True
    agent_id = (await list_agents(client, alice))[0]['id']

    # Binding a private KB to an already shared agent is rejected without changing it.
    update = await client.put(f'/api/v1/aigc/agents/{agent_id}', headers=alice, json={
        'knowledgeIds': json.dumps([shared_id, private_id]),
    })
    assert update.status_code == 400
    assert update.json()['code'] == 'AGENT_KB_SCOPE'
    detail = (await client.get(f'/api/v1/aigc/agents/{agent_id}', headers=alice)).json()['data']
    assert json.loads(detail['knowledgeIds']) == [shared_id]

    # A private agent may reference the owner's private knowledge.
    assert (await create_agent(
        client, alice, visibility='PRIVATE', knowledgeIds=json.dumps([private_id]),
    )).json()['data'] is True


async def test_agent_revision_snapshots_are_immutable(agents_app):
    client, database, settings = agents_app
    alice, alice_token = await login(client, 'alice')
    assert (await create_agent(client, alice, systemPrompt='第一版')).json()['data'] is True
    agent_id = (await list_agents(client, alice))[0]['id']

    alice_principal = await principal(database, settings, alice_token)
    async with database.sessions() as db:
        first = await resolve_agent(db, alice_principal, agent_id)
    assert first.definition['systemPrompt'] == '第一版'

    assert (await client.put(
        f'/api/v1/aigc/agents/{agent_id}', headers=alice, json={'systemPrompt': '第二版'},
    )).json()['data'] is True
    async with database.sessions() as db:
        current = await resolve_agent(db, alice_principal, agent_id)
        old = await resolve_agent(db, alice_principal, agent_id, first.revision_id)
    assert current.revision_id != first.revision_id
    assert current.definition['systemPrompt'] == '第二版'
    assert old.definition['systemPrompt'] == '第一版'
    assert old.revision_id == first.revision_id

    # A revision id must belong to the requested agent.
    assert (await create_agent(client, alice, agentName='另一个')).json()['data'] is True
    other_id = next(item['id'] for item in await list_agents(client, alice)
                    if item['id'] != agent_id)
    async with database.sessions() as db:
        with pytest.raises(PlatformError) as error:
            await resolve_agent(db, alice_principal, other_id, first.revision_id)
    assert error.value.code == 'COMMON_404'


async def test_model_crud_validates_capability_and_masks_credentials(agents_app):
    client, database, settings = agents_app
    admin, _ = await login(client, 'admin')
    bob, _ = await login(client, 'bob')

    chat_payload = {
        'name': '测试聊天模型', 'type': 'CHAT', 'provider': 'OPENAI',
        'model': 'gpt-test', 'baseUrl': 'https://model.test/v1', 'apiKey': 'sk-secret',
        'maxToken': 4096, 'temperature': 0.7, 'topP': 1, 'timeout': 60,
        'billingType': 'TOKEN', 'inputPrice': 1.5, 'outputPrice': 2.5, 'contextWindow': 8192,
    }
    assert (await client.post('/api/v1/aigc/models', headers=bob, json=chat_payload)).status_code == 403
    created = await client.post('/api/v1/aigc/models', headers=admin, json=chat_payload)
    assert created.json()['data'] is True, created.text

    listed = (await client.get('/api/v1/aigc/models', headers=bob)).json()['data']
    assert len(listed) == 1
    model = listed[0]
    assert model['name'] == '测试聊天模型'
    assert model['type'] == 'CHAT'
    assert model['apiKey'] == ''
    assert 'sk-secret' not in (await client.get('/api/v1/aigc/models', headers=bob)).text
    assert model['inputPrice'] == 1.5
    assert model['contextWindow'] == 8192

    async with database.sessions() as db:
        row = await db.get(Model, model['id'])
        credential = await db.get(Credential, row.credential_id)
        assert credential is not None
        from app.auth.credentials import CredentialService, EncryptedSecret

        assert CredentialService(settings).decrypt(
            EncryptedSecret(credential.ciphertext, credential.key_version)
        ) == json.dumps({'apiKey': 'sk-secret'})
        credential_id = credential.id

    # An empty apiKey means "keep the stored secret"; a new value replaces it.
    assert (await client.put(f'/api/v1/aigc/models/{model["id"]}', headers=admin, json={
        'name': '改名', 'apiKey': '',
    })).json()['data'] is True
    async with database.sessions() as db:
        row = await db.get(Model, model['id'])
        assert row.credential_id == credential_id

    assert (await client.put(f'/api/v1/aigc/models/{model["id"]}', headers=admin, json={
        'apiKey': 'sk-new',
    })).json()['data'] is True
    async with database.sessions() as db:
        row = await db.get(Model, model['id'])
        credential = await db.get(Credential, row.credential_id)
        from app.auth.credentials import CredentialService, EncryptedSecret

        assert CredentialService(settings).decrypt(
            EncryptedSecret(credential.ciphertext, credential.key_version)
        ) == json.dumps({'apiKey': 'sk-new'})

    # Embedding models must declare a positive dimension; unsupported types fail closed.
    missing_dimension = await client.post('/api/v1/aigc/models', headers=admin, json={
        'name': '向量', 'type': 'EMBEDDINGS', 'provider': 'OPENAI', 'model': 'emb',
    })
    assert missing_dimension.status_code == 400
    assert missing_dimension.json()['code'] == 'MODEL_DIMENSION_REQUIRED'

    unsupported = await client.post('/api/v1/aigc/models', headers=admin, json={
        'name': '图像', 'type': 'IMAGE', 'provider': 'OPENAI', 'model': 'img',
    })
    assert unsupported.status_code == 400
    assert unsupported.json()['code'] == 'MODEL_TYPE_UNSUPPORTED'

    embedding = await client.post('/api/v1/aigc/models', headers=admin, json={
        'name': '向量', 'type': 'EMBEDDINGS', 'provider': 'OPENAI', 'model': 'emb',
        'configJson': {'dimension': 8},
    })
    assert embedding.json()['data'] is True, embedding.text
    models = (await client.get('/api/v1/aigc/models', headers=admin)).json()['data']
    embedding_dto = next(item for item in models if item['name'] == '向量')
    assert embedding_dto['configJson']['dimension'] == 8

    assert (await client.delete(
        f'/api/v1/aigc/models/{model["id"]}', headers=admin,
    )).json()['data'] is True
    async with database.sessions() as db:
        assert await db.get(Model, model['id']) is None
        assert await db.get(Credential, credential_id) is None
