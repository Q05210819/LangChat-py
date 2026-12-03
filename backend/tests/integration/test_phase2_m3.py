"""M3 acceptance: OpenAPI connectors, custom tools, A2A peers and skill actions.

All outbound HTTP is a local ``httpx.MockTransport``; the SSRF resolver is injected so no
real DNS lookup or network access happens. Credentials are placeholders encrypted through
``CredentialService`` and are never asserted against response bodies.
"""

import io
import json
import secrets
import ssl
import zipfile
from urllib.parse import quote

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select

from app.api.errors import PlatformError
from app.auth.entities import Credential, User
from app.auth.principal import Principal
from app.auth.seed import seed
from app.auth.service import hash_password
from app.connectors.openapi import operation_key, operation_tool_name
from app.db import Base
from app.main import create_app
from app.models.types import ToolSpec
from app.runtime.graph import tool_audit
from app.settings import Settings
from app.tools.context import APPROVED
from app.tools.outbound import OutboundClient
from app.tools.registry import ToolRegistry
from app.tools.types import ToolDefinition

ORG = 'org_default'
PASSWORD = secrets.token_urlsafe(20)
PUBLIC_IP = '93.184.216.34'
ALICE = Principal(
    kind='USER', subject_id='alice', organization_id=ORG, user_id='alice',
    permissions=frozenset(),
)
BOB = Principal(
    kind='USER', subject_id='bob', organization_id=ORG, user_id='bob',
    permissions=frozenset(),
)

SPEC = {
    'openapi': '3.0.0',
    'info': {'title': 'Pets', 'version': '1.0.0'},
    'paths': {
        '/pets': {
            'get': {
                'operationId': 'listPets',
                'parameters': [{
                    'name': 'limit', 'in': 'query',
                    'schema': {'type': 'integer'},
                }],
            },
        },
        '/pets/{petId}': {
            'get': {
                'operationId': 'getPet',
                'parameters': [{
                    'name': 'petId', 'in': 'path', 'required': True,
                    'schema': {'type': 'string'},
                }],
            },
        },
        '/orders': {
            'post': {
                'operationId': 'createOrder',
                'requestBody': {
                    'required': True,
                    'content': {'application/json': {'schema': {
                        'type': 'object',
                        'properties': {'sku': {'type': 'string'}},
                        'required': ['sku'],
                    }}},
                },
            },
        },
    },
}
LIST_KEY = operation_key('get', '/pets', 'listPets')
GET_KEY = operation_key('get', '/pets/{petId}', 'getPet')
WRITE_KEY = operation_key('post', '/orders', 'createOrder')
LIST_NAME = operation_tool_name('get', '/pets', 'listPets')

CARD = {
    'name': 'Echo Agent',
    'description': 'Echoes text',
    'url': 'https://agent.example.com',
    'version': '1.0.0',
    'protocolVersion': '1.0',
    'skills': [{'id': 'echo', 'name': 'Echo', 'description': 'Echo text'}],
}

SKILL_MD = b"""---
name: connector-skill
title: Connector Skill
description: Uses connector actions
version: 1.0.0
---
# Connector Skill
"""


async def public_resolver(host: str, port: int) -> list[str]:
    return [PUBLIC_IP]


def make_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('skill/SKILL.md', SKILL_MD)
    return buffer.getvalue()


def json_response(payload, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status, content=json.dumps(payload), headers={'content-type': 'application/json'},
    )


def install_outbound(app, handler, resolver=None):
    settings = app.state.settings
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    outbound = OutboundClient(
        settings, client_factory=lambda: client, resolver=resolver or public_resolver,
    )
    service = app.state.connector_service
    service.outbound = outbound
    service.a2a.outbound = outbound
    return outbound


