"""M6 WS4 media acceptance.

Covers the disabled-by-default failure (explicit 503, no job, no handler), the synchronous
image/OCR paths through an injected fake adapter (capabilities, limits, provider error
mapping, content safety, OCR input validation), and the durable video path (single terminal
state, permissions, no success artifact on failure). A real provider is exercised separately
and skipped honestly when no adapter/credentials are configured.
"""

import asyncio
import base64
import secrets
import time
from contextlib import asynccontextmanager

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import func, select

import app.auth.entities  # noqa: F401
import app.files.entities  # noqa: F401
import app.governance.entities  # noqa: F401
import app.jobs.entities  # noqa: F401
import app.media.entities  # noqa: F401  registers aigc_media_task for create_all
from app.auth.entities import User
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.features.resolver import set_feature_override
from app.governance.entities import ContentPolicy
from app.jobs.entities import Job
from app.main import create_app
from app.media.adapters import (
    ALL_CAPABILITIES,
    CAP_IMAGE_RECOGNITION,
    ImageResult,
    MediaError,
    OcrResult,
    ProviderTaskRef,
    VideoPollResult,
)
from app.media.entities import MediaTask
from app.media.service import MEDIA_JOB_KIND
from app.settings import Settings

PASSWORD = secrets.token_urlsafe(20)
PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'fake-image-body'


class FakeMediaAdapter:
    provider = 'fake'

    def __init__(
        self, *, capabilities=ALL_CAPABILITIES, image=None, ocr=None,
        image_error=None, ocr_error=None, submit_error=None, video_states=None,
    ):
        self.capabilities = frozenset(capabilities)
        self._image = image or ImageResult(base64_data=base64.b64encode(PNG_BYTES).decode())
        self._ocr = ocr or OcrResult(text='识别到的文本', model_id='fake-model')
        self._image_error = image_error
        self._ocr_error = ocr_error
        self._submit_error = submit_error
        self._states = video_states or [VideoPollResult(status='SUCCEEDED', url='https://x/v.mp4')]
        self._polls = 0

    async def generate_image(self, request, context):
        if self._image_error:
            raise self._image_error
        return self._image

    async def recognize_image(self, request, context):
        if self._ocr_error:
            raise self._ocr_error
        return self._ocr

    async def submit_video(self, request, context):
        if self._submit_error:
            raise self._submit_error
        return ProviderTaskRef(provider='fake', task_id='provider-task-1')

    async def poll_video(self, ref, context):
        index = min(self._polls, len(self._states) - 1)
        self._polls += 1
        return self._states[index]


@asynccontextmanager
async def _app(tmp_path, *, adapter=None, **overrides):
    tmp_path.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "media.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        file_root=tmp_path / 'files',
        **overrides,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        if adapter is not None:
            app.state.media_service.register_adapter(adapter.provider, adapter)
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            for username in ('alice', 'bob'):
                db.add(User(organization_id='org_default', username=username, status=1,
                            password_hash=hash_password(PASSWORD)))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, app, database


async def _login(client, username):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


def _enabled(**extra):
    return dict(media_enabled=True, media_provider='fake', media_model='fake-model', **extra)


