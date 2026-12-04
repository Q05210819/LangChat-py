"""M2 acceptance: workflows, durable runs, events, approval resume and WS1 unlock.

The suite runs against SQLite with the in-process job worker; the model upstream is a
controlled ``httpx`` transport. Checkpointing falls back to the per-thread in-memory saver
on SQLite (Postgres uses the official ``AsyncPostgresSaver`` and is covered by the
migration tests + the DDL assertions there).
"""

import json
import secrets
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import func, select, update

from app.agents.entities import AgentRevision
from app.auth import service as auth_service
from app.auth.entities import User
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.jobs.entities import Job
from app.knowledge.entities import KnowledgeBase
from app.main import create_app
from app.runtime.entities import Run, RunEventRow
from app.settings import Settings
from app.workflows.schemas import WorkflowTestRunInput

PASSWORD = secrets.token_urlsafe(20)


def chunk(delta: dict, finish: str | None = None) -> dict:
    return {
        'id': 'chatcmpl-upstream', 'object': 'chat.completion.chunk', 'created': 1,
        'model': 'test-chat',
        'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}],
    }


def success_body(text: str = '你好世界') -> bytes:
    pieces = [
        chunk({'role': 'assistant'}),
        chunk({'content': text[:2]}),
        chunk({'content': text[2:]}),
        chunk({}, finish='stop'),
    ]
    pieces.append({'choices': [], 'usage': {
        'prompt_tokens': 7, 'completion_tokens': 4, 'total_tokens': 11,
    }})
    raw = [f'data: {json.dumps(item, ensure_ascii=False)}\n\n'.encode() for item in pieces]
    raw.append(b'data: [DONE]\n\n')
    return b''.join(raw)


class Upstream:
    def __init__(self, body: bytes | None = None):
        self.seen: list[dict] = []
        self.body = body if body is not None else success_body()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(json.loads(request.content))
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'}, content=self.body,
        )


def use_upstream(app, upstream: Upstream) -> None:
    transport = httpx.MockTransport(upstream)
    app.state.run_service.client_factory = lambda: httpx.AsyncClient(transport=transport)


def parse_sse(raw: str) -> list[dict | str]:
    parsed: list[dict | str] = []
    for block in raw.split('\n\n'):
        for line in block.splitlines():
            line = line.strip()
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            parsed.append('[DONE]' if data == '[DONE]' else json.loads(data))
    return parsed


@pytest.fixture
async def stack(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "m2.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        run_timeout_seconds=10,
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
            admin, _ = await login(client, 'admin')
            created = await client.post('/api/v1/aigc/models', headers=admin, json={
                'name': '测试模型', 'type': 'CHAT', 'provider': 'OPENAI_COMPATIBLE',
                'model': 'test-chat', 'baseUrl': 'http://model.test/v1',
                'apiKey': 'sk-test', 'contextWindow': 8192, 'maxToken': 1024,
            })
            assert created.status_code == 200, created.text
            models = (await client.get('/api/v1/aigc/models', headers=admin)).json()['data']
            model_id = models[0]['id']

            alice, alice_token = await login(client, 'alice')
            bob, bob_token = await login(client, 'bob')
            async with database.sessions() as db:
                alice_id = await db.scalar(select(User.id).where(User.username == 'alice'))
                bob_id = await db.scalar(select(User.id).where(User.username == 'bob'))
            yield {
                'client': client, 'database': database, 'settings': settings,
                'app': app, 'model_id': model_id,
                'alice': alice, 'alice_token': alice_token, 'alice_id': alice_id,
                'bob': bob, 'bob_token': bob_token, 'bob_id': bob_id,
            }


async def login(client, username):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    data = response.json()['data']
    return {'Authorization': data['tokenValue']}, data['tokenValue']


async def principal_for(stack, token):
    async with stack['database'].sessions() as db:
        return (await auth_service.authenticate(db, token, stack['settings'])).principal


def model_definition(prompt: str = '你好 {{name}}') -> dict:
    return {
        'schemaVersion': 1,
        'variables': [{'name': 'name', 'type': 'STRING', 'required': True}],
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {}},
            {'id': 'model', 'type': 'model', 'config': {
                'routeScene': 'default', 'prompt': prompt,
                'inputBindings': {'name': 'variables.name'},
            }},
            {'id': 'end', 'type': 'end', 'config': {
                'inputBinding': 'nodes.model.result',
            }},
        ],
        'edges': [
            {'id': 'e_start', 'from': {'nodeId': 'start', 'port': 'main'},
             'to': {'nodeId': 'model', 'port': 'input'}},
            {'id': 'e_end', 'from': {'nodeId': 'model', 'port': 'result'},
             'to': {'nodeId': 'end', 'port': 'input'}},
        ],
    }


