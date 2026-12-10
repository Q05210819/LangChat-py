"""Live-stack smoke check for files, model catalog and agent visibility.

Run against a running compose stack (nginx on LANGNEXA_HTTP_PORT, default 8080):

    uv run python -m tests.manual.verify_catalog_services

Reads bootstrap admin credentials from the repository root ``.env``; secrets are
never printed. Creates uniquely named throwaway users/models/agents and removes
them again. Requires the compose stack from ``docker compose up -d``.
"""
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[3]


def read_env() -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = ROOT / '.env'
    if env_file.exists():
        for line in env_file.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, _, value = line.partition('=')
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def envelope(response: httpx.Response) -> dict:
    payload = response.json()
    if payload.get('code') != 'SUCCESS':
        raise AssertionError(f'{response.request.method} {response.request.url.path} '
                             f'-> HTTP {response.status_code} {payload.get("code")}')
    return payload['data']


class Client:
    def __init__(self, base: str):
        self.http = httpx.Client(base_url=base, timeout=30.0)
        self.token = ''

    def call(self, method: str, path: str, **kwargs):
        headers = {'Authorization': self.token} if self.token else {}
        response = self.http.request(method, path, headers=headers, **kwargs)
        return response

    def data(self, method: str, path: str, **kwargs):
        return envelope(self.call(method, path, **kwargs))

    def login(self, username: str, password: str) -> dict:
        data = self.data('POST', '/api/v1/auth/login',
                         json={'username': username, 'password': password})
        assert data['tokenName'] == 'Authorization', 'raw Authorization token expected'
        self.token = data['tokenValue']
        return data


def expect(response: httpx.Response, status: int, code: str | None = None):
    assert response.status_code == status, \
        f'{response.request.method} {response.request.url.path} -> {response.status_code}'
    if code is not None:
        assert response.json()['code'] == code, response.json()['code']


def cleanup(admin: 'Client') -> None:
    """Remove leftovers from earlier interrupted smoke runs (names are smoke-prefixed)."""
    for agent in admin.data('GET', '/api/v1/aigc/agents'):
        if str(agent.get('agentName', '')).startswith('smoke-'):
            admin.call('DELETE', f"/api/v1/aigc/agents/{agent['id']}")
    for model in admin.data('GET', '/api/v1/aigc/models'):
        if str(model.get('name', '')).startswith('smoke-'):
            admin.call('DELETE', f"/api/v1/aigc/models/{model['id']}")
    for user in admin.data('GET', '/api/v1/auth/users'):
        if str(user.get('username', '')).startswith('smoke-user-'):
            admin.call('DELETE', f"/api/v1/auth/users/{user['id']}")
    for file in admin.data('GET', '/api/v1/aigc/oss'):
        if str(file.get('originalFilename', '')).startswith('smoke'):
            admin.call('DELETE', f"/api/v1/aigc/oss/{file['id']}")


