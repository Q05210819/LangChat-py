"""M6 WS7 sandbox acceptance.

Covers the parts that must hold with execution disabled by default (explicit error, no job
created, handler not registered), the egress allowlist parser, and the log path via an
injected fake runner so no Docker daemon is required. Real container execution is exercised
separately and skipped when Docker/seccomp are unavailable.
"""

import asyncio
import hashlib
import os
import secrets
import shutil
import subprocess
import time
from contextlib import asynccontextmanager

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import func, select

import app.runtime.entities  # noqa: F401  registers conversation/run for create_all
import app.sandbox.entities  # noqa: F401
import app.workspace.entities  # noqa: F401
from app.api.errors import PlatformError
from app.auth.entities import User
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.jobs.entities import Job
from app.main import create_app
from app.sandbox.egress import EgressRule, parse_egress_allowlist
from app.sandbox.runner import SandboxRunResult
from app.sandbox.service import SANDBOX_JOB_KIND
from app.settings import Settings

PASSWORD = secrets.token_urlsafe(20)


class FakeRunner:
    def __init__(self, *, output=b'', exit_code=0, timed_out=False):
        self.output = output
        self.exit_code = exit_code
        self.timed_out = timed_out
        self.calls = 0

    async def preflight(self):
        return 'python-sandbox'

    async def run(self, *, image, script):
        self.calls += 1
        return SandboxRunResult(
            exit_code=self.exit_code, timed_out=self.timed_out, output=self.output,
        )


@asynccontextmanager
async def _app(tmp_path, *, runner=None, **overrides):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "sandbox.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        file_root=tmp_path / 'files',
        **overrides,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        if runner is not None:
            app.state.sandbox_service.runner = runner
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


async def _create_workspace(client, headers):
    response = await client.post('/api/v1/aigc/workspaces', headers=headers,
                                 json={'name': '默认工作空间'})
    assert response.status_code == 200, response.text
    return response.json()['data']