def approval_definition() -> dict:
    return {
        'schemaVersion': 1,
        'variables': [],
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {}},
            {'id': 'approval', 'type': 'approval', 'config': {
                'title': '请确认', 'instructions': '检查后提交',
                'inputSchema': {
                    'type': 'object',
                    'properties': {'note': {'type': 'string'}},
                    'required': ['note'],
                },
                'timeoutSeconds': 600,
            }},
            {'id': 'end', 'type': 'end', 'config': {
                'inputBinding': 'nodes.approval.approved',
            }},
        ],
        'edges': [
            {'id': 'e_start', 'from': {'nodeId': 'start', 'port': 'main'},
             'to': {'nodeId': 'approval', 'port': 'input'}},
            {'id': 'e_ok', 'from': {'nodeId': 'approval', 'port': 'approved'},
             'to': {'nodeId': 'end', 'port': 'input'}},
        ],
    }


def subagent_definition(revision_id: str) -> dict:
    return {
        'schemaVersion': 1,
        'variables': [{'name': 'name', 'type': 'STRING', 'required': True}],
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {}},
            {'id': 'sub', 'type': 'subAgent', 'config': {
                'agentRevisionId': revision_id,
                'inputBindings': {'name': 'variables.name'},
                'maxSteps': 5,
            }},
            {'id': 'end', 'type': 'end', 'config': {
                'inputBinding': 'nodes.sub.result',
            }},
        ],
        'edges': [
            {'id': 'e_start', 'from': {'nodeId': 'start', 'port': 'main'},
             'to': {'nodeId': 'sub', 'port': 'input'}},
            {'id': 'e_end', 'from': {'nodeId': 'sub', 'port': 'result'},
             'to': {'nodeId': 'end', 'port': 'input'}},
        ],
    }


async def create_workflow(stack, headers, definition, name='工作流'):
    response = await stack['client'].post(
        '/api/v1/aigc/workflows', headers=headers,
        json={'name': name, 'definition': definition},
    )
    assert response.status_code == 200, response.text
    return response.json()['data']


