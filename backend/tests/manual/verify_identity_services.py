"""Controlled PG16/Redis smoke check.

Run: uv run python -m tests.manual.verify_identity_services [--browser]

Creates only uniquely named throwaway containers, binds random loopback ports, mounts
no host directories/socket, and stops only those containers. Secrets stay in memory.
"""
import asyncio
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import httpx
from sqlalchemy import func, select

from app.auth.entities import Menu, Role, RoleMenu, User, UserRole
from app.main import create_app
from app.settings import Settings

BACKEND = Path(__file__).resolve().parents[2]


def run(*args: str, env: dict[str, str]) -> str:
    result = subprocess.run(['uv', 'run', *args], cwd=BACKEND, env=env,
                            capture_output=True, text=True, timeout=240)
    if result.returncode:
        # Do not echo subprocess output: driver exceptions can contain connection material.
        raise RuntimeError(f'{args[0]} verification command failed (exit {result.returncode})')
    return result.stdout.strip()


async def check_api(env: dict[str, str], admin_password: str):
    settings = Settings(_env_file=None, **{
        key.removeprefix('LANGNEXA_').lower(): value
        for key, value in env.items() if key.startswith('LANGNEXA_')
    })
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            ready = await client.get('/health/ready')
            assert ready.status_code == 200, 'PG16/Redis readiness failed'
            response = await client.post('/api/v1/auth/login', json={
                'username': 'admin', 'password': admin_password,
            })
            assert response.status_code == 200, 'Login against migrated PostgreSQL failed'
            headers = {'Authorization': response.json()['data']['tokenValue']}
            profile = await client.get('/api/v1/auth/me', headers=headers)
            assert profile.json()['data']['roles'] == ['ADMIN']
            routes = await client.get('/api/v1/auth/access-routes', headers=headers)
            assert any(route['path'] == '/permissions' for route in routes.json()['data'])
            assert (await client.get('/api/v1/auth/users', headers=headers)).status_code == 200
            duplicate = await client.post('/api/v1/auth/users', headers=headers, json={
                'username': 'admin', 'password': secrets.token_urlsafe(20),
            })
            assert duplicate.status_code == 400, 'Duplicate user must return a platform error'
            assert duplicate.json()['code'] == 'COMMON_400'
            assert 'password' not in duplicate.text.lower()
            assert (await client.post('/api/v1/auth/logout', headers=headers)).json()['data'] is True
            assert (await client.get('/api/v1/auth/me', headers=headers)).status_code == 401
        async with app.state.database.sessions() as db:
            counts = [await db.scalar(select(func.count()).select_from(model))
                      for model in [User, Role, Menu, UserRole, RoleMenu]]
            assert counts == [1, 4, 19, 1, 16], f'Unexpected seed row counts: {counts}'
    print('PASS: PG16 migration + repeated seed + Redis ready + raw-token login/me/routes/logout')


