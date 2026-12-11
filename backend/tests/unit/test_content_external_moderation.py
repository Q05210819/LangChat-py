"""Configured external moderation must actually call the provider and fail closed.

The provider contract is a JSON POST (``{"text", "direction"}``) answered with a 2xx
``{"decision", "categories", "scores"}``. Every deviation — empty URL, timeout, transport
error, non-2xx, malformed JSON or an unknown decision — must produce BLOCK/ERROR.
"""

import json

import httpx
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.governance.content import ContentSafetyService
from app.settings import Settings

URL = 'https://moderation.test/check'


def _service(handler=None, *, url: str = URL, **overrides) -> ContentSafetyService:
    settings = Settings(
        _env_file=None,
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        content_moderation_url=url,
        **overrides,
    )
    if handler is None:
        def factory():
            raise AssertionError('moderation provider must not be called')
    else:
        transport = httpx.MockTransport(handler)

        def factory():
            return httpx.AsyncClient(transport=transport)
    return ContentSafetyService(settings, client_factory=factory)


def _assert_failure(result, version: str = 'external:error') -> None:
    assert result.decision == 'BLOCK'
    assert result.status == 'ERROR'
    assert result.categories == ['EXTERNAL_UNAVAILABLE']
    assert result.scores == {}
    assert result.policy_version == version
    assert result.allows_side_effect() is False
    assert result.allows_visible_output() is False


async def test_configured_provider_allow_is_honoured_and_payload_matches_contract():
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url == httpx.URL(URL)
        assert json.loads(request.content) == {'text': 'hello', 'direction': 'INPUT'}
        return httpx.Response(
            200, json={'decision': 'ALLOW', 'categories': [], 'scores': {}},
        )

    result = await _service(handler)._check_external('hello', 'INPUT', 'digest', 'hello')

    assert len(seen) == 1
    assert result.decision == 'ALLOW'
    assert result.status == 'PASS'
    assert result.policy_version == 'external:configured'
    assert result.allows_side_effect() is True


async def test_configured_provider_block_is_honoured():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            'decision': 'BLOCK',
            'categories': ['TOXIC'],
            'scores': {'TOXIC': 0.97},
        })

    result = await _service(handler)._check_external('bad', 'INPUT', 'digest', 'bad')

    assert result.decision == 'BLOCK'
    assert result.status == 'BLOCKED'
    assert result.categories == ['TOXIC']
    assert result.scores == {'TOXIC': 0.97}
    assert result.allows_side_effect() is False


async def test_configured_provider_timeout_fails_closed():
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout('slow provider', request=request)

    _assert_failure(await _service(handler)._check_external('x', 'INPUT', 'd', 'x'))


async def test_configured_provider_transport_error_fails_closed():
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('provider down', request=request)

    _assert_failure(await _service(handler)._check_external('x', 'INPUT', 'd', 'x'))


async def test_configured_provider_http_error_fails_closed():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={'decision': 'ALLOW'})

    _assert_failure(await _service(handler)._check_external('x', 'INPUT', 'd', 'x'))


async def test_configured_provider_malformed_body_fails_closed():
    async def not_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='not json')

    _assert_failure(await _service(not_json)._check_external('x', 'INPUT', 'd', 'x'))

    async def unknown_decision(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={'decision': 'MAYBE'})

    _assert_failure(
        await _service(unknown_decision)._check_external('x', 'INPUT', 'd', 'x'),
    )


async def test_empty_url_fails_closed_without_calling_a_provider():
    result = await _service(url='')._check_external('x', 'INPUT', 'd', 'x')

    _assert_failure(result, version='external:unconfigured')