async def publish(stack, headers, workflow_id):
    workflow = (await stack['client'].get(
        f'/api/v1/aigc/workflows/{workflow_id}', headers=headers,
    )).json()['data']
    revision_id = workflow['currentRevisionId']
    response = await stack['client'].post(
        f'/api/v1/aigc/workflows/{workflow_id}/publish', headers=headers,
        json={'revisionId': revision_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()['data']['status'] == 'PUBLISHED'
    return revision_id


async def drain(stack):
    await stack['app'].state.job_dispatcher.drain()


async def events(stack, headers, run_id, after_seq=0, limit=500):
    response = await stack['client'].get(
        f'/api/v1/aigc/runs/{run_id}/events', headers=headers,
        params={'afterSeq': after_seq, 'limit': limit},
    )
    assert response.status_code == 200, response.text
    return response.json()['data']


async def create_test_run(stack, headers, workflow_id, variables, stream=False):
    response = await stack['client'].post(
        f'/api/v1/aigc/workflows/{workflow_id}/test-runs', headers=headers,
        json={'variables': variables, 'stream': stream},
    )
    assert response.status_code == 200, response.text
    return response


# --------------------------------------------------------------------- validator


async def test_validator_locates_errors_at_json_paths(stack):
    client = stack['client']
    alice = stack['alice']
    workflow = await create_workflow(stack, alice, model_definition())
    workflow_id = workflow['id']

    async def validate(definition):
        response = await client.post(
            f'/api/v1/aigc/workflows/{workflow_id}/validate', headers=alice,
            json={'definition': definition},
        )
        assert response.status_code == 200, response.text
        body = response.json()['data']
        assert body['valid'] is False
        return body['errors']

    cycle = {
        'schemaVersion': 1, 'variables': [],
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {}},
            {'id': 'approval', 'type': 'approval', 'config': {
                'title': 't', 'inputSchema': {'type': 'object'},
            }},
            {'id': 'model', 'type': 'model', 'config': {
                'routeScene': 'default', 'prompt': '',
            }},
            {'id': 'end', 'type': 'end', 'config': {
                'inputBinding': 'nodes.model.result',
            }},
        ],
        'edges': [
            {'id': 'e1', 'from': {'nodeId': 'start', 'port': 'main'},
             'to': {'nodeId': 'approval', 'port': 'input'}},
            {'id': 'e2', 'from': {'nodeId': 'approval', 'port': 'approved'},
             'to': {'nodeId': 'model', 'port': 'input'}},
            {'id': 'e3', 'from': {'nodeId': 'model', 'port': 'result'},
             'to': {'nodeId': 'approval', 'port': 'input'}},
            {'id': 'e4', 'from': {'nodeId': 'model', 'port': 'result'},
             'to': {'nodeId': 'end', 'port': 'input'}},
        ],
    }
    errors = await validate(cycle)
    cycle_errors = [item for item in errors if item['code'] == 'WORKFLOW_CYCLE']
    assert cycle_errors and cycle_errors[0]['path'] == '$.edges', errors

    unknown_port = model_definition()
    unknown_port['edges'][0]['to']['port'] = 'nope'
    errors = await validate(unknown_port)
    assert any(
        item['path'] == '$.edges[0].to.port'
        and item['code'] == 'WORKFLOW_PORT_UNKNOWN'
        for item in errors
    ), errors

    unknown_type = model_definition()
    unknown_type['nodes'][1]['type'] = 'magic'
    errors = await validate(unknown_type)
    assert any(
        item['path'] == '$.nodes[1].type' and item['code'] == 'WORKFLOW_NODE_TYPE'
        for item in errors
    ), errors

    unknown_field = model_definition()
    unknown_field['nodes'][1]['config']['bogus'] = 1
    errors = await validate(unknown_field)
    assert any(
        item['path'] == '$.nodes[1].config.bogus'
        and item['code'] == 'WORKFLOW_UNKNOWN_FIELD'
        for item in errors
    ), errors

    conflict = {
        'schemaVersion': 1,
        'variables': [{'name': 'name', 'type': 'STRING', 'required': True}],
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {}},
            {'id': 'model', 'type': 'model', 'config': {
                'routeScene': 'default', 'prompt': '',
                'inputBindings': {'name': 'variables.name'},
            }},
            {'id': 'gate', 'type': 'condition', 'config': {
                'expression': {'path': 'nodes.model.result', 'op': 'eq', 'value': 'ok'},
            }},
            {'id': 'end', 'type': 'end', 'config': {
                'inputBinding': 'nodes.model.result',
            }},
        ],
        'edges': [
            {'id': 'e1', 'from': {'nodeId': 'start', 'port': 'main'},
             'to': {'nodeId': 'model', 'port': 'input'}},
            {'id': 'e2', 'from': {'nodeId': 'model', 'port': 'result'},
             'to': {'nodeId': 'gate', 'port': 'input'}},
            {'id': 'e3', 'from': {'nodeId': 'gate', 'port': 'true'},
             'to': {'nodeId': 'end', 'port': 'input'}},
            {'id': 'e4', 'from': {'nodeId': 'gate', 'port': 'false'},
             'to': {'nodeId': 'end', 'port': 'input'}},
        ],
    }
    errors = await validate(conflict)
    assert any(
        item['path'] == '$.edges[1].to.port' and item['code'] == 'WORKFLOW_PORT_TYPE'
        for item in errors
    ), errors

    denied = {
        'schemaVersion': 1,
        'variables': [{'name': 'name', 'type': 'STRING', 'required': True}],
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {}},
            {'id': 'search', 'type': 'retrieve', 'config': {
                'knowledgeIds': ['kb_missing'], 'queryBinding': 'variables.name',
                'topK': 5,
            }},
            {'id': 'end', 'type': 'end', 'config': {
                'inputBinding': 'nodes.search.hits',
            }},
        ],
        'edges': [
            {'id': 'e1', 'from': {'nodeId': 'start', 'port': 'main'},
             'to': {'nodeId': 'search', 'port': 'input'}},
            {'id': 'e2', 'from': {'nodeId': 'search', 'port': 'hits'},
             'to': {'nodeId': 'end', 'port': 'input'}},
        ],
    }
    errors = await validate(denied)
    assert any(
        item['path'] == '$.nodes[1].config.knowledgeIds'
        and item['code'] == 'WORKFLOW_KNOWLEDGE_DENIED'
        for item in errors
    ), errors

    missing_agent = subagent_definition('agent_revision_missing')
    errors = await validate(missing_agent)
    assert any(
        item['path'] == '$.nodes[1].config.agentRevisionId'
        and item['code'] == 'WORKFLOW_AGENT_MISSING'
        for item in errors
    ), errors