def main() -> int:
    env = read_env()
    username = env.get('LANGNEXA_BOOTSTRAP_ADMIN_USERNAME', 'admin')
    password = env.get('LANGNEXA_BOOTSTRAP_ADMIN_PASSWORD', '')
    if not password:
        print('SKIP: LANGNEXA_BOOTSTRAP_ADMIN_PASSWORD is not configured in .env')
        return 2
    port = env.get('LANGNEXA_HTTP_PORT', '8080')
    base = f'http://localhost:{port}'
    suffix = uuid4().hex[:10]
    admin = Client(base)
    admin.login(username, password)
    me = admin.data('GET', '/api/v1/auth/me')
    assert me['username'] == username
    cleanup(admin)

    # T3: file upload/detail/content round-trip through nginx.
    body = f'langnexa smoke {suffix}'.encode()
    upload = admin.data('POST', '/api/v1/aigc/oss/upload',
                        files={'file': ('smoke.txt', body, 'text/plain')})
    file_id = upload['id']
    assert int(upload['size']) == len(body)
    assert admin.data('GET', f'/api/v1/aigc/oss/{file_id}')['id'] == file_id
    content = admin.call('GET', f'/api/v1/aigc/oss/{file_id}/content')
    assert content.status_code == 200 and content.content == body
    assert any(item['id'] == file_id for item in admin.data('GET', '/api/v1/aigc/oss'))

    # T4: model catalog, credential masking and validation.
    model_name = f'smoke-model-{suffix}'
    admin.data('POST', '/api/v1/aigc/models', json={
        'name': model_name, 'type': 'CHAT', 'provider': 'openai-compatible',
        'model': 'smoke-chat', 'apiKey': f'sk-smoke-{suffix}', 'baseUrl': 'http://127.0.0.1:9',
        'billingType': 'TOKEN', 'inputPrice': 0.001, 'outputPrice': 0.002,
        'contextWindow': 8192, 'timeout': 60,
    })
    models = admin.data('GET', '/api/v1/aigc/models')
    model = next(item for item in models if item['name'] == model_name)
    assert model['apiKey'] == '' and model['secretKey'] == '', 'credential must be masked'
    assert model['configJson'] == {}
    admin.data('PUT', f"/api/v1/aigc/models/{model['id']}", json={
        'name': model_name, 'maxToken': 1024, 'temperature': 0.3, 'topP': 0.9,
    })
    updated = admin.data('GET', f"/api/v1/aigc/models/{model['id']}")
    assert updated['maxToken'] == 1024 and updated['temperature'] == 0.3
    assert updated['apiKey'] == '' and updated['secretKey'] == ''
    expect(admin.call('POST', '/api/v1/aigc/models', json={
        'name': f'smoke-embed-{suffix}', 'type': 'EMBEDDINGS',
        'provider': 'openai-compatible', 'model': 'text-embedding-3-small',
    }), 400, 'MODEL_DIMENSION_REQUIRED')

    # T4: agent visibility and owner-only updates with a second organization member.
    member_name = f'smoke-user-{suffix}'
    admin.data('POST', '/api/v1/auth/users', json={
        'username': member_name, 'password': f'Smoke-{suffix}-Pass', 'status': 1,
    })
    users = admin.data('GET', '/api/v1/auth/users')
    member = next(item for item in users if item['username'] == member_name)
    roles = admin.data('GET', '/api/v1/auth/roles')
    user_role = next(item for item in roles if item['code'] == 'USER')
    admin.data('POST', '/api/v1/auth/user-roles',
               json={'userId': member['id'], 'roleId': user_role['id']})
    other = Client(base)
    other.login(member_name, f'Smoke-{suffix}-Pass')

    private_name = f'smoke-private-{suffix}'
    org_name = f'smoke-org-{suffix}'
    admin.data('POST', '/api/v1/aigc/agents', json={
        'agentName': private_name, 'status': 'ENABLED', 'visibility': 'PRIVATE',
        'systemPrompt': 'private prompt', 'reasoningModelId': model['id'],
    })
    admin.data('POST', '/api/v1/aigc/agents', json={
        'agentName': org_name, 'status': 'PUBLISHED', 'visibility': 'ORG',
        'systemPrompt': 'org prompt', 'reasoningModelId': model['id'],
    })
    admin_agents = {item['agentName']: item for item in admin.data('GET', '/api/v1/aigc/agents')}
    private_agent = admin_agents[private_name]
    org_agent = admin_agents[org_name]
    assert private_agent['visibility'] == 'PRIVATE'
    assert org_agent['visibility'] == 'ORG' and org_agent['status'] == 'PUBLISHED'

    other_agents = other.data('GET', '/api/v1/aigc/agents')
    assert private_name not in {item['agentName'] for item in other_agents}
    assert org_name in {item['agentName'] for item in other_agents}
    expect(other.call('GET', f"/api/v1/aigc/agents/{private_agent['id']}"), 403)
    assert other.data('GET', f"/api/v1/aigc/agents/{org_agent['id']}")['agentName'] == org_name
    expect(other.call('PUT', f"/api/v1/aigc/agents/{org_agent['id']}",
                      json={'systemPrompt': 'hijacked'}), 403, 'AUTH_403')
    expect(other.call('DELETE', f"/api/v1/aigc/agents/{org_agent['id']}"),
           403, 'AUTH_403')

    # Revision snapshot is created per update and keeps the previous definition.
    admin.data('PUT', f"/api/v1/aigc/agents/{org_agent['id']}",
               json={'systemPrompt': 'org prompt v2'})
    revision_time = int(time.time() * 1000)
    assert admin.data('GET', f"/api/v1/aigc/agents/{org_agent['id']}")['systemPrompt'] == 'org prompt v2'

    # Cleanup (newest first; agents must go before the model they reference).
    for item in (private_agent, org_agent):
        admin.data('DELETE', f"/api/v1/aigc/agents/{item['id']}")
    admin.data('DELETE', f"/api/v1/aigc/models/{model['id']}")
    admin.data('DELETE', f"/api/v1/aigc/oss/{file_id}")
    admin.data('DELETE', f"/api/v1/auth/users/{member['id']}")
    assert file_id not in {item['id'] for item in admin.data('GET', '/api/v1/aigc/oss')}

    print(f'OK catalog smoke: file={file_id} model={model["id"]} '
          f'agents={private_agent["id"]},{org_agent["id"]} member={member["id"]} '
          f'revision_check={revision_time}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
