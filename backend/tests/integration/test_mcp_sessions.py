"""MCP: real Streamable HTTP sessions, auth, timeouts, config rotation and STDIO gating.

The network tests start a real MCP server (the official SDK's Starlette app) under uvicorn
on a free loopback port. Only the chat model upstream is controlled. The STDIO tests prove
the remote-engine gate fails closed without ever starting Docker.
"""

import asyncio
import json
import secrets
import threading
import time

import httpx
import pytest
import uvicorn
from cryptography.fernet import Fernet
from mcp.server.mcpserver import MCPServer
from pydantic import SecretStr
from starlette.responses import JSONResponse

import app.mcp.entities  # noqa: F401  registers aigc_mcp for create_all
from app.api.errors import PlatformError
from app.auth.entities import User, UserRole
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.main import create_app
from app.mcp.entities import McpServer
from app.settings import Settings
from app.tools.mcp import McpManager, config_fingerprint
from app.tools.mcp_stdio import build_launch
from app.tools.types import ToolCall

ORG = 'org_default'
PASSWORD = secrets.token_urlsafe(20)


class Guard:
    """Pure ASGI guard: counts requests, records auth headers, can delay or reject."""

    def __init__(self, app, owner, require_header=None, delay=0.0):
        self.app = app
        self.owner = owner
        self.require_header = require_header
        self.delay = delay

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        self.owner.requests += 1
        headers = {key.decode().lower(): value.decode() for key, value in scope['headers']}
        self.owner.auth_headers.append(headers.get('authorization'))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.require_header is not None and headers.get('authorization') != self.require_header:
            response = JSONResponse({'error': 'unauthorized'}, status_code=401)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class EchoMcpServer:
    def __init__(self, *, require_header=None, delay=0.0):
        self.requests = 0
        self.auth_headers: list[str | None] = []
        self.mcp = MCPServer('echo-server')
        self.app = self.mcp.streamable_http_app(stateless_http=True)
        self.app.add_middleware(
            Guard, owner=self, require_header=require_header, delay=delay,
        )

        @self.mcp.tool()
        async def echo(text: str) -> str:
            """Echo the provided text back."""
            return f'echo:{text}'

        @self.mcp.tool()
        async def slow() -> str:
            """Sleep longer than the configured tool timeout."""
            await asyncio.sleep(3)
            return 'late'

        @self.mcp.tool()
        async def fail() -> str:
            """Always fail."""
            raise RuntimeError('boom')


class RunningMcp:
    def __init__(self, test_server: EchoMcpServer):
        self.test_server = test_server
        self.server = uvicorn.Server(uvicorn.Config(
            test_server.app, host='127.0.0.1', port=0,
            log_level='warning', lifespan='on',
        ))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.url = ''

    def __enter__(self):
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError('MCP test server did not start')
            time.sleep(0.01)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f'http://127.0.0.1:{port}/mcp'
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(5)


def server_row(url: str, **overrides) -> McpServer:
    values = {
        'id': 'srv_' + secrets.token_hex(4),
        'organization_id': ORG,
        'name': 'Echo Server',
        'transport': 'HTTP',
        'sse_url': url,
        'authorized': True,
        'create_time': 1,
        'update_time': 1,
    }
    values.update(overrides)
    return McpServer(**values)


def manager(**overrides) -> McpManager:
    values = {'mcp_connect_timeout_seconds': 1, 'mcp_tool_timeout_seconds': 1}
    values.update(overrides)
    return McpManager(Settings(_env_file=None, **values))