async def test_publish_freezes_revision_and_rechecks_references(stack):
    client = stack['client']
    alice = stack['alice']
    database = stack['database']

    async with database.sessions.begin() as db:
        db.add(KnowledgeBase(
            id='kb_alice', organization_id='org_default', owner_id=stack['alice_id'],
            name='知识库', visibility='PRIVATE',
        ))
    retrieve = {
        'schemaVersion': 1, 'variables': [],
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {}},
            {'id': 'search', 'type': 'retrieve', 'config': {
                'knowledgeIds': ['kb_alice'], 'queryBinding': 'nodes.start.main',
                'topK': 3,
            }},
            {'id': 'end', 'type': 'end', 'config': {
                'inputBinding': 'nodes.search.hits',
            }},
        ],
        'edges': [
            {'id': 'e1', 'from': {'nodeId': 'start', 'port': 'main'},
             'to': {'nodeId': 'search', 'port': 'input'}},
            {'id': 'e2', 'from': {'nodeId': 'search', 'port': 'hits'},
             'to': {'nodeId': 'end', 'port': 'input'}},
        ],
    }
    workflow = await create_workflow(stack, alice, retrieve)
    workflow_id = workflow['id']
    revision_id = workflow['currentRevisionId']

    # The reference is re-checked at publish time: a KB that became private to someone
    # else blocks publishing and the workflow stays DRAFT.
    async with database.sessions.begin() as db:
        await db.execute(update(KnowledgeBase).where(
            KnowledgeBase.id == 'kb_alice',
        ).values(owner_id=stack['bob_id']))
    rejected = await client.post(
        f'/api/v1/aigc/workflows/{workflow_id}/publish', headers=alice,
        json={'revisionId': revision_id},
    )
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()['code'] == 'WORKFLOW_INVALID'
    assert '$.nodes[1].config.knowledgeIds' in rejected.json()['message']
    current = (await client.get(
        f'/api/v1/aigc/workflows/{workflow_id}', headers=alice,
    )).json()['data']
    assert current['status'] == 'DRAFT'

    # Restore access, publish, then edit. The published revision bytes never change and a
    # new edit appends revision 2.
    async with database.sessions.begin() as db:
        await db.execute(update(KnowledgeBase).where(
            KnowledgeBase.id == 'kb_alice',
        ).values(owner_id=stack['alice_id']))
    published_revision = await publish(stack, alice, workflow_id)
    assert published_revision == revision_id
    before = (await client.get(
        f'/api/v1/aigc/workflows/{workflow_id}/revisions/{revision_id}', headers=alice,
    )).json()['data']

    updated = await client.put(
        f'/api/v1/aigc/workflows/{workflow_id}', headers=alice,
        json={'definition': model_definition('新的 {{name}}')},
    )
    assert updated.status_code == 200, updated.text
    after = (await client.get(
        f'/api/v1/aigc/workflows/{workflow_id}/revisions/{revision_id}', headers=alice,
    )).json()['data']
    assert after['definition'] == before['definition']
    assert after['revisionNo'] == 1

    revisions = (await client.get(
        f'/api/v1/aigc/workflows/{workflow_id}/revisions', headers=alice,
    )).json()['data']
    assert [row['revisionNo'] for row in revisions] == [2, 1]
    assert revisions[0]['definition']['nodes'][1]['config']['prompt'] == '新的 {{name}}'


