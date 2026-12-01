from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import Field

from app.api.errors import PlatformDTO, PlatformError, ok
from app.main import create_app
from app.settings import Settings


class Example(PlatformDTO):
    id: str
    create_time: datetime
    display_name: str = Field(min_length=1)


@pytest.fixture
def client():
    app = create_app(Settings(_env_file=None))

    @app.get('/test/success')
    async def success():
        return ok(Example(id='9007199254740993', create_time=datetime(2026, 1, 1, tzinfo=UTC), display_name='你好'))

    @app.post('/test/input')
    async def input_data(body: Example):
        return ok(body)

    @app.get('/test/denied')
    async def denied():
        raise PlatformError('AUTH_403', '无权限访问', 403)

    @app.get('/test/unauthenticated')
    async def unauthenticated():
        raise HTTPException(401, '未登录或登录已过期')

    @app.get('/test/error')
    async def error():
        raise RuntimeError('a-secret-that-must-not-escape')

    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def test_success_uses_camel_case_string_ids_and_milliseconds(client):
    response = client.get('/test/success')
    body = response.json()
    assert response.status_code == 200
    assert body['code'] == 'SUCCESS'
    assert body['message'] == 'success'
    assert body['data'] == {
        'id': '9007199254740993', 'createTime': 1767225600000, 'displayName': '你好',
    }
    request_id = body['requestId']
    assert len(request_id) == 32
    int(request_id, 16)
    assert response.headers['X-Request-Id'] == request_id
    assert response.headers['X-Trace-Id'] == request_id


def test_request_id_is_preserved_and_isolated(client):
    response = client.get('/test/success', headers={'X-Request-Id': 'caller-123'})
    assert response.json()['requestId'] == 'caller-123'
    assert response.headers['X-Trace-Id'] == 'caller-123'
    assert client.get('/test/success').json()['requestId'] != 'caller-123'
    assert client.get('/test/success', headers={'X-Request-Id': '  '}).json()['requestId'].strip()


def test_validation_failure_is_platform_400_not_fastapi_422(client):
    response = client.post('/test/input', json={'id': 'x', 'createTime': 'invalid', 'displayName': ''})
    assert response.status_code == 400
    body = response.json()
    assert body['code'] == 'COMMON_400'
    assert body['data'] is None
    assert body['message']
    assert 'detail' not in body
    assert body['requestId'] == response.headers['X-Request-Id']


@pytest.mark.parametrize(('path', 'status', 'code'), [
    ('/test/denied', 403, 'AUTH_403'),
    ('/test/unauthenticated', 401, 'AUTH_401'),
    ('/missing', 404, 'COMMON_404'),
    ('/test/error', 500, 'COMMON_500'),
])
def test_errors_keep_envelope_and_trace(client, path, status, code):
    response = client.get(path, headers={'X-Request-Id': 'error-trace'})
    assert response.status_code == status
    assert response.json()['code'] == code
    assert response.json()['data'] is None
    assert response.json()['requestId'] == 'error-trace'
    assert response.headers['X-Trace-Id'] == 'error-trace'
    assert 'a-secret-that-must-not-escape' not in response.text


def test_liveness_does_not_require_external_models(client):
    response = client.get('/health/live')
    assert response.status_code == 200
    assert response.json()['data']['status'] == 'live'


def test_settings_do_not_generate_master_key():
    settings = Settings(_env_file=None)
    assert settings.encryption_master_key is None
    assert settings.global_run_limit == 5
    assert settings.principal_run_limit == 2
    with pytest.raises(ValueError):
        Settings(_env_file=None, global_run_limit=0)