@pytest.fixture
async def mcp_app(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "mcp.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        file_root=tmp_path / 'files',
        mcp_connect_timeout_seconds=2,
        mcp_tool_timeout_seconds=2,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            db.add(User(id='alice', organization_id=ORG, username='alice', status=1,
                        password_hash=hash_password(PASSWORD)))
            db.add(UserRole(organization_id=ORG, user_id='alice', role_id='role_ops'))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, app


async def login(client) -> dict:
    response = await client.post('/api/v1/auth/login', json={
        'username': 'alice', 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def create_mcp(client, headers, **body) -> str:
    response = await client.post('/api/v1/aigc/mcp', headers=headers, json=body)
    assert response.status_code == 200, response.text
    listing = (await client.get('/api/v1/aigc/mcp', headers=headers)).json()['data']
    return next(item['id'] for item in listing if item['name'] == body['name'])


async def test_network_discovery_call_and_crud(mcp_app):
    client, app = mcp_app
    alice = await login(client)

    with RunningMcp(EchoMcpServer()) as running:
        response = await client.post('/api/v1/aigc/mcp', headers=alice, json={
            'name': 'Echo Server',
            'description': '测试 MCP',
            'transport': 'HTTP',
            'sseUrl': running.url,
            'headers': {'Authorization': 'Bearer A'},
            'tags': ['demo', 'echo'],
            'authorized': True,
            'timeout': 10,
        })
        assert response.status_code == 200, response.text
        listing = (await client.get('/api/v1/aigc/mcp', headers=alice)).json()['data']
        assert len(listing) == 1
        server = listing[0]
        assert server['name'] == 'Echo Server'
        assert server['transport'] == 'HTTP'
        assert json.loads(server['headers']) == {'Authorization': 'Bearer A'}
        assert json.loads(server['tags']) == ['demo', 'echo']
        assert server['authorized'] is True

        updated = await client.put(
            f'/api/v1/aigc/mcp/{server["id"]}', headers=alice,
            json={'description': '更新后的说明', 'timeout': 20},
        )
        assert updated.status_code == 200, updated.text
        detail = (await client.get(
            f'/api/v1/aigc/mcp/{server["id"]}', headers=alice,
        )).json()['data']
        assert detail['description'] == '更新后的说明'
        assert detail['timeout'] == 20
        assert json.loads(detail['headers']) == {'Authorization': 'Bearer A'}

        row = server_row(running.url, name='Echo Server', headers=detail['headers'])
        mgr = manager()
        tools = await mgr.list_tools(row)
        assert {tool.name for tool in tools} == {'echo', 'slow', 'fail'}

        run = await mgr.open_run([row])
        assert run.errors == []
        assert [spec.name for spec in run.registry.specs()] == [
            'echo-server__echo', 'echo-server__slow', 'echo-server__fail',
        ]
        result = await run.registry.execute(
            ToolCall(id='call-1', name='echo-server__echo', arguments='{"text": "你好"}'),
            timeout_seconds=5,
        )
        assert result.status == 'completed'
        assert result.content == 'echo:你好'
        await run.aclose()

        deleted = await client.delete(
            f'/api/v1/aigc/mcp/{server["id"]}', headers=alice,
        )
        assert deleted.status_code == 200, deleted.text
        assert (await client.get('/api/v1/aigc/mcp', headers=alice)).json()['data'] == []


async def test_auth_failure_and_config_fingerprint_rotation(mcp_app):
    client, app = mcp_app
    alice = await login(client)
    with RunningMcp(EchoMcpServer(require_header='Bearer A')) as running:
        server_id = await create_mcp(
            client, alice, name='受保护 MCP', transport='HTTP', sseUrl=running.url,
            authorized=True,
        )
        row = (await client.get(
            f'/api/v1/aigc/mcp/{server_id}', headers=alice,
        )).json()['data']
        mgr = manager()
        with pytest.raises(PlatformError) as denied:
            await mgr.list_tools(server_row(running.url, name='受保护 MCP'))
        assert denied.value.code == 'MCP_AUTH_FAILED'
        assert denied.value.http_status == 403

        with pytest.raises(PlatformError) as denied:
            await mgr.list_tools(server_row(
                running.url, name='受保护 MCP',
                headers=json.dumps({'Authorization': 'Bearer wrong'}),
            ))
        assert denied.value.code == 'MCP_AUTH_FAILED'

        before = config_fingerprint(server_row(
            running.url, name='受保护 MCP',
            headers=json.dumps({'Authorization': 'Bearer A'}),
        ))
        rotated = await client.put(
            f'/api/v1/aigc/mcp/{server_id}', headers=alice,
            json={'headers': {'Authorization': 'Bearer B'}},
        )
        assert rotated.status_code == 200, rotated.text
        after = config_fingerprint(server_row(
            running.url, name='受保护 MCP',
            headers=json.dumps({'Authorization': 'Bearer B'}),
        ))
        assert before != after

        tools = await mgr.list_tools(server_row(
            running.url, name='受保护 MCP',
            headers=json.dumps({'Authorization': 'Bearer A'}),
        ))
        assert {tool.name for tool in tools} == {'echo', 'slow', 'fail'}
        assert row['headers'] is None


async def test_connect_timeout_and_tool_timeout():
    with RunningMcp(EchoMcpServer(delay=3)) as running:
        mgr = manager(mcp_connect_timeout_seconds=0.2, mcp_tool_timeout_seconds=0.2)
        with pytest.raises(PlatformError) as timed_out:
            await mgr.list_tools(server_row(running.url))
        assert timed_out.value.code == 'MCP_CONNECT_TIMEOUT'
        assert timed_out.value.http_status == 504

    with RunningMcp(EchoMcpServer()) as running:
        mgr = manager(mcp_tool_timeout_seconds=0.2)
        run = await mgr.open_run([server_row(running.url)])
        slow = await run.registry.execute(
            ToolCall(id='call-1', name='echo-server__slow', arguments='{}'),
            timeout_seconds=5,
        )
        assert slow.status == 'failed'
        assert '超时' in slow.content

        failed = await run.registry.execute(
            ToolCall(id='call-2', name='echo-server__fail', arguments='{}'),
            timeout_seconds=5,
        )
        assert failed.status == 'failed'
        assert '工具执行失败' in failed.content
        assert 'Error executing tool fail' in failed.content
        await run.aclose()


async def test_sessions_are_per_run_and_credentials_are_not_reused():
    with RunningMcp(EchoMcpServer()) as running:
        mgr = manager()
        first = server_row(
            running.url, headers=json.dumps({'Authorization': 'Bearer A'}),
        )
        run1 = await mgr.open_run([first])
        assert run1.errors == []
        await run1.aclose()

        second = server_row(
            running.url, headers=json.dumps({'Authorization': 'Bearer B'}),
        )
        run2 = await mgr.open_run([second])
        assert run2.errors == []
        await run2.aclose()

        # Each run initializes and lists tools on its own connection: no session cache.
        assert running.test_server.requests >= 4
        assert running.test_server.auth_headers[:1] == ['Bearer A']
        assert 'Bearer B' in running.test_server.auth_headers


async def test_disabled_and_unknown_servers(mcp_app):
    client, app = mcp_app
    alice = await login(client)
    service = app.state.mcp_service
    async with app.state.database.sessions.begin() as db:
        disabled = McpServer(
            id='srv_disabled', organization_id=ORG, name='停用 MCP', transport='HTTP',
            sse_url='http://127.0.0.1:1/mcp', authorized=False,
            create_time=1, update_time=1,
        )
        db.add(disabled)
    from app.auth.principal import Principal
    principal = Principal(
        kind='USER', subject_id='alice', organization_id=ORG, user_id='alice',
        permissions=frozenset(),
    )
    async with app.state.database.sessions.begin() as db:
        assert await service.for_run(db, principal, ['srv_disabled']) == []
        with pytest.raises(PlatformError) as missing:
            await service.for_run(db, principal, ['srv_missing'])
        assert missing.value.code == 'AGENT_MCP_NOT_FOUND'

    model = await client.post('/api/v1/aigc/models', headers=alice, json={
        'name': '对话模型', 'type': 'CHAT', 'provider': 'OPENAI_COMPATIBLE',
        'model': 'test-chat', 'baseUrl': 'http://model.test/v1', 'apiKey': 'sk-test',
        'contextWindow': 8192, 'maxToken': 512,
    })
    assert model.status_code == 200, model.text
    listing = (await client.get('/api/v1/aigc/models', headers=alice)).json()['data']
    model_id = next(item['id'] for item in listing if item['name'] == '对话模型')

    rejected = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': 'MCP 智能体', 'status': 'ENABLED', 'visibility': 'PRIVATE',
        'reasoningModelId': model_id, 'mcpIds': ['srv_missing'],
    })
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()['code'] == 'AGENT_MCP_NOT_FOUND'


async def test_stdio_fails_closed_and_validates_launch(tmp_path):
    stdio = server_row('', name='STDIO MCP', transport='STDIO', docker_image='ghcr.io/x/mcp:1')
    with pytest.raises(PlatformError) as unconfigured:
        await manager().list_tools(stdio)
    assert unconfigured.value.code == 'MCP_STDIO_NOT_CONFIGURED'

    certs = tmp_path / 'certs'
    certs.mkdir()
    settings = Settings(
        _env_file=None,
        mcp_engine_enabled=True,
        mcp_engine_docker_host='tcp://10.0.0.5:2376',
        mcp_engine_cert_path=str(certs),
        mcp_engine_allowed_images=('ghcr.io/x/mcp:1',),
        mcp_engine_memory_limit='256m',
        mcp_engine_cpus=0.5,
        mcp_engine_pids_limit=64,
    )
    stdio = server_row(
        '', name='STDIO MCP', transport='STDIO', docker_image='ghcr.io/x/mcp:1',
        mcp_json=json.dumps({
            'mcpServers': {'demo': {'args': ['--flag', 'value'], 'env': {'TOKEN': 't'}}},
        }),
    )
    launch = build_launch(settings, stdio)
    assert launch.command == 'docker'
    assert launch.env['DOCKER_HOST'] == 'tcp://10.0.0.5:2376'
    assert launch.env['DOCKER_TLS_VERIFY'] == '1'
    assert launch.env['DOCKER_CERT_PATH'] == str(certs)
    assert launch.args[0] == '-H'
    assert 'run' in launch.args and '--rm' in launch.args and '-i' in launch.args
    assert '--memory' in launch.args and '256m' in launch.args
    assert '--cpus' in launch.args and '0.5' in launch.args
    assert '--pids-limit' in launch.args and '64' in launch.args
    assert '--security-opt' in launch.args and 'no-new-privileges' in launch.args
    assert '-v' not in launch.args
    assert not any('docker.sock' in arg for arg in launch.args)
    image_index = launch.args.index('ghcr.io/x/mcp:1')
    assert launch.args[image_index + 1:] == ('--flag', 'value')
    assert launch.args[launch.args.index('-e') + 1] == 'TOKEN=t'
    assert launch.container_name.startswith('langchat-mcp-')

    denied = server_row(
        '', name='STDIO MCP', transport='STDIO', docker_image='evil/image:latest',
    )
    with pytest.raises(PlatformError) as image_denied:
        build_launch(settings, denied)
    assert image_denied.value.code == 'MCP_ENGINE_IMAGE_DENIED'

    local = Settings(
        _env_file=None,
        mcp_engine_enabled=True,
        mcp_engine_docker_host='unix:///var/run/docker.sock',
        mcp_engine_allowed_images=('ghcr.io/x/mcp:1',),
    )
    with pytest.raises(PlatformError) as socket_denied:
        build_launch(local, stdio)
    assert socket_denied.value.code == 'MCP_STDIO_NOT_CONFIGURED'


class ToolUpstream:
    """Ask for the advertised MCP tool first, then answer using its result."""

    def __init__(self):
        self.chat_requests = []
        self.tool_name = ''

    async def __call__(self, request):
        body = json.loads(request.content)
        self.chat_requests.append(body)
        if not self.tool_name:
            self.tool_name = body['tools'][0]['function']['name']
        if body['messages'][-1]['role'] == 'tool':
            events = [
                {'choices': [{'index': 0, 'delta': {'role': 'assistant'},
                              'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {'content': 'MCP 工具已返回结果'},
                              'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]},
            ]
        else:
            events = [
                {'choices': [{'index': 0, 'delta': {'role': 'assistant'},
                              'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {'tool_calls': [{
                    'index': 0,
                    'id': 'call-mcp-1',
                    'type': 'function',
                    'function': {
                        'name': self.tool_name,
                        'arguments': json.dumps({'text': '你好'}),
                    },
                }]}, 'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}]},
            ]
        payload = ''.join(
            f'data: {json.dumps(event, ensure_ascii=False)}\n\n' for event in events
        ) + 'data: [DONE]\n\n'
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'}, content=payload.encode(),
        )


def parse_events(raw):
    events = []
    for block in raw.split('\n\n'):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith('data:') and line[5:].strip() != '[DONE]':
                events.append(json.loads(line[5:].strip()))
    return events


async def test_run_executes_mcp_tool_and_continues(mcp_app):
    client, app = mcp_app
    alice = await login(client)
    with RunningMcp(EchoMcpServer()) as running:
        mcp_id = await create_mcp(
            client, alice, name='Echo Server', transport='HTTP',
            sseUrl=running.url, authorized=True,
        )
        model = await client.post('/api/v1/aigc/models', headers=alice, json={
            'name': '对话模型', 'type': 'CHAT', 'provider': 'OPENAI_COMPATIBLE',
            'model': 'test-chat', 'baseUrl': 'http://model.test/v1', 'apiKey': 'sk-test',
            'contextWindow': 8192, 'maxToken': 512,
        })
        assert model.status_code == 200, model.text
        listing = (await client.get('/api/v1/aigc/models', headers=alice)).json()['data']
        model_id = next(item['id'] for item in listing if item['name'] == '对话模型')

        agent = await client.post('/api/v1/aigc/agents', headers=alice, json={
            'agentName': 'MCP 智能体', 'status': 'ENABLED', 'visibility': 'PRIVATE',
            'reasoningModelId': model_id, 'mcpIds': [mcp_id],
        })
        assert agent.status_code == 200, agent.text
        agents = (await client.get('/api/v1/aigc/agents', headers=alice)).json()['data']
        agent_id = next(item['id'] for item in agents if item['agentName'] == 'MCP 智能体')

        upstream = ToolUpstream()
        app.state.run_service.client_factory = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(upstream),
        )
        response = await client.post('/api/v1/chat/completions', headers=alice, json={
            'agentId': agent_id,
            'messages': [{'role': 'user', 'content': '请调用 MCP 工具'}],
            'stream': True,
        })
        assert response.status_code == 200, response.text
        events = parse_events(response.text)
        tool_events = [
            event['choices'][0]['delta']['event'] for event in events
            if 'event' in event['choices'][0]['delta']
            and event['choices'][0]['delta']['event'].get('type') == 'tool'
        ]
        before = [event for event in tool_events if event['name'] == 'tool.before']
        executed = [event for event in tool_events if event['name'] == 'tool.executed']
        assert len(before) == 1 and len(executed) == 1
        assert before[0]['tool_name'] == 'echo-server__echo'
        assert executed[0]['status'] == 'completed'
        assert executed[0]['result'] == 'echo:你好'
        assert executed[0]['request_id'] == before[0]['request_id']

        deltas = [
            event['choices'][0]['delta'].get('content') for event in events
            if event['choices'][0]['delta'].get('content')
        ]
        assert 'MCP 工具已返回结果' in ''.join(deltas)
        assert len(upstream.chat_requests) == 2
        assert upstream.chat_requests[0]['tools'][0]['function']['name'] == (
            'echo-server__echo'
        )
        assert upstream.chat_requests[1]['messages'][-1]['role'] == 'tool'
        assert upstream.chat_requests[1]['messages'][-1]['content'] == 'echo:你好'