# ---------------------------------------------------------------- CRUD / WS1 unlock


async def test_permissions_templates_and_ws1_unlock(stack):
    client = stack['client']
    alice, bob = stack['alice'], stack['bob']

    workflow = await create_workflow(stack, alice, model_definition())
    workflow_id = workflow['id']
    revision_id = workflow['currentRevisionId']

    # Private workflows are invisible and unwritable to other organization members.
    assert (await client.get(
        f'/api/v1/aigc/workflows/{workflow_id}', headers=bob,
    )).status_code == 403
    assert (await client.put(
        f'/api/v1/aigc/workflows/{workflow_id}', headers=bob,
        json={'name': 'hijack'},
    )).status_code == 403
    assert (await client.get(
        '/api/v1/aigc/workflows', headers=bob,
    )).json()['data'] == []

    # Templates: create, append-only revisions, instantiate into a private workflow.
    template = await client.post('/api/v1/aigc/workflow-templates', headers=alice, json={
        'name': '模板', 'definition': model_definition(),
    })
    assert template.status_code == 200, template.text
    template_body = template.json()['data']
    template_id = template_body['id']
    template_revision_id = template_body['currentRevisionId']

    updated = await client.put(
        f'/api/v1/aigc/workflow-templates/{template_id}', headers=alice,
        json={'definition': model_definition('模板 {{name}}')},
    )
    assert updated.status_code == 200, updated.text
    template_revisions = (await client.get(
        f'/api/v1/aigc/workflow-templates/{template_id}/revisions', headers=alice,
    )).json()['data']
    assert [row['revisionNo'] for row in template_revisions] == [2, 1]
    assert template_revisions[1]['id'] == template_revision_id
    assert template_revisions[1]['definition']['nodes'][1]['config']['prompt'] == '你好 {{name}}'

    assert (await client.get(
        f'/api/v1/aigc/workflow-templates/{template_id}', headers=bob,
    )).status_code == 403

    instantiated = await client.post(
        '/api/v1/aigc/workflows/from-template', headers=alice,
        json={'templateRevisionId': template_revision_id, 'name': '实例',
              'variables': {'name': '张三'}},
    )
    assert instantiated.status_code == 200, instantiated.text
    body = instantiated.json()['data']
    assert body['workflow']['name'] == '实例'
    assert body['workflow']['status'] == 'DRAFT'
    assert body['revision']['definition'] == template_revisions[1]['definition']

    # WS1: WORKFLOW/AGENTIC apps need a *published* revision; CHAT must not carry one.
    missing = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': '流程应用', 'appType': 'WORKFLOW',
    })
    assert missing.status_code == 400
    assert missing.json()['code'] == 'WORKFLOW_REVISION_REQUIRED'

    unpublished = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': '流程应用', 'appType': 'WORKFLOW',
        'workflowRevisionId': revision_id,
    })
    assert unpublished.status_code == 400
    assert unpublished.json()['code'] == 'WORKFLOW_NOT_PUBLISHED'

    chat_with_workflow = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': '对话应用', 'appType': 'CHAT',
        'workflowRevisionId': revision_id,
    })
    assert chat_with_workflow.status_code == 400

    await publish(stack, alice, workflow_id)
    created = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': '流程应用', 'appType': 'WORKFLOW', 'status': 'ENABLED',
        'workflowRevisionId': revision_id, 'reasoningModelId': stack['model_id'],
    })
    assert created.status_code == 200, created.text
    agent = (await client.get('/api/v1/aigc/agents', headers=alice)).json()['data'][0]
    assert agent['appType'] == 'WORKFLOW'
    assert agent['workflowRevisionId'] == revision_id

    # Prompt instantiation reuses the same binding rule.
    prompt = await client.post('/api/v1/aigc/prompts', headers=alice, json={
        'name': '提示词', 'content': '你好 {{name}}',
        'variables': [{'name': 'name', 'type': 'STRING', 'required': True}],
    })
    prompt_id = prompt.json()['data']['id']
    no_revision = await client.post(
        f'/api/v1/aigc/prompts/{prompt_id}/instantiate', headers=alice,
        json={'appType': 'WORKFLOW', 'variables': {'name': '张三'}},
    )
    assert no_revision.status_code == 400
    assert no_revision.json()['code'] == 'WORKFLOW_REVISION_REQUIRED'
    instantiated_agent = await client.post(
        f'/api/v1/aigc/prompts/{prompt_id}/instantiate', headers=alice,
        json={'appType': 'WORKFLOW', 'workflowRevisionId': revision_id,
              'variables': {'name': '张三'}},
    )
    assert instantiated_agent.status_code == 200, instantiated_agent.text
    assert instantiated_agent.json()['data']['appType'] == 'WORKFLOW'


