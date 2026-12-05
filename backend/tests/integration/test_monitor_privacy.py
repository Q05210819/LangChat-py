"""T12: agent market visibility, model-call monitoring and observability privacy.

The upstream model is a controlled ``httpx`` transport; no real provider, PostgreSQL or
Redis is needed. The tests assert the externally visible behaviour only:

* a private agent never enters another member's market, while organization sharing is a
  visibility rule and still requires the USE check (and a runnable status);
* statistics are aggregated from real ``ModelCall`` rows, keep unknown usage unknown
  instead of turning it into zero consumption, and snapshot billing dimensions;
* an operator allowed to read aggregates still cannot read another owner's prompts,
  replies, API key list or plaintext secret.
"""

import json
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import func, select

from app.auth.entities import User, UserRole
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.main import create_app
from app.observability.entities import ModelCall
from app.settings import Settings

PASSWORD = secrets.token_urlsafe(20)
MODEL_NAME = '计费模型'


class Body(httpx.AsyncByteStream):
    def __init__(self, pieces: list[bytes]):
        self.pieces = pieces

    async def __aiter__(self):
        for piece in self.pieces:
            yield piece

    async def aclose(self) -> None:
        return None


def chunk(delta: dict, finish: str | None = None) -> dict:
    return {
        'id': 'chatcmpl-upstream', 'object': 'chat.completion.chunk', 'created': 1,
        'model': 'test-chat',
        'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}],
    }


def success_body(text: str, usage: dict | None) -> bytes:
    pieces: list[object] = [
        chunk({'role': 'assistant'}),
        chunk({'content': text}),
        chunk({}, finish='stop'),
    ]
    if usage is not None:
        pieces.append({'choices': [], 'usage': usage})
    pieces.append('[DONE]')
    return b''.join(
        f'data: {piece if isinstance(piece, str) else json.dumps(piece)}\n\n'.encode()
        for piece in pieces
    )


class Upstream:
    """Success with usage, success without usage, or a hard upstream failure."""

    def __init__(self):
        self.seen: list[dict] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.seen.append(payload)
        marker = payload['messages'][-1]['content']
        if marker == 'F':
            return httpx.Response(500, json={'error': {'message': 'upstream exploded'}})
        if marker == 'U':
            body = success_body('回复U', None)
        else:
            usage = (
                {'prompt_tokens': 7, 'completion_tokens': 4, 'total_tokens': 11}
                if marker == 'A'
                else {'prompt_tokens': 9, 'completion_tokens': 5, 'total_tokens': 14}
            )
            body = success_body(f'回复{marker}', usage)
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'},
            stream=Body([body]),
        )


@dataclass
class Stack:
    client: httpx.AsyncClient
    database: object
    app: object
    agent_id: str
    model_id: str
    admin: dict
    alice: dict
    bob: dict
    ops: dict
    alice_id: str
    bob_id: str
    ops_id: str


async def login(client: httpx.AsyncClient, username: str):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