def check_browser(env: dict[str, str]):
    frontend = BACKEND.parent / 'frontend'
    # Match the unchanged upstream Vite proxy. Never reuse/stop unrelated listeners.
    for port in [8080, 5888]:
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', port))
    processes = []
    with tempfile.TemporaryFile() as logs:
        try:
            for command, cwd, url in [
                (['uv', 'run', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8080'],
                 BACKEND, 'http://127.0.0.1:8080/health/ready'),
                (['uv', 'run', '--project', str(BACKEND), 'node',
                  str(frontend / 'node_modules/vite/bin/vite.js'), '--host', '127.0.0.1',
                  '--port', '5888', '--strictPort'], frontend / 'apps/langnexa',
                 'http://127.0.0.1:5888/auth/login'),
            ]:
                process = subprocess.Popen(command, cwd=cwd, env=env, stdout=logs, stderr=logs,
                                           start_new_session=sys.platform != 'win32')
                processes.append(process)
                deadline = time.monotonic() + 120
                with httpx.Client(trust_env=False) as client:
                    while time.monotonic() < deadline:
                        if process.poll() is not None:
                            raise RuntimeError('Owned smoke-test service exited before readiness')
                        try:
                            if client.get(url, timeout=2).status_code == 200:
                                break
                        except httpx.HTTPError:
                            pass
                        time.sleep(0.5)
                    else:
                        raise RuntimeError('Owned smoke-test service did not become ready')
            result = subprocess.run(
                ['uv', 'run', '--project', str(BACKEND), 'node', 'tests/e2e/identity-smoke.mjs'],
                cwd=frontend, env=env, text=True, capture_output=True, timeout=180,
            )
            if result.returncode:
                # Browser errors have no input values; redact the generated password regardless.
                detail = (result.stdout + result.stderr).replace(env['LANGNEXA_BOOTSTRAP_ADMIN_PASSWORD'], '[REDACTED]')
                raise RuntimeError(f'Browser smoke failed: {detail}')
            print(result.stdout.strip())
        finally:
            for process in reversed(processes):
                if process.poll() is None:
                    if sys.platform == 'win32':
                        subprocess.run(['uv', 'run', 'taskkill', '/PID', str(process.pid), '/T', '/F'],
                                       capture_output=True, timeout=30)
                    else:
                        os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=30)


def main():
    env = {key: value for key, value in os.environ.items() if not key.startswith('LANGNEXA_')}
    password, admin_password = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    env['POSTGRES_PASSWORD'] = password
    suffix = uuid4().hex[:12]
    pg, redis = f'langnexa-t2-pg-{suffix}', f'langnexa-t2-redis-{suffix}'
    started = []
    try:
        for name, image, port, extra in [
            (pg, 'postgres:16.6', '5432', ['-e', 'POSTGRES_PASSWORD', '-e', 'POSTGRES_DB=langnexa_test']),
            (redis, 'redis:7.4-alpine', '6379', []),
        ]:
            run('docker', 'run', '--rm', '-d', '--name', name, '-p', f'127.0.0.1::{port}',
                *extra, image, env=env)
            started.append(name)
        pg_port = run('docker', 'port', pg, '5432', env=env).split(':')[-1]
        redis_port = run('docker', 'port', redis, '6379', env=env).split(':')[-1]
        env.update(
            LANGNEXA_DATABASE_URL=f'postgresql+psycopg://postgres:{password}@127.0.0.1:{pg_port}/langnexa_test',
            LANGNEXA_REDIS_URL=f'redis://127.0.0.1:{redis_port}/0',
            LANGNEXA_BOOTSTRAP_ADMIN_PASSWORD=admin_password,
        )

        async def wait_for_pg():
            for _ in range(60):
                try:
                    await asyncio.to_thread(run, 'docker', 'exec', pg,
                                            'pg_isready', '-U', 'postgres', env=env)
                    return
                except RuntimeError:
                    await asyncio.sleep(1)
            raise RuntimeError('Disposable PostgreSQL did not become ready')

        asyncio.run(wait_for_pg())
        for command in [
            ('alembic', 'upgrade', 'head'), ('alembic', 'upgrade', 'head'),
            ('alembic', 'check'), ('python', '-m', 'app.auth.seed'),
            ('python', '-m', 'app.auth.seed'),
        ]:
            run(*command, env=env)
        loop_factory = asyncio.SelectorEventLoop if sys.platform == 'win32' else None
        asyncio.run(check_api(env, admin_password), loop_factory=loop_factory)
        if '--browser' in sys.argv:
            check_browser(env)
        run('alembic', 'downgrade', 'base', env=env)
        run('alembic', 'upgrade', 'head', env=env)
        print('PASS: PG16 downgrade/re-upgrade; no pre-existing databases or volumes touched')
    finally:
        for name in reversed(started):
            run('docker', 'stop', name, env=env)


if __name__ == '__main__':
    main()