# ------------------------------------------------------------------- durable runs


async def test_run_persists_versioned_events_and_replays_them(stack):
    client = stack['client']
    alice, bob = stack['alice'], stack['bob']
    upstream = Upstream()
    use_upstream(stack['app'], upstream)

    workflow = await create_workflow(stack, alice, model_definition())
    revision_id = await publish(stack, alice, workflow['id'])

    response = await create_test_run(
        stack, alice, workflow['id'], {'name': '张三'},
    )
    run = response.json()['data']
    run_id = run['id']
    assert run['status'] == 'QUEUED'
    assert run['workflowRevisionId'] == revision_id

    await drain(stack)
    detail = (await client.get(
        f'/api/v1/aigc/runs/{run_id}', headers=alice,
    )).json()['data']
    assert detail['status'] == 'COMPLETED', detail
    assert detail['workflowRevisionId'] == revision_id
    assert detail['step'] == 3
    assert detail['checkpointTime']
    # The prompt was rendered from the pinned revision, not the latest edit.
    system = upstream.seen[0]['messages'][0]
    assert system['role'] == 'system' and system['content'] == '你好 张三'

    page = await events(stack, alice, run_id)
    items = page['items']
    assert page['terminal'] is True
    assert [item['seq'] for item in items] == list(range(1, len(items) + 1))
    assert len({item['eventId'] for item in items}) == len(items)
    assert items[-1]['type'] == 'run.completed'
    assert [item['type'] for item in items].count('run.completed') == 1
    assert 'workflow.node.completed' in [item['type'] for item in items]
    assert all(item['schemaVersion'] == 1 for item in items)
    # Events never carry the raw prompt or upstream request body.
    serialized = json.dumps(items, ensure_ascii=False)
    assert '你好 张三' not in serialized

    last = items[-1]['seq']
    empty = await events(stack, alice, run_id, after_seq=last)
    assert empty['items'] == []
    assert empty['nextAfterSeq'] == last
    assert empty['hasMore'] is False
    assert empty['terminal'] is True

    # Pagination: every event exactly once, ascending.
    collected = []
    cursor = 0
    while True:
        chunk_page = await events(stack, alice, run_id, after_seq=cursor, limit=3)
        collected.extend(chunk_page['items'])
        cursor = chunk_page['nextAfterSeq']
        if not chunk_page['hasMore']:
            break
    assert [item['seq'] for item in collected] == [item['seq'] for item in items]

    # Only the owner may read/resume/cancel a private run.
    assert (await client.get(
        f'/api/v1/aigc/runs/{run_id}', headers=bob,
    )).status_code == 404
    assert (await client.get(
        f'/api/v1/aigc/runs/{run_id}/events', headers=bob,
    )).status_code == 404
    assert (await client.post(
        f'/api/v1/aigc/runs/{run_id}/cancel', headers=bob,
    )).status_code == 404

    # Retention: once the earliest event is gone the gap is explicit (410) with the
    # earliest available seq in the message.
    async with stack['database'].sessions.begin() as db:
        first = await db.scalar(select(RunEventRow).where(
            RunEventRow.run_id == run_id, RunEventRow.seq == 1,
        ))
        await db.delete(first)
    expired = await client.get(
        f'/api/v1/aigc/runs/{run_id}/events', headers=alice, params={'afterSeq': 0},
    )
    assert expired.status_code == 410, expired.text
    assert expired.json()['code'] == 'RUN_EVENTS_EXPIRED'
    resumed = await events(stack, alice, run_id, after_seq=1)
    assert resumed['items'][0]['seq'] == 2

    # SSE streams the same persisted rows and ends with [DONE]; a dropped client can
    # replay the tail with afterSeq without gaps.
    streamed = await create_test_run(
        stack, alice, workflow['id'], {'name': '李四'}, stream=True,
    )
    assert streamed.headers['content-type'].startswith('text/event-stream')
    parsed = parse_sse(streamed.text)
    assert parsed[-1] == '[DONE]'
    sse_types = [
        item['choices'][0]['delta']['event']['name']
        for item in parsed
        if isinstance(item, dict) and 'event' in item['choices'][0]['delta']
    ]
    assert sse_types[-1] == 'run.completed'
    assert 'workflow.node.completed' in sse_types