async def _wait_terminal(client, headers, execution_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = await client.get(
            f'/api/v1/aigc/sandbox/executions/{execution_id}', headers=headers,
        )
        assert response.status_code == 200, response.text
        data = response.json()['data']
        if data['status'] in ('SUCCEEDED', 'FAILED', 'TIMEOUT', 'REJECTED'):
            return data
        await asyncio.sleep(0.05)
    raise AssertionError('sandbox execution did not reach a terminal state')


# --------------------------------------------------------------------------- disabled
async def test_sandbox_disabled_is_explicit_and_never_dispatches(tmp_path):
    async with _app(tmp_path) as (client, app, database):  # sandbox_enabled defaults off
        alice = await _login(client, 'alice')
        response = await client.post('/api/v1/aigc/sandbox/execute', headers=alice, json={
            'workspaceId': 'ws-any', 'language': 'python', 'script': 'print(1)',
        })
        assert response.status_code == 503, response.text
        assert response.json()['code'] == 'SANDBOX_DISABLED'
        # No execution job was created and no handler is wired for dispatch.
        async with database.sessions.begin() as db:
            count = await db.scalar(select(func.count()).select_from(Job).where(
                Job.kind == SANDBOX_JOB_KIND,
            ))
        assert count == 0
        assert SANDBOX_JOB_KIND not in app.state.job_dispatcher.registry.kinds


# --------------------------------------------------------------------------- egress
def test_egress_allowlist_parser_accepts_valid_and_rejects_illegal():
    rules = parse_egress_allowlist(['example.com:443', 'api.example.com:80'])
    assert rules == [EgressRule('example.com', 443), EgressRule('api.example.com', 80)]

    for bad in (
        '10.0.0.1:443',            # IP literal
        '*.example.com:443',       # wildcard
        'example.com',             # missing port
        'example.com:8080',        # arbitrary port
        'https://example.com:443',  # URL scheme
        'example.com/path:443',    # URL path
        'bad_host:443',            # illegal hostname
        '',                        # empty
        '10.0.0.0/8:443',          # CIDR block
    ):
        with pytest.raises(PlatformError) as excinfo:
            parse_egress_allowlist([bad])
        assert excinfo.value.code == 'SANDBOX_EGRESS_INVALID'


# --------------------------------------------------------------------------- log path
async def test_enabled_sandbox_truncates_logs_to_private_oss(tmp_path):
    fake = FakeRunner(output=b'X' * 500)
    async with _app(
        tmp_path, runner=fake, sandbox_enabled=True, sandbox_max_log_bytes=64,
    ) as (client, app, database):
        alice = await _login(client, 'alice')
        bob = await _login(client, 'bob')
        workspace = await _create_workspace(client, alice)
        created = await client.post('/api/v1/aigc/sandbox/execute', headers=alice, json={
            'workspaceId': workspace['id'], 'language': 'python', 'script': 'print(1)',
        })
        assert created.status_code == 200, created.text
        execution_id = created.json()['data']['executionId']
        data = await _wait_terminal(client, alice, execution_id)

        assert fake.calls == 1
        assert data['status'] == 'SUCCEEDED'
        assert data['logsTruncated'] is True
        truncated = b'X' * 64
        assert data['logsSha256'] == hashlib.sha256(truncated).hexdigest()
        assert data['artifactFileIds'] == []
        assert data['logsFileId']

        # Logs are served to the owner through the authorized file endpoint...
        logs = await client.get(
            f"/api/v1/aigc/oss/{data['logsFileId']}/content", headers=alice,
        )
        assert logs.status_code == 200
        assert logs.content == truncated
        # ...but an unauthorized principal cannot read them.
        denied = await client.get(
            f"/api/v1/aigc/oss/{data['logsFileId']}/content", headers=bob,
        )
        assert denied.status_code == 403
        # Nor can another owner read the execution row.
        assert (await client.get(
            f'/api/v1/aigc/sandbox/executions/{execution_id}', headers=bob,
        )).status_code == 403


async def test_enabled_sandbox_rejects_bad_language_and_oversize_script(tmp_path):
    async with _app(
        tmp_path, runner=FakeRunner(), sandbox_enabled=True, sandbox_max_script_bytes=10,
    ) as (client, app, database):
        alice = await _login(client, 'alice')
        workspace = await _create_workspace(client, alice)
        bad_lang = await client.post(
            '/api/v1/aigc/sandbox/execute', headers=alice,
            json={'workspaceId': workspace['id'], 'language': 'bash', 'script': 'x'},
        )
        assert bad_lang.status_code == 400
        assert bad_lang.json()['code'] == 'SANDBOX_LANGUAGE_UNSUPPORTED'
        too_big = await client.post(
            '/api/v1/aigc/sandbox/execute', headers=alice,
            json={'workspaceId': workspace['id'], 'language': 'python',
                  'script': 'print(123456789012345)'},
        )
        assert too_big.status_code == 400
        assert too_big.json()['code'] == 'SANDBOX_SCRIPT_TOO_LARGE'


# ------------------------------------------------------------------- real container
def _docker_ready() -> bool:
    if shutil.which('docker') is None:
        return False
    try:
        completed = subprocess.run(
            ['docker', 'version', '--format', '{{.Server.Version}}'],
            capture_output=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


async def test_real_container_execution_when_configured(tmp_path):
    image = os.environ.get('LANGNEXA_SANDBOX_TEST_IMAGE', '').strip()
    seccomp = os.environ.get('LANGNEXA_SANDBOX_TEST_SECCOMP', '').strip()
    missing: list[str] = []
    if not _docker_ready():
        missing.append('Docker 守护进程不可用')
    if not image:
        missing.append('未设置 LANGNEXA_SANDBOX_TEST_IMAGE')
    if not seccomp or not os.path.isfile(seccomp):
        missing.append('未设置有效的 LANGNEXA_SANDBOX_TEST_SECCOMP')
    if missing:
        pytest.skip('真实容器执行需要: ' + '; '.join(missing))

    async with _app(
        tmp_path, sandbox_enabled=True, sandbox_image=image,
        sandbox_allowed_images=(image,), sandbox_seccomp_profile=seccomp,
    ) as (client, _app_obj, _database):
        alice = await _login(client, 'alice')
        workspace = await _create_workspace(client, alice)
        created = await client.post('/api/v1/aigc/sandbox/execute', headers=alice, json={
            'workspaceId': workspace['id'], 'language': 'python',
            'script': 'print("hello-from-container")',
        })
        assert created.status_code == 200, created.text
        execution_id = created.json()['data']['executionId']
        data = await _wait_terminal(client, alice, execution_id, timeout=120)
        assert data['status'] == 'SUCCEEDED', data
        logs = await client.get(
            f"/api/v1/aigc/oss/{data['logsFileId']}/content", headers=alice,
        )
        assert logs.status_code == 200
        assert b'hello-from-container' in logs.content
