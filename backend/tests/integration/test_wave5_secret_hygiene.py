"""Wave 5-F: secret hygiene for MCP, connectors, A2A and configuration columns.

Everything here runs against a real app stack (SQLite + seeded identity) so the assertions
cover the persistence boundary, not just helper functions: a secret that reaches the router
must be encrypted into the credential store, masked in every response, and absent from the
configuration columns. The no-key stack proves the fail-closed path (no master key means
secret-bearing writes are refused, never stored as plaintext).
"""

import argparse
import json
import secrets

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select

import app.a2a.entities  # noqa: F401  registers aigc_a2a_peer for create_all
import app.connectors.entities  # noqa: F401  registers connector tables for create_all
import app.mcp.entities  # noqa: F401  registers aigc_mcp for create_all
from app.a2a.entities import A2APeer
from app.auth.credentials import CredentialService
from app.auth.entities import Credential, User, UserRole, now_ms
from app.auth.principal import Principal
from app.auth.seed import seed
from app.auth.service import hash_password
from app.connectors.entities import CustomTool, OpenApiConnector
from app.db import Base, Database
from app.main import create_app
from app.mcp.entities import McpServer
from app.mcp.rekey import rekey_tenant_secrets
from app.mcp.service import HEADER_REFS_KEY
from app.settings import Settings
from app.tenancy.secret_audit import _main_async as audit_main_async
from app.tenancy.secret_audit import audit_secrets
from app.tools.outbound import OutboundClient

ORG = 'org_default'
PASSWORD = secrets.token_urlsafe(20)
PUBLIC_IP = '93.184.216.34'
MASK = '***'


def _settings(tmp_path, db_name: str, *, master_key: bool) -> Settings:
    return Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / db_name}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=(
            SecretStr(Fernet.generate_key().decode()) if master_key else None
        ),
        file_root=tmp_path / 'files',
        connector_timeout_seconds=2,
    )


async def _stack(tmp_path, db_name: str, *, master_key: bool):
    settings = _settings(tmp_path, db_name, master_key=master_key)

    class Stack:
        def __init__(self, client, app):
            self.client = client
            self.app = app
            self.settings = settings

        def __getitem__(self, index):
            return (self.client, self.app)[index]

    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            db.add(User(
                id='alice', organization_id=ORG, username='alice', status=1,
                password_hash=hash_password(PASSWORD),
            ))
            db.add(UserRole(organization_id=ORG, user_id='alice', role_id='role_ops'))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield Stack(client, app)


@pytest.fixture
async def stack(tmp_path):
    async for item in _stack(tmp_path, 'wave5.db', master_key=True):
        yield item


@pytest.fixture
async def nokey_stack(tmp_path):
    async for item in _stack(tmp_path, 'wave5_nokey.db', master_key=False):
        yield item


