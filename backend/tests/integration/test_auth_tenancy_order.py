"""Regression: ``current_identity`` must set the tenant context *before* any
tenant-scoped billing read.

With ``TENANCY_ENFORCE`` and ``rate_limit_enabled`` both on (the product defaults),
``current_identity`` calls ``entitlements.enforce_rate_limit`` -> ``resolve_plan``, which
reads the tenant-scoped ``subscriptions``/``plans`` tables. If the tenant context is set
only afterwards, the fail-closed ORM filter raises ``TENANCY_CONTEXT_MISSING`` (HTTP 500)
and every authenticated endpoint fails, while login keeps working. These tests pin the
context-before-read ordering and the contextvar surviving the authentication session.
"""

import secrets

import httpx
import pytest
from pydantic import SecretStr

import app.tenancy.filter as tenancy_filter
from app.auth.seed import seed
from app.billing.entities import Plan, Subscription
from app.db import Base
from app.main import create_app
from app.settings import Settings
from app.tenancy.context import current, reset_context


@pytest.fixture
async def tenancy_app(tmp_path):
    password = secrets.token_urlsafe(20)
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "auth_tenancy.db"}',
        bootstrap_admin_password=SecretStr(password),
        # Both switches are the product defaults; pin them so this test keeps reproducing
        # the ordering bug even if a default later changes.
        rate_limit_enabled=True,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            # A plan with a non-zero RPM makes ``enforce_rate_limit`` resolve the
            # tenant-scoped subscription and plan rows while the request authenticates.
            db.add(Plan(id='plan_rpm', code='RPM', name='RPM', rate_limit_rpm=600))
            await db.flush()
            db.add(Subscription(
                organization_id=settings.default_organization_id,
                plan_id='plan_rpm',
                status='ACTIVE',
                current_period_start=0,
                current_period_end=10**15,
            ))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, database, password


async def _login(client, password: str) -> dict[str, str]:
    response = await client.post('/api/v1/auth/login', json={
        'username': 'admin', 'password': password,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def test_current_identity_sets_context_before_rate_limit_read(
    tenancy_app, monkeypatch,
):
    client, _, password = tenancy_app
    headers = await _login(client, password)

    # The shared suite disables enforcement for legacy tests; opt back in so the ORM
    # tenant filter is actually live for this request.
    monkeypatch.setattr(tenancy_filter, 'TENANCY_ENFORCE', True)
    reset_context()

    response = await client.get('/api/v1/auth/me', headers=headers)

    # Before the fix this is a 500 TENANCY_CONTEXT_MISSING raised from enforce_rate_limit.
    assert response.status_code == 200, response.text
    body = response.json()['data']
    assert body['username'] == 'admin'
    assert isinstance(body['features'], dict)
    # ``resolve_features`` runs in the route body, *after* the authentication session has
    # closed; its tenant-scoped reads succeeding proves the contextvar survived the block.
    # The middleware then cleared it once the request finished.
    assert current() is None