@pytest.fixture
async def stack(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "monitor.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        principal_run_limit=4,
        global_run_limit=8,
        run_timeout_seconds=5,
        model_idle_timeout_seconds=2,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            users = {}
            for username in ('alice', 'bob', 'ops'):
                user = User(
                    organization_id='org_default', username=username, status=1,
                    password_hash=hash_password(PASSWORD),
                )
                db.add(user)
                await db.flush()
                users[username] = user.id
            # role_ops carries aigc:monitor:model-call; alice/bob have no menu grant.
            db.add(UserRole(organization_id='org_default', user_id=users['ops'], role_id='role_ops'))

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            admin = await login(client, 'admin')
            model = await client.post('/api/v1/aigc/models', headers=admin, json={
                'name': MODEL_NAME, 'type': 'CHAT', 'provider': 'OPENAI_COMPATIBLE',
                'model': 'test-chat', 'baseUrl': 'http://model.test/v1',
                'apiKey': 'sk-test', 'contextWindow': 8192, 'maxToken': 1024,
                'billingType': 'TOKEN', 'inputPrice': 0.5, 'outputPrice': 1.5,
                'timesPrice': 0.01,
            })
            assert model.json()['data'] is True, model.text
            model_id = (await client.get(
                '/api/v1/aigc/models', headers=admin,
            )).json()['data'][0]['id']

            alice = await login(client, 'alice')
            bob = await login(client, 'bob')
            ops = await login(client, 'ops')
            created = await client.post('/api/v1/aigc/agents', headers=alice, json={
                'agentName': '测试助手', 'status': 'PUBLISHED', 'visibility': 'PRIVATE',
                'systemPrompt': '你是测试助手', 'reasoningModelId': model_id,
            })
            assert created.json()['data'] is True, created.text
            agent_id = (await client.get(
                '/api/v1/aigc/agents', headers=alice,
            )).json()['data'][0]['id']
            yield Stack(
                client, database, app, agent_id, model_id, admin, alice, bob, ops,
                users['alice'], users['bob'], users['ops'],
            )


def use_upstream(stack: Stack, upstream: Upstream) -> None:
    transport = httpx.MockTransport(upstream)
    stack.app.state.run_service.client_factory = lambda: httpx.AsyncClient(
        transport=transport,
    )


async def ask_user(stack: Stack, headers: dict, content: str) -> httpx.Response:
    return await stack.client.post('/api/v1/chat/completions', headers=headers, json={
        'agentId': stack.agent_id, 'stream': False,
        'messages': [{'role': 'user', 'content': content}],
    })


async def ask_key(stack: Stack, raw_key: str, content: str) -> httpx.Response:
    return await stack.client.post('/v1/chat/completions', headers={
        'Authorization': f'Bearer {raw_key}',
    }, json={
        'model': 'agent', 'stream': False,
        'messages': [{'role': 'user', 'content': content}],
    })


async def monitor_overview(stack: Stack, headers: dict, window: int | None = None):
    params = {} if window is None else {'windowDays': window}
    return await stack.client.get(
        '/api/v1/monitor/model-calls/overview', headers=headers, params=params,
    )


async def explore_overview(stack: Stack, headers: dict):
    return await stack.client.get('/api/v1/explore/overview', headers=headers)


async def market(stack: Stack, headers: dict) -> list[dict]:
    response = await stack.client.get('/api/v1/market/agents', headers=headers)
    assert response.status_code == 200, response.text
    return response.json()['data']


async def list_agents(stack: Stack, headers: dict) -> list[dict]:
    response = await stack.client.get('/api/v1/aigc/agents', headers=headers)
    assert response.status_code == 200, response.text
    return response.json()['data']


async def create_agent(
    stack: Stack, headers: dict, name: str, *,
    status: str = 'PUBLISHED', visibility: str = 'PRIVATE',
) -> dict:
    response = await stack.client.post('/api/v1/aigc/agents', headers=headers, json={
        'agentName': name, 'status': status, 'visibility': visibility,
        'systemPrompt': '测试', 'reasoningModelId': stack.model_id,
    })
    assert response.json()['data'] is True, response.text
    rows = [row for row in await list_agents(stack, headers) if row['agentName'] == name]
    assert len(rows) == 1
    return rows[0]


async def create_key(stack: Stack, headers: dict, name: str = 'CI') -> dict:
    response = await stack.client.post(
        f'/api/v1/aigc/agents/{stack.agent_id}/api-keys', headers=headers,
        json={'name': name},
    )
    assert response.status_code == 200, response.text
    return response.json()['data']


async def test_private_agent_never_enters_market_and_org_share_keeps_use_rule(
    stack: Stack,
):
    # Private + published: visible to its owner only, and never runnable by others.
    assert await market(stack, stack.alice) == [
        row for row in await list_agents(stack, stack.alice)
        if row['visibility'] == 'PRIVATE'
    ]
    assert await market(stack, stack.bob) == []
    assert await list_agents(stack, stack.bob) == []
    denied = await ask_user(stack, stack.bob, 'A')
    assert denied.status_code == 403

    # Organization sharing widens visibility, not the USE decision; once shared the
    # ordinary member can see it in both the management list and the market and run it.
    updated = await stack.client.put(
        f'/api/v1/aigc/agents/{stack.agent_id}', headers=stack.alice,
        json={'visibility': 'ORG'},
    )
    assert updated.json()['data'] is True
    use_upstream(stack, Upstream())
    assert [row['id'] for row in await list_agents(stack, stack.bob)] == [stack.agent_id]
    assert [row['id'] for row in await market(stack, stack.bob)] == [stack.agent_id]
    assert (await ask_user(stack, stack.bob, 'A')).status_code == 200

    # A draft is organization-visible for management but is not offered in the market.
    draft = await create_agent(stack, stack.alice, '组织草稿', status='DRAFT',
                               visibility='ORG')
    assert draft['id'] in {row['id'] for row in await list_agents(stack, stack.bob)}
    assert draft['id'] not in {row['id'] for row in await market(stack, stack.bob)}

    # Another member's private published agent stays invisible to the whole market.
    bob_private = await create_agent(stack, stack.bob, 'Bob 私有')
    assert bob_private['id'] not in {row['id'] for row in await market(stack, stack.alice)}
    assert bob_private['id'] in {row['id'] for row in await market(stack, stack.bob)}

    # Disabling removes the shared agent from the market and blocks new runs.
    await stack.client.put(
        f'/api/v1/aigc/agents/{stack.agent_id}', headers=stack.alice,
        json={'status': 'DISABLED'},
    )
    assert stack.agent_id not in {row['id'] for row in await market(stack, stack.bob)}
    assert (await ask_user(stack, stack.bob, 'A')).status_code == 403


async def test_monitor_empty_window_is_a_real_zero_state(stack: Stack):
    response = await monitor_overview(stack, stack.admin)
    assert response.status_code == 200, response.text
    data = response.json()['data']
    assert data['windowDays'] == 7
    assert [metric['label'] for metric in data['metrics']] == [
        '调用总量', 'Token 消耗', '平均耗时', '调用成功率',
    ]
    assert [metric['value'] for metric in data['metrics']] == ['0', '0', '0 ms', '100.0%']
    assert [metric['hint'] for metric in data['metrics']] == [
        '统计窗口内的模型调用次数', '输入与输出 Token 合计',
        '单次模型调用的平均响应时间', '当前窗口无失败调用',
    ]
    assert [metric['tone'] for metric in data['metrics']] == [
        'primary', 'success', 'warning', 'success',
    ]
    assert data['callCount'] == 0
    assert data['totalTokens'] == 0
    assert data['errorCount'] == 0
    assert data['avgDuration'] == 0
    assert data['unknownUsageCount'] == 0
    assert Decimal(str(data['totalAmount'])) == Decimal('0')
    assert len(data['trend']) == 7
    assert all(point['callCount'] == 0 and point['tokenCount'] == 0
               for point in data['trend'])
    assert data['trend'][-1]['date'] == datetime.now().strftime('%m-%d')
    assert data['providerDistribution'] == []
    assert data['callTypeDistribution'] == []
    assert data['sceneDistribution'] == []
    assert data['topModels'] == []
    assert data['recentCalls'] == []

    # Invalid windows fall back to 7 days, large windows clamp to 90.
    assert (await monitor_overview(stack, stack.admin, 0)).json()['data']['windowDays'] == 7
    clamped = (await monitor_overview(stack, stack.admin, 500)).json()['data']
    assert clamped['windowDays'] == 90
    assert len(clamped['trend']) == 90


async def test_monitor_aggregates_real_calls_with_snapshots_and_unknown_usage(
    stack: Stack,
):
    use_upstream(stack, Upstream())
    success = await ask_user(stack, stack.alice, 'A')
    assert success.status_code == 200, success.text
    failure = await ask_user(stack, stack.alice, 'F')
    assert failure.status_code == 502, failure.text

    response = await monitor_overview(stack, stack.admin)
    assert response.status_code == 200, response.text
    data = response.json()['data']
    assert data['windowDays'] == 7
    metrics = {metric['label']: metric for metric in data['metrics']}
    assert metrics['调用总量']['value'] == '2'
    assert metrics['Token 消耗']['value'] == '11'
    assert re.fullmatch(r'\d+ ms', metrics['平均耗时']['value'])
    assert metrics['调用成功率']['value'] == '50.0%'
    assert metrics['调用成功率']['hint'] == '失败 1 次'
    assert metrics['调用成功率']['tone'] == 'error'

    assert data['callCount'] == 2
    assert data['totalTokens'] == 11
    assert data['errorCount'] == 1
    assert data['unknownUsageCount'] == 1
    assert isinstance(data['avgDuration'], int)
    assert Decimal(str(data['totalAmount'])) == Decimal('0.0095')
    assert data['currency'] == 'CNY'

    last = data['trend'][-1]
    assert last['callCount'] == 2 and last['tokenCount'] == 11
    assert data['providerDistribution'] == [
        {'name': 'OPENAI_COMPATIBLE', 'callCount': 2, 'tokenCount': 11},
    ]
    assert data['callTypeDistribution'] == [
        {'name': 'CHAT', 'callCount': 2, 'tokenCount': 11},
    ]
    assert data['sceneDistribution'] == [
        {'name': 'AGENT_CHAT', 'callCount': 2, 'tokenCount': 11},
    ]
    assert data['topModels'] == [{
        'modelId': stack.model_id, 'modelName': MODEL_NAME,
        'provider': 'OPENAI_COMPATIBLE', 'callCount': 2, 'tokenCount': 11,
        'avgDuration': data['avgDuration'], 'errorCount': 1,
    }]
    assert len(data['recentCalls']) == 2
    assert {call['status'] for call in data['recentCalls']} == {'SUCCESS', 'ERROR'}
    for call in data['recentCalls']:
        assert call['modelName'] == MODEL_NAME
        assert call['provider'] == 'OPENAI_COMPATIBLE'
        assert call['callType'] == 'CHAT'
        assert call['scene'] == 'AGENT_CHAT'
        assert isinstance(call['createTime'], int)
        assert isinstance(call['duration'], int)
        assert 'content' not in call and 'message' not in call
    by_status = {call['status']: call for call in data['recentCalls']}
    assert by_status['SUCCESS']['totalToken'] == 11
    assert by_status['ERROR']['totalToken'] is None

    async with stack.database.sessions() as db:
        rows = list(await db.scalars(select(ModelCall).order_by(ModelCall.create_time)))
    assert len(rows) == 2
    by_status = {row.status: row for row in rows}
    assert set(by_status) == {'SUCCESS', 'ERROR'}
    completed = by_status['SUCCESS']
    assert completed.model_id == stack.model_id
    assert completed.model_name == MODEL_NAME
    assert completed.provider == 'OPENAI_COMPATIBLE'
    assert completed.call_type == 'CHAT'
    assert completed.scene == 'AGENT_CHAT'
    assert completed.billing_type == 'TOKEN'
    assert Decimal(str(completed.input_price)) == Decimal('0.5')
    assert Decimal(str(completed.output_price)) == Decimal('1.5')
    assert Decimal(str(completed.times_price)) == Decimal('0.01')
    assert Decimal(str(completed.amount)) == Decimal('0.0095')
    assert completed.total_tokens == 11
    failed = by_status['ERROR']
    assert failed.amount is None
    assert failed.total_tokens is None
    assert failed.error_code == 'MODEL_UPSTREAM_ERROR'


async def test_unknown_usage_is_not_reported_as_zero_consumption(stack: Stack):
    use_upstream(stack, Upstream())
    response = await ask_user(stack, stack.alice, 'U')
    assert response.status_code == 200, response.text
    assert response.json()['data']['usage'] is None

    data = (await monitor_overview(stack, stack.admin)).json()['data']
    assert data['callCount'] == 1
    assert data['totalTokens'] == 0
    assert data['unknownUsageCount'] == 1
    # Unknown usage is not a zero-priced call: there is no honest amount to report.
    assert data['totalAmount'] is None
    assert data['recentCalls'][0]['totalToken'] is None

    async with stack.database.sessions() as db:
        row = await db.scalar(select(ModelCall))
    assert row.status == 'SUCCESS'
    assert row.total_tokens is None
    assert row.amount is None


async def test_ops_reads_aggregates_but_not_private_prompts_or_secrets(stack: Stack):
    use_upstream(stack, Upstream())
    key = await create_key(stack, stack.alice)
    raw = key['apiKey']
    assert (await ask_key(stack, raw, 'A')).status_code == 200

    # The operations role is allowed to read aggregate model-call statistics.
    monitor = await monitor_overview(stack, stack.ops)
    assert monitor.status_code == 200, monitor.text
    data = monitor.json()['data']
    assert data['callCount'] == 1
    assert data['totalTokens'] == 11
    # Aggregates never carry prompt or reply content.
    assert '回复A' not in monitor.text

    # Ordinary members cannot open the monitor page at all.
    assert (await monitor_overview(stack, stack.bob)).status_code == 403

    # Nor can operations read the owner's key list, secret or transcript, or mutate the
    # private agent, despite being able to see the aggregate counters.
    assert (await stack.client.get(
        f'/api/v1/aigc/agents/{stack.agent_id}/api-keys', headers=stack.ops,
    )).status_code == 403
    assert (await stack.client.get(
        f"/api/v1/aigc/agents/api-keys/{key['id']}/secret", headers=stack.ops,
    )).status_code == 403
    messages = await stack.client.get(
        f"/api/v1/aigc/agents/api-keys/{key['id']}/messages", headers=stack.ops,
    )
    assert messages.status_code == 403
    assert '回复A' not in messages.text
    assert (await stack.client.put(
        f'/api/v1/aigc/agents/{stack.agent_id}', headers=stack.ops,
        json={'description': 'tampered'},
    )).status_code == 403

    # The private published agent stays out of the operations market.
    assert stack.agent_id not in {row['id'] for row in await market(stack, stack.ops)}

    # The owner gets a per-key aggregate breakdown, with no message content either.
    stats = await stack.client.get(
        f'/api/v1/market/agents/{stack.agent_id}/stats', headers=stack.alice,
        params={'windowDays': 7},
    )
    assert stats.status_code == 200, stats.text
    stats_data = stats.json()['data']
    assert stats_data['agentId'] == stack.agent_id
    assert stats_data['callCount'] == 1
    assert stats_data['inputTokens'] == 7
    assert stats_data['outputTokens'] == 4
    assert stats_data['totalTokens'] == 11
    assert stats_data['unknownUsageCount'] == 0
    assert stats_data['errorCount'] == 0
    assert Decimal(str(stats_data['totalAmount'])) == Decimal('0.0095')
    assert len(stats_data['apiKeys']) == 1
    breakdown = stats_data['apiKeys'][0]
    assert breakdown['id'] == key['id']
    assert breakdown['name'] == 'CI'
    assert breakdown['callCount'] == 1
    assert breakdown['totalTokens'] == 11
    assert isinstance(breakdown['lastCallTime'], int)
    assert '回复A' not in stats.text

    # Statistics are owner-only; other members and operations are rejected.
    assert (await stack.client.get(
        f'/api/v1/market/agents/{stack.agent_id}/stats', headers=stack.ops,
    )).status_code == 403
    assert (await stack.client.get(
        f'/api/v1/market/agents/{stack.agent_id}/stats', headers=stack.bob,
    )).status_code == 403


async def test_explore_uses_real_organization_data_without_demo_numbers(stack: Stack):
    async with stack.database.sessions() as db:
        expected_users = await db.scalar(
            select(func.count(User.id)).where(User.organization_id == 'org_default'),
        )
    use_upstream(stack, Upstream())

    before = await explore_overview(stack, stack.alice)
    assert before.status_code == 200, before.text
    before_data = before.json()['data']
    metrics = before_data['coreMetrics']
    assert [metric['label'] for metric in metrics] == [
        '消息数量', 'Token 消耗量', '用户数量', '应用数量',
    ]
    assert [metric['value'] for metric in metrics] == [
        '0', '0', str(expected_users), '1',
    ]
    assert [metric['description'] for metric in metrics] == [
        '近 7 天消息总量。', '近 7 天输入+输出 Token 总量。',
        '近 7 天新增用户数量。', '当前已配置智能体应用总数（含草稿与发布）。',
    ]
    assert metrics[0]['hint'] == '较前 7 天 持平'
    assert metrics[1]['hint'] == '较前 7 天 持平'
    assert metrics[2]['hint'] == f'较前 7 天 +{expected_users}'
    assert metrics[3]['hint'] == '已发布 1'
    assert [metric['tone'] for metric in metrics] == [
        'primary', 'primary', 'success', 'primary',
    ]
    for section in ('governanceMetrics', 'documentMetrics', 'providerMetrics',
                    'recentActivities'):
        assert before_data[section] == []
    assert [series['key'] for series in before_data['trendSeries']] == [
        'message', 'token', 'user',
    ]

    assert (await ask_user(stack, stack.alice, 'A')).status_code == 200

    after_data = (await explore_overview(stack, stack.bob)).json()['data']
    metrics = {metric['label']: metric for metric in after_data['coreMetrics']}
    assert metrics['消息数量']['value'] == '2'
    assert metrics['Token 消耗量']['value'] == '11'
    assert metrics['消息数量']['hint'] == '较前 7 天 +2'
    assert metrics['Token 消耗量']['hint'] == '较前 7 天 +11'

    series = {item['key']: item for item in after_data['trendSeries']}
    assert [series[key]['label'] for key in ('message', 'token', 'user')] == [
        '消息量趋势', 'Token 消耗趋势', '新增用户趋势',
    ]
    assert [series[key]['unit'] for key in ('message', 'token', 'user')] == [
        '条', 'tokens', '人',
    ]
    for key in ('message', 'token', 'user'):
        assert len(series[key]['points']) == 7
        assert all(set(point) == {'date', 'value'} for point in series[key]['points'])
    assert series['message']['points'][-1]['value'] == 2
    assert series['token']['points'][-1]['value'] == 11
    assert series['user']['points'][-1]['value'] == expected_users
    assert series['message']['points'][-1]['date'] == datetime.now().strftime('%m-%d')

    # Explore is an authenticated home overview, not an operator-only page.
    for headers in (stack.alice, stack.bob, stack.ops, stack.admin):
        assert (await explore_overview(stack, headers)).status_code == 200