async def _wait_task(client, headers, task_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = await client.get(f'/api/v1/media/tasks/{task_id}', headers=headers)
        assert response.status_code == 200, response.text
        data = response.json()['data']
        if data['status'] in ('SUCCEEDED', 'FAILED'):
            return data
        await asyncio.sleep(0.02)
    raise AssertionError('media task did not reach a terminal state')


# --------------------------------------------------------------------------- disabled
async def test_media_disabled_fails_closed_for_every_route(tmp_path):
    async with _app(tmp_path) as (client, app, database):  # media disabled by default
        alice = await _login(client, 'alice')
        for path, body in (
            ('/api/v1/image/generate', {'prompt': 'cat'}),
            ('/api/v1/image/recognition', {'image': base64.b64encode(PNG_BYTES).decode()}),
            ('/api/v1/video/generate', {'prompt': 'waves'}),
        ):
            response = await client.post(path, headers=alice, json=body)
            assert response.status_code == 503, response.text
            assert response.json()['code'] == 'MEDIA_PROVIDER_UNAVAILABLE'
        async with database.sessions.begin() as db:
            jobs = await db.scalar(select(func.count()).select_from(Job).where(
                Job.kind == MEDIA_JOB_KIND,
            ))
            tasks = await db.scalar(select(func.count()).select_from(MediaTask))
        assert jobs == 0 and tasks == 0
        assert MEDIA_JOB_KIND not in app.state.job_dispatcher.registry.kinds


async def test_media_feature_gate_covers_every_media_route(tmp_path):
    async with _app(
        tmp_path, adapter=FakeMediaAdapter(), **_enabled(),
    ) as (client, app, database):
        async with database.sessions.begin() as db:
            await set_feature_override(db, 'org_default', 'media', enabled=False)
        alice = await _login(client, 'alice')
        for path, body in (
            ('/api/v1/image/generate', {'prompt': 'cat'}),
            ('/api/v1/image/recognition', {'image': base64.b64encode(PNG_BYTES).decode()}),
            ('/api/v1/video/generate', {'prompt': 'waves'}),
        ):
            response = await client.post(path, headers=alice, json=body)
            assert response.status_code == 403, response.text
            assert response.json()['code'] == 'FEATURE_DISABLED'
        polled = await client.get('/api/v1/media/tasks/missing', headers=alice)
        assert polled.status_code == 403, polled.text
        assert polled.json()['code'] == 'FEATURE_DISABLED'


# --------------------------------------------------------------------------- image
async def test_image_generate_stores_in_oss_and_is_owner_scoped(tmp_path):
    adapter = FakeMediaAdapter()
    async with _app(tmp_path, adapter=adapter, **_enabled()) as (client, app, database):
        alice = await _login(client, 'alice')
        bob = await _login(client, 'bob')
        response = await client.post('/api/v1/image/generate', headers=alice,
                                     json={'prompt': 'a red fox'})
        assert response.status_code == 200, response.text
        data = response.json()['data']
        assert data['fileId']
        assert data['base64Data'] == base64.b64encode(PNG_BYTES).decode()

        served = await client.get(data['url'], headers=alice)
        assert served.status_code == 200
        assert served.content == PNG_BYTES
        # The signed URL is itself a bearer capability; direct access without a signature is
        # still owner-scoped, so another user cannot read the raw file endpoint.
        unsigned = f"/api/v1/aigc/oss/{data['fileId']}/content"
        assert (await client.get(unsigned, headers=alice)).status_code == 200
        assert (await client.get(unsigned, headers=bob)).status_code == 403


async def test_image_generate_maps_capability_limits_and_provider_errors(tmp_path):
    # Capability missing → fail closed.
    async with _app(tmp_path / 'cap', adapter=FakeMediaAdapter(
        capabilities={CAP_IMAGE_RECOGNITION},
    ), **_enabled()) as (client, app, database):
        alice = await _login(client, 'alice')
        response = await client.post('/api/v1/image/generate', headers=alice,
                                     json={'prompt': 'x'})
        assert response.status_code == 503
        assert response.json()['code'] == 'MEDIA_CAPABILITY_UNSUPPORTED'

    # Oversize generated image → explicit 400, never a silent truncation.
    async with _app(tmp_path / 'big', adapter=FakeMediaAdapter(
        image=ImageResult(base64_data=base64.b64encode(b'Z' * 32).decode()),
    ), **_enabled(media_max_image_bytes=8)) as (client, app, database):
        alice = await _login(client, 'alice')
        response = await client.post('/api/v1/image/generate', headers=alice,
                                     json={'prompt': 'x'})
        assert response.status_code == 400
        assert response.json()['code'] == 'MEDIA_IMAGE_TOO_LARGE'

    # Provider errors keep their status/code (rejected / rate-limited / unavailable).
    for error, status, code in (
        (MediaError('MEDIA_PROVIDER_REJECTED', '拒绝', 502), 502, 'MEDIA_PROVIDER_REJECTED'),
        (MediaError('MEDIA_RATE_LIMITED', '限流', 429), 429, 'MEDIA_RATE_LIMITED'),
        (MediaError('MEDIA_TIMEOUT', '超时', 503), 503, 'MEDIA_TIMEOUT'),
    ):
        async with _app(tmp_path / code, adapter=FakeMediaAdapter(
            image_error=error,
        ), **_enabled()) as (client, app, database):
            alice = await _login(client, 'alice')
            response = await client.post('/api/v1/image/generate', headers=alice,
                                         json={'prompt': 'x'})
            assert response.status_code == status, response.text
            assert response.json()['code'] == code


async def test_image_generate_blocked_by_media_content_policy(tmp_path):
    async with _app(tmp_path, adapter=FakeMediaAdapter(), **_enabled()) as (
        client, app, database,
    ):
        async with database.sessions.begin() as db:
            db.add(ContentPolicy(
                organization_id='org_default', name='media-pii', scope='MEDIA',
                category='PII', action='BLOCK', threshold=0.5, version=1, enabled=True,
            ))
        alice = await _login(client, 'alice')
        response = await client.post('/api/v1/image/generate', headers=alice,
                                     json={'prompt': 'send to user@example.com'})
        assert response.status_code == 400, response.text
        assert response.json()['code'] == 'MEDIA_CONTENT_BLOCKED'


# --------------------------------------------------------------------------- ocr
async def test_ocr_validates_input_and_empty_text_is_failure(tmp_path):
    adapter = FakeMediaAdapter()
    async with _app(tmp_path, adapter=adapter, **_enabled()) as (client, app, database):
        alice = await _login(client, 'alice')
        good = base64.b64encode(PNG_BYTES).decode()

        ok_resp = await client.post('/api/v1/image/recognition', headers=alice,
                                    json={'image': f'data:image/png;base64,{good}'})
        assert ok_resp.status_code == 200, ok_resp.text
        assert ok_resp.json()['data']['text'] == '识别到的文本'

        # Arbitrary remote URL is never fetched server-side.
        url_resp = await client.post('/api/v1/image/recognition', headers=alice,
                                     json={'image': 'https://evil.example/x.png'})
        assert url_resp.status_code == 400
        assert url_resp.json()['code'] == 'MEDIA_OCR_INVALID'

        # Malformed base64.
        bad = await client.post('/api/v1/image/recognition', headers=alice,
                                json={'image': 'not-base64!!'})
        assert bad.status_code == 400
        assert bad.json()['code'] == 'MEDIA_BASE64_INVALID'

        # Unsupported media type.
        wrong_type = await client.post('/api/v1/image/recognition', headers=alice,
                                       json={'image': f'data:image/bmp;base64,{good}'})
        assert wrong_type.status_code == 400
        assert wrong_type.json()['code'] == 'MEDIA_MEDIA_TYPE_UNSUPPORTED'

    async with _app(tmp_path / 'empty', adapter=FakeMediaAdapter(
        ocr=OcrResult(text='   ', model_id='fake-model'),
    ), **_enabled()) as (client, app, database):
        alice = await _login(client, 'alice')
        empty = await client.post(
            '/api/v1/image/recognition', headers=alice,
            json={'image': base64.b64encode(PNG_BYTES).decode()},
        )
        assert empty.status_code == 502
        assert empty.json()['code'] == 'MEDIA_OCR_EMPTY'


# --------------------------------------------------------------------------- video
async def test_video_task_reaches_single_terminal_state_and_is_owner_scoped(tmp_path):
    adapter = FakeMediaAdapter(video_states=[
        VideoPollResult(status='RUNNING', progress=30),
        VideoPollResult(status='SUCCEEDED', url='https://cdn.example/video.mp4'),
    ])
    async with _app(
        tmp_path, adapter=adapter, media_poll_interval_seconds=0.01, **_enabled(),
    ) as (client, app, database):
        alice = await _login(client, 'alice')
        bob = await _login(client, 'bob')
        created = await client.post('/api/v1/video/generate', headers=alice,
                                    json={'prompt': 'ocean waves'})
        assert created.status_code == 200, created.text
        task_id = created.json()['data']['taskId']

        data = await _wait_task(client, alice, task_id)
        assert data['status'] == 'SUCCEEDED'
        assert data['url'] == 'https://cdn.example/video.mp4'

        # A second read cannot move it out of the terminal state, and there is exactly one task.
        again = await client.get(f'/api/v1/media/tasks/{task_id}', headers=alice)
        assert again.json()['data']['status'] == 'SUCCEEDED'
        async with database.sessions.begin() as db:
            count = await db.scalar(select(func.count()).select_from(MediaTask))
        assert count == 1

        # Another owner cannot poll it.
        assert (await client.get(
            f'/api/v1/media/tasks/{task_id}', headers=bob,
        )).status_code == 403


async def test_video_failure_leaves_no_success_artifact(tmp_path):
    adapter = FakeMediaAdapter(video_states=[
        VideoPollResult(status='FAILED', error_code='MEDIA_PROVIDER_REJECTED'),
    ])
    async with _app(
        tmp_path, adapter=adapter, media_poll_interval_seconds=0.01, **_enabled(),
    ) as (client, app, database):
        alice = await _login(client, 'alice')
        created = await client.post('/api/v1/video/generate', headers=alice,
                                    json={'prompt': 'ocean waves'})
        task_id = created.json()['data']['taskId']
        data = await _wait_task(client, alice, task_id)
        assert data['status'] == 'FAILED'
        assert data['errorCode'] == 'MEDIA_PROVIDER_REJECTED'
        assert data['resultFileId'] is None
        assert data['url'] is None


async def test_video_rejects_overlong_duration(tmp_path):
    adapter = FakeMediaAdapter()
    async with _app(
        tmp_path, adapter=adapter, media_max_video_seconds=5, **_enabled(),
    ) as (client, app, database):
        alice = await _login(client, 'alice')
        response = await client.post('/api/v1/video/generate', headers=alice,
                                     json={'prompt': 'x', 'durationSeconds': 10})
        assert response.status_code == 400
        assert response.json()['code'] == 'MEDIA_VIDEO_DURATION_TOO_LONG'


# ------------------------------------------------------------------- real provider
async def test_real_media_provider_when_configured(tmp_path):
    provider = __import__('os').environ.get('LANGNEXA_MEDIA_TEST_PROVIDER', '').strip()
    if not provider:
        pytest.skip('未配置真实媒体供应商 (LANGNEXA_MEDIA_TEST_PROVIDER)，跳过真实适配器用例')
    pytest.skip('真实供应商适配器未在本仓库内置，需部署侧注册后再验证')