async def login(client) -> dict[str, str]:
    response = await client.post('/api/v1/auth/login', json={
        'username': 'alice', 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def create_mcp(client, auth, **body) -> str:
    response = await client.post('/api/v1/aigc/mcp', headers=auth, json=body)
    assert response.status_code == 200, response.text
    listing = (await client.get('/api/v1/aigc/mcp', headers=auth)).json()['data']
    return next(item['id'] for item in listing if item['name'] == body['name'])


async def mcp_row(app, server_id: str) -> McpServer:
    async with app.state.database.sessions() as db:
        return await db.scalar(select(McpServer).where(McpServer.id == server_id))


def principal() -> Principal:
    return Principal(
        kind='USER', subject_id='alice', organization_id=ORG, user_id='alice',
        permissions=frozenset(),
    )


async def secret_env_create(client, headers, **overrides):
    payload = {
        'name': 'Secret Env',
        'transport': 'STDIO',
        'dockerImage': 'ghcr.io/acme/mcp:1',
        'dockerHost': 'tcp://engine.internal:2376',
        'mcpJson': {'command': 'node', 'env': {
            'API_TOKEN': 'env-secret-value', 'MODE': 'prod',
        }},
        'authorized': True,
    }
    payload.update(overrides)
    return await client.post('/api/v1/aigc/mcp', headers=headers, json=payload)


# --- MCP: fail closed without a master key ------------------------------------------


async def test_mcp_without_master_key_refuses_to_store_secret_headers(nokey_stack):
    client, app = nokey_stack
    alice = await login(client)

    created = await client.post('/api/v1/aigc/mcp', headers=alice, json={
        'name': 'Plain', 'transport': 'HTTP', 'sseUrl': 'https://mcp.example.com/mcp',
    })
    assert created.status_code == 200, created.text
    plain_id = (await client.get('/api/v1/aigc/mcp', headers=alice)).json()['data'][0]['id']

    with_headers = await client.post('/api/v1/aigc/mcp', headers=alice, json={
        'name': 'With Headers', 'transport': 'HTTP',
        'sseUrl': 'https://mcp.example.com/mcp',
        'headers': {'Authorization': 'Bearer secret-token'},
    })
    assert with_headers.status_code == 503, with_headers.text
    assert with_headers.json()['code'] == 'ENCRYPTION_KEY_REQUIRED'

    with_env = await secret_env_create(client, alice, name='With Env')
    assert with_env.status_code == 503, with_env.text
    assert with_env.json()['code'] == 'ENCRYPTION_KEY_REQUIRED'

    updated = await client.put(f'/api/v1/aigc/mcp/{plain_id}', headers=alice, json={
        'headers': {'Authorization': 'Bearer secret-token'},
    })
    assert updated.status_code == 503, updated.text
    assert updated.json()['code'] == 'ENCRYPTION_KEY_REQUIRED'

    listing = (await client.get('/api/v1/aigc/mcp', headers=alice)).json()['data']
    assert [item['name'] for item in listing] == ['Plain']
    assert listing[0]['headers'] in (None, '{}')

    row = await mcp_row(app, plain_id)
    assert not row.headers or row.headers == '{}'
    assert 'secret-token' not in json.dumps(listing)

    async with app.state.database.sessions() as db:
        credentials = list(await db.scalars(select(Credential)))
    assert credentials == []


# --- MCP: store refs, mask responses, expand only for runs ---------------------------


async def test_mcp_secrets_are_masked_and_expand_only_at_run_time(stack):
    client, app = stack
    alice = await login(client)

    server_id = await create_mcp(
        client, alice, name='Secret Server', transport='STDIO',
        dockerImage='ghcr.io/acme/mcp:1', dockerHost='tcp://engine.internal:2376',
        headers={'X-Api-Key': 'header-secret-value'},
        mcpJson={'command': 'node', 'env': {
            'API_TOKEN': 'env-secret-value', 'MODE': 'prod',
        }},
        authorized=True, timeout=30,
    )

    listed = (await client.get(f'/api/v1/aigc/mcp/{server_id}', headers=alice)).json()['data']
    assert json.loads(listed['headers']) == {'X-Api-Key': MASK}
    config = json.loads(listed['mcpJson'])
    assert config['env']['API_TOKEN'] == MASK
    assert config['env']['MODE'] == 'prod'
    assert 'header-secret-value' not in json.dumps(listed)
    assert 'env-secret-value' not in json.dumps(listed)

    row = await mcp_row(app, server_id)
    refs = json.loads(row.headers)[HEADER_REFS_KEY]
    assert 'header-secret-value' not in row.headers
    assert 'header-secret-value' not in row.mcp_json
    assert json.loads(row.mcp_json)['env']['API_TOKEN']['$credential']

    async with app.state.database.sessions() as db:
        credentials = list(await db.scalars(select(Credential).where(
            Credential.purpose.like(f'mcp:{server_id}:%'),
        )))
        header_credential_id = refs['X-Api-Key']
        header_cipher = await db.get(Credential, header_credential_id)
    assert {item.purpose for item in credentials} == {
        f'mcp:{server_id}:header:x-api-key', f'mcp:{server_id}:env:API_TOKEN',
    }
    assert all('secret' not in item.ciphertext for item in credentials)
    assert header_cipher.ciphertext != 'header-secret-value'

    svc = app.state.mcp_service
    async with app.state.database.sessions() as db:
        servers = await svc.for_run(db, principal(), [server_id])
    assert len(servers) == 1
    assert json.loads(servers[0].headers) == {'X-Api-Key': 'header-secret-value'}
    assert json.loads(servers[0].mcp_json)['env'] == {
        'API_TOKEN': 'env-secret-value', 'MODE': 'prod',
    }
    # The stored row still carries references only: ``for_run`` returned a transient copy.
    row = await mcp_row(app, server_id)
    assert 'header-secret-value' not in row.headers

    echoed = await client.put(f'/api/v1/aigc/mcp/{server_id}', headers=alice, json={
        'headers': listed['headers'], 'mcpJson': listed['mcpJson'],
    })
    assert echoed.status_code == 200, echoed.text
    row = await mcp_row(app, server_id)
    assert json.loads(row.headers)[HEADER_REFS_KEY] == refs
    async with app.state.database.sessions() as db:
        servers = await svc.for_run(db, principal(), [server_id])
    assert json.loads(servers[0].headers) == {'X-Api-Key': 'header-secret-value'}
    assert json.loads(servers[0].mcp_json)['env']['API_TOKEN'] == 'env-secret-value'

    # A leaked credential id from this org is not resolvable in another organization.
    async with app.state.database.sessions() as db:
        assert await svc.credentials.read(db, 'org_other', header_credential_id) is None
        assert await svc.credentials.by_purpose(
            db, 'org_other', f'mcp:{server_id}:header:x-api-key',
        ) is None
        assert await svc.credentials.read(db, ORG, header_credential_id) == (
            'header-secret-value'
        )


# --- MCP: rekey CLI ----------------------------------------------------------------


def _legacy_row(server_id: str, **overrides) -> McpServer:
    values = {
        'id': server_id, 'organization_id': ORG, 'name': server_id,
        'transport': 'HTTP', 'sse_url': 'https://mcp.example.com/mcp',
        'authorized': True, 'create_time': now_ms(), 'update_time': now_ms(),
    }
    values.update(overrides)
    return McpServer(**values)


async def test_rekey_migrates_sealed_and_plaintext_idempotently(stack):
    client, app = stack
    svc = app.state.mcp_service
    sealed = svc._seal(json.dumps({'Authorization': 'sealed-header-value'}))
    assert '__mcp_headers_v1__' in sealed

    async with app.state.database.sessions.begin() as db:
        db.add(_legacy_row('srv_sealed', headers=sealed))
        db.add(_legacy_row('srv_plain', headers=json.dumps({
            'X-Api-Key': 'plain-header-value',
        }), mcp_json=json.dumps({'env': {
            'API_TOKEN': 'plain-env-value', 'MODE': 'prod',
        }})))
        db.add(_legacy_row('srv_empty', headers='{}'))

    first = await rekey_tenant_secrets(app.state.settings, app.state.database)
    assert first.servers == 3
    assert (first.migrated, first.already, first.failed) == (2, 1, 0)
    assert first.credentials == 3, first.as_dict()

    for server_id in ('srv_sealed', 'srv_plain'):
        row = await mcp_row(app, server_id)
        assert HEADER_REFS_KEY in row.headers
        assert 'sealed-header-value' not in row.headers
        assert 'plain-header-value' not in row.headers
    plain = await mcp_row(app, 'srv_plain')
    assert 'plain-env-value' not in plain.mcp_json
    assert json.loads(plain.mcp_json)['env']['API_TOKEN']['$credential']
    assert json.loads(plain.mcp_json)['env']['MODE'] == 'prod'

    second = await rekey_tenant_secrets(app.state.settings, app.state.database)
    assert (second.migrated, second.already, second.failed) == (0, 3, 0)
    assert second.credentials == first.credentials == 3
    assert second.failures == []

    async with app.state.database.sessions() as db:
        servers = await svc.for_run(db, principal(), ['srv_sealed', 'srv_plain'])
    by_id = {item.id: item for item in servers}
    assert json.loads(by_id['srv_sealed'].headers) == {
        'Authorization': 'sealed-header-value',
    }
    assert json.loads(by_id['srv_plain'].mcp_json)['env']['API_TOKEN'] == 'plain-env-value'


async def test_rekey_without_master_key_leaves_rows_and_reports(nokey_stack):
    client, app = nokey_stack
    keyed = CredentialService(Settings(
        _env_file=None, encryption_master_key=SecretStr(Fernet.generate_key().decode()),
    ))
    sealed = json.dumps({'__mcp_headers_v1__': keyed.encrypt('{"A": "b"}').ciphertext,
                         'v': keyed.version})

    async with app.state.database.sessions.begin() as db:
        db.add(_legacy_row('srv_plain', headers=json.dumps({'X-Api-Key': 'plain-value'})))
        db.add(_legacy_row('srv_sealed', headers=sealed))

    report = await rekey_tenant_secrets(app.state.settings, app.state.database)
    assert report.servers == 2
    assert (report.migrated, report.already, report.failed) == (0, 0, 2)
    assert {item['reason'] for item in report.failures} == {'ENCRYPTION_KEY_REQUIRED'}
    assert {item['serverId'] for item in report.failures} == {'srv_plain', 'srv_sealed'}
    assert 'plain-value' not in json.dumps(report.as_dict())

    plain = await mcp_row(app, 'srv_plain')
    assert plain.headers == json.dumps({'X-Api-Key': 'plain-value'})
    assert await mcp_row(app, 'srv_sealed') is not None


# --- URL / image validation --------------------------------------------------------


async def test_mcp_endpoint_and_image_validation_rejects_embedded_secrets(stack):
    client, app = stack
    alice = await login(client)

    for bad_url in (
        'https://user:pass@mcp.example.com/mcp',
        'https://mcp.example.com/mcp?token=abc',
        'https://mcp.example.com/mcp#frag',
    ):
        response = await client.post('/api/v1/aigc/mcp', headers=alice, json={
            'name': 'Bad URL', 'transport': 'HTTP', 'sseUrl': bad_url,
        })
        assert response.status_code == 400, (bad_url, response.text)
        assert response.json()['code'] == 'CONNECTOR_URL_INVALID'

    bad_host = await client.post('/api/v1/aigc/mcp', headers=alice, json={
        'name': 'Bad Host', 'transport': 'STDIO',
        'dockerImage': 'ghcr.io/acme/mcp:1', 'dockerHost': 'tcp://u:p@engine:2376',
    })
    assert bad_host.status_code == 400, bad_host.text
    assert bad_host.json()['code'] == 'CONNECTOR_URL_INVALID'

    bad_image = await client.post('/api/v1/aigc/mcp', headers=alice, json={
        'name': 'Bad Image', 'transport': 'STDIO',
        'dockerImage': 'not a valid image', 'dockerHost': 'tcp://engine:2376',
    })
    assert bad_image.status_code == 400, bad_image.text
    assert bad_image.json()['code'] == 'MCP_CONFIG_INVALID'

    good = await client.post('/api/v1/aigc/mcp', headers=alice, json={
        'name': 'Good', 'transport': 'STDIO',
        'dockerImage': 'ghcr.io/acme/mcp:1', 'dockerHost': 'tcp://engine:2376',
    })
    assert good.status_code == 200, good.text
    assert (await client.get('/api/v1/aigc/mcp', headers=alice)).json()['data']


# --- Connectors / custom tools / A2A ----------------------------------------------


async def test_connector_and_custom_tool_reject_embedded_secrets(stack):
    client, app = stack
    alice = await login(client)

    bad_spec = {
        'openapi': '3.0.0',
        'info': {'title': 'Pets', 'version': '1.0.0'},
        'paths': {},
        'components': {'securitySchemes': {'key': {
            'type': 'apiKey', 'in': 'header', 'name': 'X-Key',
            'apiKeyValue': 'inline-secret',
        }}},
    }
    response = await client.post('/api/v1/aigc/connectors/openapi', headers=alice, json={
        'name': 'Pets', 'baseUrl': 'https://api.example.com', 'spec': bad_spec,
    })
    assert response.status_code == 400, response.text
    assert response.json()['code'] == 'SECRET_IN_SPEC'

    bad_tool = await client.post('/api/v1/aigc/custom-tools', headers=alice, json={
        'name': 'Leaky', 'urlTemplate': 'https://api.example.com/x',
        'parameters': {
            'type': 'object',
            'properties': {'api_token': {'type': 'string', 'default': 'inline'}},
            'additionalProperties': False,
        },
    })
    assert bad_tool.status_code == 400, bad_tool.text
    assert bad_tool.json()['code'] == 'SECRET_IN_SPEC'

    safe_spec = {
        'openapi': '3.0.0',
        'info': {'title': 'Pets', 'version': '1.0.0'},
        'paths': {'/pets': {'get': {'operationId': 'listPets'}}},
    }
    good = await client.post('/api/v1/aigc/connectors/openapi', headers=alice, json={
        'name': 'Pets', 'baseUrl': 'https://api.example.com', 'spec': safe_spec,
    })
    assert good.status_code == 200, good.text
    assert 'inline-secret' not in good.text


def _install_outbound(app, handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def resolver(host: str, port: int) -> list[str]:
        return [PUBLIC_IP]

    outbound = OutboundClient(
        app.state.settings, client_factory=lambda: client, resolver=resolver,
    )
    app.state.connector_service.outbound = outbound
    app.state.connector_service.a2a.outbound = outbound
    return outbound


def _json_response(payload, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status, content=json.dumps(payload),
        headers={'content-type': 'application/json'},
    )


CARD = {
    'name': 'Echo Agent', 'description': 'Echoes text',
    'url': 'https://agent.example.com', 'version': '1.0.0', 'protocolVersion': '1.0',
    'skills': [{'id': 'echo', 'name': 'Echo', 'description': 'Echo text'}],
}


async def test_a2a_peer_urls_reject_embedded_credentials(stack):
    client, app = stack
    alice = await login(client)

    for bad_url in (
        'https://user:pass@agent.example.com/card',
        'https://agent.example.com/card?token=abc',
    ):
        response = await client.post('/api/v1/aigc/a2a/peers', headers=alice, json={
            'name': 'Bad', 'cardUrl': bad_url, 'allowedSkills': ['echo'],
        })
        assert response.status_code == 400, (bad_url, response.text)
        assert response.json()['code'] == 'CONNECTOR_URL_INVALID'

    async def card_with_url(url: str):
        async def handler(request: httpx.Request) -> httpx.Response:
            return _json_response({**CARD, 'url': url})
        return handler

    _install_outbound(app, await card_with_url('https://agent.example.com/x?token=abc'))
    queried = await client.post('/api/v1/aigc/a2a/peers', headers=alice, json={
        'name': 'Bad Interface', 'cardUrl': 'https://agent.example.com/card',
        'allowedSkills': ['echo'],
    })
    assert queried.status_code == 400, queried.text
    assert queried.json()['code'] == 'CONNECTOR_URL_INVALID'

    # The card parser itself rejects userinfo in the advertised ``url`` before the
    # interface-URL validator runs, so this case surfaces as A2A_CARD_INVALID (still 400).
    _install_outbound(app, await card_with_url('https://user:pass@agent.example.com/x'))
    embedded = await client.post('/api/v1/aigc/a2a/peers', headers=alice, json={
        'name': 'Bad Interface 2', 'cardUrl': 'https://agent.example.com/card',
        'allowedSkills': ['echo'],
    })
    assert embedded.status_code == 400, embedded.text
    assert embedded.json()['code'] == 'A2A_CARD_INVALID'


# --- Legacy secret audit -----------------------------------------------------------


async def test_secret_audit_reports_reasons_and_never_values(stack, capsys):
    client, app = stack
    svc = app.state.mcp_service
    sealed = svc._seal(json.dumps({'Authorization': 'sealed-audit-value'}))

    async with app.state.database.sessions.begin() as db:
        db.add(_legacy_row(
            'srv_plain', headers=json.dumps({'X-Api-Key': 'audit-hdr-value'}),
            mcp_json=json.dumps({'env': {'API_TOKEN': 'audit-env-value'}}),
        ))
        db.add(_legacy_row('srv_sealed', headers=sealed))
        db.add(_legacy_row(
            'srv_badurl', sse_url='https://user:pass@mcp.example.com/mcp',
            docker_image='bad image',
        ))
        db.add(OpenApiConnector(
            organization_id=ORG, owner_id='alice', name='c', base_url='https://a.example.com',
            spec_json=json.dumps({'components': {'securitySchemes': {'k': {
                'type': 'apiKey', 'apiKeyValue': 'audit-spec-secret',
            }}}}),
            create_time=now_ms(), update_time=now_ms(),
        ))
        db.add(CustomTool(
            organization_id=ORG, owner_id='alice', name='t',
            url_template='https://a.example.com/x',
            parameters_json=json.dumps({
                'type': 'object',
                'properties': {'password': {'type': 'string', 'default': 'audit-param'}},
            }),
            create_time=now_ms(), update_time=now_ms(),
        ))
        db.add(A2APeer(
            organization_id=ORG, owner_id='alice', name='p',
            card_url='https://agent.example.com/card',
            interface_url='https://agent.example.com/x?token=audit-a2a',
            create_time=now_ms(), update_time=now_ms(),
        ))

    report = await audit_secrets(app.state.settings, app.state.database, report_only=True)
    findings = {(item['table'], item['column'], item['reason']) for item in report.findings}
    assert findings == {
        ('aigc_mcp', 'headers', 'plaintext-headers'),
        ('aigc_mcp', 'mcp_json', 'plaintext-env-secret'),
        ('aigc_mcp', 'headers', 'legacy-sealed-envelope'),
        ('aigc_mcp', 'sse_url', 'invalid-url'),
        ('aigc_mcp', 'docker_image', 'invalid-image'),
        ('aigc_openapi_connector', 'spec_json', 'plaintext-spec-secret'),
        ('aigc_custom_tool', 'parameters_json', 'plaintext-parameter-default'),
        ('aigc_a2a_peer', 'interface_url', 'invalid-url'),
    }
    payload = json.dumps(report.as_dict(), ensure_ascii=False)
    for value in (
        'audit-hdr-value', 'audit-env-value', 'sealed-audit-value',
        'audit-spec-secret', 'audit-param', 'audit-a2a', 'user:pass',
    ):
        assert value not in payload
    assert report.as_dict()['reportOnly'] is True

    args = argparse.Namespace(report_only=True)
    rc = await audit_main_async(args, app.state.settings, Database(app.state.settings))
    captured = capsys.readouterr()
    assert rc == 0
    assert 'audit-hdr-value' not in captured.out + captured.err

    rc = await audit_main_async(
        argparse.Namespace(report_only=False),
        app.state.settings, Database(app.state.settings),
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert 'SECRET_AUDIT_FINDINGS' in captured.err
    assert 'audit-hdr-value' not in captured.out + captured.err