@pytest.fixture
async def stack(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "m3.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        file_root=tmp_path / 'files',
        connector_timeout_seconds=2,
        connector_max_response_bytes=1024,
        a2a_poll_interval_seconds=0.01,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            for user_id in ('alice', 'bob'):
                db.add(User(
                    id=user_id, organization_id=ORG, username=user_id, status=1,
                    password_hash=hash_password(PASSWORD),
                ))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, app


async def login(client, username: str) -> dict[str, str]:
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def create_connector(client, headers, **overrides):
    payload = {
        'name': 'pets', 'baseUrl': 'https://api.example.com', 'spec': SPEC,
        'enabled': True,
    }
    payload.update(overrides)
    return await client.post(
        '/api/v1/aigc/connectors/openapi', headers=headers, json=payload,
    )


async def operations(client, headers, connector_id: str) -> dict[str, dict]:
    response = await client.get(
        f'/api/v1/aigc/connectors/openapi/{connector_id}', headers=headers,
    )
    assert response.status_code == 200, response.text
    return {item['operationKey']: item for item in response.json()['data']['operations']}


async def enable(client, headers, connector_id: str, key: str, **body):
    response = await client.put(
        f'/api/v1/aigc/connectors/openapi/{connector_id}/operations/'
        f'{quote(key, safe="")}',
        headers=headers, json={'enabled': True, **body},
    )
    assert response.status_code == 200, response.text
    return response.json()['data']


async def execute(app, reference: str, arguments: dict, **kwargs):
    return await app.state.connector_service.execute_ref(
        ALICE, reference, arguments, **kwargs,
    )


async def test_openapi_allowlist_stable_names_and_duplicate_discovery(stack):
    client, app = stack
    alice = await login(client, 'alice')

    created = await create_connector(client, alice)
    assert created.status_code == 200, created.text
    connector = created.json()['data']
    connector_id = connector['id']
    rows = {item['operationKey']: item for item in connector['operations']}
    assert set(rows) == {LIST_KEY, GET_KEY, WRITE_KEY}
    # Discovery never auto-enables an operation.
    assert all(item['enabled'] is False for item in rows.values())
    assert rows[LIST_KEY]['toolName'] == LIST_NAME
    assert rows[LIST_KEY]['sideEffectClass'] == 'READ'
    assert rows[WRITE_KEY]['sideEffectClass'] == 'WRITE'
    assert rows[WRITE_KEY]['approvalRequired'] is True

    again = await client.post(
        f'/api/v1/aigc/connectors/openapi/{connector_id}/discover', headers=alice,
    )
    assert again.status_code == 200, again.text
    diff = again.json()['data']['diff']
    assert diff['added'] == [] and diff['changed'] == [] and diff['removed'] == []
    assert {item['operationKey'] for item in diff['unchanged']} == {LIST_KEY, GET_KEY, WRITE_KEY}
    assert {item['toolName'] for item in diff['unchanged']} == {
        LIST_NAME,
        operation_tool_name('get', '/pets/{petId}', 'getPet'),
        operation_tool_name('post', '/orders', 'createOrder'),
    }

    second = await create_connector(client, alice)
    assert second.status_code == 200, second.text
    second_names = {
        item['operationKey']: item['toolName'] for item in second.json()['data']['operations']
    }
    assert second_names == {key: row['toolName'] for key, row in rows.items()}

    await enable(client, alice, connector_id, LIST_KEY)
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return json_response({'items': []})

    install_outbound(app, handler)
    text = await execute(app, f'openapi:{connector_id}:{rows[LIST_KEY]["id"]}', {'limit': 2})
    assert json.loads(text) == {'items': []}
    assert len(seen) == 1
    assert seen[0].url.host == PUBLIC_IP
    assert seen[0].url.path == '/pets'
    assert seen[0].url.params['limit'] == '2'


async def test_openapi_rejects_disabled_ops_schema_errors_and_unapproved_writes(stack):
    client, app = stack
    alice = await login(client, 'alice')
    created = await create_connector(client, alice)
    connector = created.json()['data']
    connector_id = connector['id']
    rows = {item['operationKey']: item for item in connector['operations']}
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return json_response({'ok': True})

    install_outbound(app, handler)

    with pytest.raises(PlatformError) as disabled:
        await execute(app, f'openapi:{connector_id}:{rows[GET_KEY]["id"]}', {'petId': '1'})
    assert disabled.value.code == 'CONNECTOR_OPERATION_DISABLED'

    await enable(client, alice, connector_id, GET_KEY)
    await enable(client, alice, connector_id, LIST_KEY)
    await enable(client, alice, connector_id, WRITE_KEY)

    with pytest.raises(PlatformError) as missing:
        await execute(app, f'openapi:{connector_id}:{rows[GET_KEY]["id"]}', {})
    assert missing.value.code == 'CONNECTOR_OPERATION_ARGS'

    with pytest.raises(PlatformError) as unknown:
        await execute(
            app, f'openapi:{connector_id}:{rows[LIST_KEY]["id"]}', {'nope': 1},
        )
    assert unknown.value.code == 'CONNECTOR_OPERATION_ARGS'

    with pytest.raises(PlatformError) as wrong_type:
        await execute(
            app, f'openapi:{connector_id}:{rows[LIST_KEY]["id"]}', {'limit': 'many'},
        )
    assert wrong_type.value.code == 'CONNECTOR_OPERATION_ARGS'
    # None of the rejected calls reached the network.
    assert seen == []

    write_ref = f'openapi:{connector_id}:{rows[WRITE_KEY]["id"]}'
    with pytest.raises(PlatformError) as unapproved:
        await execute(app, write_ref, {'sku': 'abc'})
    assert unapproved.value.code == 'CONNECTOR_APPROVAL_REQUIRED'
    assert seen == []

    text = await execute(app, write_ref, {'sku': 'abc'}, approval=APPROVED)
    assert json.loads(text) == {'ok': True}
    assert len(seen) == 1 and seen[0].method == 'POST'


async def test_outbound_ssrf_redirect_tls_timeout_and_size_guards(stack):
    client, app = stack
    alice = await login(client, 'alice')
    created = await create_connector(client, alice)
    connector_id = created.json()['data']['id']
    rows = {item['operationKey']: item for item in created.json()['data']['operations']}
    await enable(client, alice, connector_id, LIST_KEY)
    reference = f'openapi:{connector_id}:{rows[LIST_KEY]["id"]}'

    private = await create_connector(client, alice, baseUrl='https://127.0.0.1')
    private_id = private.json()['data']['id']
    private_rows = {
        item['operationKey']: item for item in private.json()['data']['operations']
    }
    await enable(client, alice, private_id, LIST_KEY)
    with pytest.raises(PlatformError) as blocked:
        await execute(
            app, f'openapi:{private_id}:{private_rows[LIST_KEY]["id"]}', {},
        )
    assert blocked.value.code == 'CONNECTOR_SSRF_BLOCKED'

    async def private_resolver(host: str, port: int) -> list[str]:
        return ['10.0.0.5']

    install_outbound(app, lambda request: json_response({}), resolver=private_resolver)
    with pytest.raises(PlatformError) as dns_blocked:
        await execute(app, reference, {})
    assert dns_blocked.value.code == 'CONNECTOR_SSRF_BLOCKED'

    # DNS rebinding: the socket is pinned to the first validated address.
    lookups: list[str] = []

    async def flaky_resolver(host: str, port: int) -> list[str]:
        lookups.append(host)
        return [PUBLIC_IP] if len(lookups) == 1 else ['10.0.0.5']

    pinned: list[httpx.Request] = []

    async def pin_handler(request: httpx.Request) -> httpx.Response:
        pinned.append(request)
        return json_response({'ok': True})

    install_outbound(app, pin_handler, resolver=flaky_resolver)
    await execute(app, reference, {})
    assert len(lookups) == 1
    assert pinned[0].url.host == PUBLIC_IP

    install_outbound(app, lambda request: httpx.Response(
        302, headers={'location': 'https://evil.example.com'},
    ))
    with pytest.raises(PlatformError) as redirect:
        await execute(app, reference, {})
    assert redirect.value.code == 'CONNECTOR_REDIRECT_BLOCKED'

    def tls_handler(request: httpx.Request) -> httpx.Response:
        error = httpx.ConnectError('tls failed', request=request)
        error.__cause__ = ssl.SSLError('certificate verify failed')
        raise error

    install_outbound(app, tls_handler)
    with pytest.raises(PlatformError) as tls:
        await execute(app, reference, {})
    assert tls.value.code == 'CONNECTOR_TLS_ERROR'

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout('slow', request=request)

    install_outbound(app, timeout_handler)
    with pytest.raises(PlatformError) as timeout:
        await execute(app, reference, {})
    assert timeout.value.code == 'CONNECTOR_TIMEOUT'

    install_outbound(app, lambda request: httpx.Response(200, content=b'x' * 2048))
    with pytest.raises(PlatformError) as too_large:
        await execute(app, reference, {})
    assert too_large.value.code == 'CONNECTOR_RESPONSE_TOO_LARGE'


async def test_credentials_are_encrypted_scoped_and_revoked(stack):
    client, app = stack
    alice = await login(client, 'alice')
    secret = 'super-secret-token'
    created = await create_connector(client, alice, credential=secret)
    assert created.status_code == 200, created.text
    assert secret not in created.text
    connector = created.json()['data']
    connector_id = connector['id']
    credential_id = connector['credentialId']
    assert credential_id

    async with app.state.database.sessions() as db:
        row = await db.get(Credential, credential_id)
        assert row is not None
        assert row.ciphertext != secret
        assert secret not in row.ciphertext
        assert row.purpose == f'connector:{connector_id}'
        assert row.organization_id == ORG

    rows = {item['operationKey']: item for item in connector['operations']}
    await enable(client, alice, connector_id, LIST_KEY)
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return json_response({'ok': True})

    install_outbound(app, handler)
    await execute(app, f'openapi:{connector_id}:{rows[LIST_KEY]["id"]}', {})
    assert seen[0].headers['authorization'] == f'Bearer {secret}'

    # An upstream error body that happens to contain the token must not be echoed.
    install_outbound(app, lambda request: httpx.Response(
        500, content=f'upstream rejected {secret}'.encode(),
    ))
    with pytest.raises(PlatformError) as failed:
        await execute(app, f'openapi:{connector_id}:{rows[LIST_KEY]["id"]}', {})
    assert failed.value.code == 'CONNECTOR_HTTP_ERROR'
    assert secret not in failed.value.message
    assert secret not in str(failed.value)

    deleted = await client.delete(
        f'/api/v1/aigc/connectors/openapi/{connector_id}', headers=alice,
    )
    assert deleted.status_code == 200, deleted.text
    async with app.state.database.sessions() as db:
        assert await db.get(Credential, credential_id) is None
        assert await db.scalar(select(Credential.id).where(
            Credential.purpose == f'connector:{connector_id}',
        )) is None
    with pytest.raises(PlatformError) as gone:
        await execute(app, f'openapi:{connector_id}:{rows[LIST_KEY]["id"]}', {})
    assert gone.value.code == 'CONNECTOR_NOT_FOUND'


async def test_custom_tools_header_allowlist_write_approval_and_revocation(stack):
    client, app = stack
    alice = await login(client, 'alice')

    created = await client.post('/api/v1/aigc/custom-tools', headers=alice, json={
        'name': 'lookup', 'description': 'Look up an item',
        'httpMethod': 'GET', 'urlTemplate': 'https://api.example.com/items/{id}',
        'parameters': {
            'type': 'object',
            'properties': {'id': {'type': 'string'}},
            'required': ['id'], 'additionalProperties': False,
        },
        'headerCredentials': {'X-Api-Key': 'header-secret'},
    })
    assert created.status_code == 200, created.text
    assert 'header-secret' not in created.text
    tool = created.json()['data']
    assert set(tool['headerCredentialRefs']) == {'X-Api-Key'}
    credential_id = tool['headerCredentialRefs']['X-Api-Key']

    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return json_response({'item': request.url.path})

    install_outbound(app, handler)
    text = await execute(app, f'custom:{tool["id"]}', {'id': '7'})
    assert json.loads(text) == {'item': '/items/7'}
    assert seen[0].headers['x-api-key'] == 'header-secret'

    disallowed = await client.post('/api/v1/aigc/custom-tools', headers=alice, json={
        'name': 'bad', 'urlTemplate': 'https://api.example.com/x',
        'headerCredentialRefs': {'Cookie': credential_id},
    })
    assert disallowed.status_code == 400, disallowed.text
    assert disallowed.json()['code'] == 'CONNECTOR_HEADER_NOT_ALLOWED'

    writer = await client.post('/api/v1/aigc/custom-tools', headers=alice, json={
        'name': 'create-item', 'httpMethod': 'POST',
        'urlTemplate': 'https://api.example.com/items',
        'parameters': {
            'type': 'object',
            'properties': {'name': {'type': 'string'}},
            'additionalProperties': False,
        },
    })
    assert writer.status_code == 200, writer.text
    write_tool = writer.json()['data']
    with pytest.raises(PlatformError) as unapproved:
        await execute(app, f'custom:{write_tool["id"]}', {'name': 'x'})
    assert unapproved.value.code == 'CONNECTOR_APPROVAL_REQUIRED'
    assert len(seen) == 1
    await execute(app, f'custom:{write_tool["id"]}', {'name': 'x'}, approval=APPROVED)
    assert len(seen) == 2 and seen[1].method == 'POST'

    deleted = await client.delete(
        f'/api/v1/aigc/custom-tools/{tool["id"]}', headers=alice,
    )
    assert deleted.status_code == 200, deleted.text
    async with app.state.database.sessions() as db:
        assert await db.get(Credential, credential_id) is None
    with pytest.raises(PlatformError) as gone:
        await execute(app, f'custom:{tool["id"]}', {'id': '7'})
    assert gone.value.code == 'CONNECTOR_NOT_FOUND'


async def test_skill_actions_are_immutable_validated_and_recheck_tool_refs(stack):
    client, app = stack
    alice = await login(client, 'alice')
    bob = await login(client, 'bob')

    uploaded = await client.post(
        '/api/v1/aigc/skills/upload/package', headers=alice,
        files={'file': ('skill.zip', make_zip(), 'application/zip')},
    )
    assert uploaded.status_code == 200, uploaded.text
    skill_id = uploaded.json()['data']['id']

    created = await create_connector(client, alice)
    connector_id = created.json()['data']['id']
    rows = {item['operationKey']: item for item in created.json()['data']['operations']}
    await enable(client, alice, connector_id, LIST_KEY)
    await enable(client, alice, connector_id, WRITE_KEY)
    read_ref = f'openapi:{connector_id}:{rows[LIST_KEY]["id"]}'
    write_ref = f'openapi:{connector_id}:{rows[WRITE_KEY]["id"]}'

    read_schema = {
        'type': 'object',
        'properties': {'limit': {'type': 'integer'}},
        'additionalProperties': False,
    }
    write_schema = {
        'type': 'object',
        'properties': {'sku': {'type': 'string'}},
        'required': ['sku'], 'additionalProperties': False,
    }
    version = await client.post(
        f'/api/v1/aigc/skills/{skill_id}/versions', headers=alice, json={'actions': [
            {'name': 'list_pets', 'description': 'List pets', 'inputSchema': read_schema,
             'toolRef': read_ref, 'approvalRequired': False},
            {'name': 'create_order', 'description': 'Create order',
             'inputSchema': write_schema, 'toolRef': write_ref,
             'approvalRequired': False},
        ]},
    )
    assert version.status_code == 200, version.text
    body = version.json()['data']
    assert body['versionNo'] == 2
    actions = {item['name']: item for item in body['actions']}
    assert actions['list_pets']['approvalRequired'] is False
    # A WRITE toolRef is pinned to approval regardless of the submitted value.
    assert actions['create_order']['approvalRequired'] is True

    old = await client.get(
        f'/api/v1/aigc/skills/{skill_id}/versions/1/actions', headers=alice,
    )
    assert old.status_code == 200, old.text
    assert old.json()['data'] == []

    current = await client.get(
        f'/api/v1/aigc/skills/{skill_id}/versions/2/actions', headers=alice,
    )
    assert {item['name'] for item in current.json()['data']} == {'list_pets', 'create_order'}

    updated = await client.post(
        f'/api/v1/aigc/skills/{skill_id}/versions', headers=alice, json={'actions': [
            {'name': 'list_pets', 'description': 'List pets v2',
             'inputSchema': read_schema, 'toolRef': read_ref},
        ]},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()['data']['versionNo'] == 3
    unchanged = await client.get(
        f'/api/v1/aigc/skills/{skill_id}/versions/2/actions', headers=alice,
    )
    snapshot = {item['name']: item for item in unchanged.json()['data']}
    assert snapshot['list_pets']['description'] == 'List pets'
    assert 'create_order' in snapshot

    bad_schema = await client.post(
        f'/api/v1/aigc/skills/{skill_id}/versions', headers=alice, json={'actions': [
            {'name': 'bad', 'inputSchema': {'type': 'array'}, 'toolRef': read_ref},
        ]},
    )
    assert bad_schema.status_code == 400, bad_schema.text
    assert bad_schema.json()['code'] == 'SKILL_ACTION_SCHEMA_INVALID'

    bad_ref = await client.post(
        f'/api/v1/aigc/skills/{skill_id}/versions', headers=alice, json={'actions': [
            {'name': 'bad', 'toolRef': 'openapi:deadbeef:missing'},
        ]},
    )
    assert bad_ref.status_code == 404, bad_ref.text

    bobs_tool = await client.post('/api/v1/aigc/custom-tools', headers=bob, json={
        'name': 'bob-tool', 'urlTemplate': 'https://api.example.com/bob',
    })
    assert bobs_tool.status_code == 200, bobs_tool.text
    unauthorized = await client.post(
        f'/api/v1/aigc/skills/{skill_id}/versions', headers=alice, json={'actions': [
            {'name': 'bob_action', 'toolRef': f'custom:{bobs_tool.json()["data"]["id"]}'},
        ]},
    )
    assert unauthorized.status_code == 403, unauthorized.text

    # Runtime definition: arguments are validated, approval is not self-granted, and a
    # revoked operation is rejected rather than silently skipped.
    definition = app.state.connector_service.action_definition(
        ALICE, name='list_pets', description='', tool_ref=read_ref,
        input_schema=read_schema, approval_required=False,
    )
    assert definition.tool_id == read_ref
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return json_response({'ok': True})

    install_outbound(app, handler)
    assert json.loads(await definition.executor({'limit': 1})) == {'ok': True}

    write_definition = app.state.connector_service.action_definition(
        ALICE, name='create_order', description='', tool_ref=write_ref,
        input_schema=write_schema, approval_required=True,
    )
    with pytest.raises(PlatformError) as unapproved:
        await write_definition.executor({'sku': 'x'})
    assert unapproved.value.code == 'CONNECTOR_APPROVAL_REQUIRED'

    await enable(client, alice, connector_id, LIST_KEY, enabled=False)
    with pytest.raises(PlatformError) as revoked:
        await definition.executor({'limit': 1})
    assert revoked.value.code == 'CONNECTOR_OPERATION_DISABLED'


async def test_a2a_peer_card_validation_and_deterministic_failures(stack):
    client, app = stack
    alice = await login(client, 'alice')
    calls: list[httpx.Request] = []

    async def card_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return json_response(CARD)

    install_outbound(app, card_handler)
    created = await client.post('/api/v1/aigc/a2a/peers', headers=alice, json={
        'name': 'echo', 'cardUrl': 'https://agent.example.com/.well-known/agent-card.json',
        'credential': 'peer-secret', 'allowedSkills': ['echo'], 'enabled': True,
    })
    assert created.status_code == 200, created.text
    assert 'peer-secret' not in created.text
    peer = created.json()['data']
    assert peer['protocolVersion'] == '1.0'
    assert peer['credentialId']

    async def message_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == '/message:send':
            assert request.headers['a2a-version'] == '1.0'
            assert request.headers['authorization'] == 'Bearer peer-secret'
            return json_response({'message': {
                'role': 'agent', 'parts': [{'kind': 'text', 'text': 'pong'}],
            }})
        return json_response(CARD)

    install_outbound(app, message_handler)
    text = await execute(
        app, f'a2a:{peer["id"]}:echo', {'text': 'ping'}, approval=APPROVED,
    )
    assert text == 'pong'

    with pytest.raises(PlatformError) as unapproved:
        await execute(app, f'a2a:{peer["id"]}:echo', {'text': 'ping'})
    assert unapproved.value.code == 'CONNECTOR_APPROVAL_REQUIRED'

    async def invalid_card(request: httpx.Request) -> httpx.Response:
        return json_response({'protocolVersion': '1.0', 'url': 'https://agent.example.com'})

    install_outbound(app, invalid_card)
    bad = await client.post('/api/v1/aigc/a2a/peers', headers=alice, json={
        'name': 'bad', 'cardUrl': 'https://agent.example.com/card',
        'allowedSkills': ['echo'], 'enabled': True,
    })
    assert bad.status_code == 400, bad.text
    assert bad.json()['code'] == 'A2A_CARD_INVALID'

    async def unsupported(request: httpx.Request) -> httpx.Response:
        return json_response({**CARD, 'protocolVersion': '2.0'})

    install_outbound(app, unsupported)
    version = await client.post('/api/v1/aigc/a2a/peers', headers=alice, json={
        'name': 'v2', 'cardUrl': 'https://agent.example.com/card',
        'allowedSkills': ['echo'], 'enabled': True,
    })
    assert version.status_code == 400, version.text
    assert version.json()['code'] == 'A2A_VERSION_UNSUPPORTED'

    install_outbound(app, lambda request: httpx.Response(401))
    denied = await client.post('/api/v1/aigc/a2a/peers', headers=alice, json={
        'name': 'denied', 'cardUrl': 'https://agent.example.com/card',
        'allowedSkills': ['echo'], 'enabled': True,
    })
    assert denied.status_code == 502, denied.text
    assert denied.json()['code'] == 'A2A_AUTH_FAILED'


async def test_a2a_non_terminal_and_empty_results_are_explicit_failures(stack):
    client, app = stack
    alice = await login(client, 'alice')

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/message:send':
            return json_response({'task': {
                'id': 'task-1', 'status': {'state': 'working'},
            }})
        if request.url.path.startswith('/tasks/'):
            return json_response({'task': {
                'id': 'task-1', 'status': {'state': 'working'},
            }})
        return json_response(CARD)

    install_outbound(app, handler)
    created = await client.post('/api/v1/aigc/a2a/peers', headers=alice, json={
        'name': 'slow', 'cardUrl': 'https://agent.example.com/card',
        'allowedSkills': ['echo'], 'enabled': True,
    })
    assert created.status_code == 200, created.text
    peer_id = created.json()['data']['id']
    with pytest.raises(PlatformError) as timeout:
        await execute(
            app, f'a2a:{peer_id}:echo', {'text': 'hi'}, approval=APPROVED,
            timeout_seconds=0.2,
        )
    assert timeout.value.code == 'A2A_TIMEOUT'

    async def empty_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/message:send':
            return json_response({'task': {
                'id': 'task-2', 'status': {'state': 'completed'},
            }})
        return json_response(CARD)

    install_outbound(app, empty_handler)
    with pytest.raises(PlatformError) as empty:
        await execute(app, f'a2a:{peer_id}:echo', {'text': 'hi'}, approval=APPROVED)
    assert empty.value.code == 'A2A_EMPTY_RESULT'

    async def failed_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/message:send':
            return json_response({'task': {
                'id': 'task-3', 'status': {'state': 'failed'},
            }})
        return json_response(CARD)

    install_outbound(app, failed_handler)
    with pytest.raises(PlatformError) as failed:
        await execute(app, f'a2a:{peer_id}:echo', {'text': 'hi'}, approval=APPROVED)
    assert failed.value.code == 'A2A_TASK_FAILED'


def test_tool_audit_carries_call_principal_and_resource():
    async def executor(arguments):
        return 'ok'

    registry = ToolRegistry([
        ToolDefinition(
            spec=ToolSpec('list_pets', '', {'type': 'object'}),
            executor=executor, tool_id='openapi:abc:def',
        ),
    ])
    audit = tool_audit(ALICE, registry, 'list_pets', 'call-1')
    assert audit == {
        'call_id': 'call-1', 'principal_id': 'alice', 'tool_id': 'openapi:abc:def',
    }
    missing = tool_audit(BOB, None, 'unknown', 'call-2')
    assert missing == {'call_id': 'call-2', 'principal_id': 'bob', 'tool_id': ''}