async def test_approval_interrupt_resume_is_idempotent(stack):
    client = stack['client']
    alice, bob = stack['alice'], stack['bob']
    upstream = Upstream()
    use_upstream(stack['app'], upstream)

    workflow = await create_workflow(stack, alice, approval_definition())
    await publish(stack, alice, workflow['id'])

    response = await create_test_run(stack, alice, workflow['id'], {})
    run_id = response.json()['data']['id']
    await drain(stack)

    waiting = (await client.get(
        f'/api/v1/aigc/runs/{run_id}', headers=alice,
    )).json()['data']
    assert waiting['status'] == 'WAITING_APPROVAL', waiting

    page = await events(stack, alice, run_id)
    required = [item for item in page['items'] if item['type'] == 'approval.required']
    assert len(required) == 1
    approval = required[0]['data']
    assert approval['nodeId'] == 'approval'
    assert approval['title'] == '请确认'
    assert approval['inputSchema']['required'] == ['note']
    assert isinstance(approval['deadlineAt'], int)
    assert approval['approvalId']
    interrupted = [item for item in page['items'] if item['type'] == 'run.interrupted']
    assert len(interrupted) == 1
    before_seq = page['items'][-1]['seq']

    wrong_id = await client.post(
        f'/api/v1/aigc/runs/{run_id}/resume', headers=alice,
        json={'approvalId': 'nope', 'idempotencyKey': uuid4().hex,
              'decision': 'APPROVE', 'values': {'note': 'ok'}},
    )
    assert wrong_id.status_code == 409
    assert wrong_id.json()['code'] == 'RUN_APPROVAL_INVALID'

    missing_values = await client.post(
        f'/api/v1/aigc/runs/{run_id}/resume', headers=alice,
        json={'approvalId': approval['approvalId'],
              'idempotencyKey': uuid4().hex, 'decision': 'APPROVE', 'values': {}},
    )
    assert missing_values.status_code == 400
    assert missing_values.json()['code'] == 'RUN_APPROVAL_VALUES'

    assert (await client.post(
        f'/api/v1/aigc/runs/{run_id}/resume', headers=bob,
        json={'approvalId': approval['approvalId'],
              'idempotencyKey': uuid4().hex, 'decision': 'APPROVE',
              'values': {'note': 'ok'}},
    )).status_code == 404

    key = uuid4().hex
    approved = await client.post(
        f'/api/v1/aigc/runs/{run_id}/resume', headers=alice,
        json={'approvalId': approval['approvalId'], 'idempotencyKey': key,
              'decision': 'APPROVE', 'values': {'note': 'ok'}},
    )
    assert approved.status_code == 200, approved.text
    await drain(stack)

    done = (await client.get(
        f'/api/v1/aigc/runs/{run_id}', headers=alice,
    )).json()['data']
    assert done['status'] == 'COMPLETED', done

    page = await events(stack, alice, run_id)
    items = page['items']
    assert [item['seq'] for item in items] == list(range(1, len(items) + 1))
    assert before_seq < len(items)
    types = [item['type'] for item in items]
    assert 'run.resumed' in types
    assert types[-1] == 'run.completed'
    assert types.count('run.completed') == 1
    # Resumed execution replays the graph from the checkpoint; the approval node is not
    # executed twice and no second approval.required is emitted.
    assert types.count('approval.required') == 1

    # Same idempotency key: no second job, no extra events.
    async with stack['database'].sessions() as db:
        jobs_before = await db.scalar(select(func.count()).select_from(Job).where(
            Job.payload.contains(run_id)
        ))
    replay = await client.post(
        f'/api/v1/aigc/runs/{run_id}/resume', headers=alice,
        json={'approvalId': approval['approvalId'], 'idempotencyKey': key,
              'decision': 'APPROVE', 'values': {'note': 'ok'}},
    )
    assert replay.status_code == 200, replay.text
    await drain(stack)
    page_again = await events(stack, alice, run_id)
    assert len(page_again['items']) == len(items)
    async with stack['database'].sessions() as db:
        jobs_after = await db.scalar(select(func.count()).select_from(Job).where(
            Job.payload.contains(run_id)
        ))
    assert jobs_after == jobs_before

    terminal = await client.post(
        f'/api/v1/aigc/runs/{run_id}/resume', headers=alice,
        json={'idempotencyKey': uuid4().hex},
    )
    assert terminal.status_code == 409
    assert terminal.json()['code'] == 'RUN_NOT_RESUMABLE'


async def test_cancel_and_sub_agent_parent_child(stack):
    client = stack['client']
    alice = stack['alice']
    database = stack['database']

    # A queued run without a checkpoint cannot be resumed and can be cancelled before any
    # executor touches it.
    workflow = await create_workflow(stack, alice, model_definition())
    await publish(stack, alice, workflow['id'])
    principal = await principal_for(stack, stack['alice_token'])
    async with database.sessions.begin() as db:
        run, _ = await stack['app'].state.workflow_runs.create_test_run(
            db, principal, workflow['id'],
            WorkflowTestRunInput(variables={'name': '张三'}, stream=False),
        )
        run_id = run.id
    not_resumable = await client.post(
        f'/api/v1/aigc/runs/{run_id}/resume', headers=alice,
        json={'idempotencyKey': uuid4().hex},
    )
    assert not_resumable.status_code == 409
    assert not_resumable.json()['code'] == 'RUN_NOT_RESUMABLE'

    cancelled = await client.post(f'/api/v1/aigc/runs/{run_id}/cancel', headers=alice)
    assert cancelled.status_code == 200, cancelled.text
    detail = (await client.get(
        f'/api/v1/aigc/runs/{run_id}', headers=alice,
    )).json()['data']
    assert detail['status'] == 'CANCELLED'
    assert detail['errorCode'] == 'RUN_CANCELLED'
    page = await events(stack, alice, run_id)
    assert [item['type'] for item in page['items']] == ['run.failed']
    assert page['items'][0]['data']['errorCode'] == 'RUN_CANCELLED'

    # Sub-agent runs carry parent_run_id and share the parent's principal.
    upstream = Upstream()
    use_upstream(stack['app'], upstream)
    agent = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': '子智能体', 'status': 'ENABLED', 'visibility': 'PRIVATE',
        'systemPrompt': '你是子智能体', 'reasoningModelId': stack['model_id'],
    })
    assert agent.status_code == 200, agent.text
    async with database.sessions() as db:
        agent_row_id = (await client.get(
            '/api/v1/aigc/agents', headers=alice,
        )).json()['data'][0]['id']
        revision_id = await db.scalar(
            select(AgentRevision.id).where(AgentRevision.agent_id == agent_row_id),
        )
    assert revision_id

    parent_workflow = await create_workflow(
        stack, alice, subagent_definition(revision_id), name='父流程',
    )
    await publish(stack, alice, parent_workflow['id'])
    response = await create_test_run(
        stack, alice, parent_workflow['id'], {'name': '张三'},
    )
    parent_id = response.json()['data']['id']
    await drain(stack)

    parent = (await client.get(
        f'/api/v1/aigc/runs/{parent_id}', headers=alice,
    )).json()['data']
    assert parent['status'] == 'COMPLETED', parent
    async with database.sessions() as db:
        child = await db.scalar(select(Run).where(Run.parent_run_id == parent_id))
        parent_row = await db.get(Run, parent_id)
    assert child is not None
    assert child.status == 'COMPLETED'
    assert child.principal_id == parent_row.principal_id
    assert child.agent_id == agent_row_id
