"""SaaS Wave 3-E: the plan in force drives an organization's feature map.

These tests pin the two request-path behaviours 3-E is responsible for:

* a subscription change is reflected on ``/auth/me`` without re-login (the resolver reads
  fresh from ``entitlements.plan_features`` and the cache is dropped on change);
* self-service provisioning writes a starting subscription and mirrors it onto
  ``organizations.plan_id`` so a brand-new tenant is on a real plan immediately.

The plan catalogue is inserted directly (no Alembic here); the acceptance/migration test
for the seeded catalogue lives in ``test_migrations.py``.
"""

import json
import secrets

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.auth.entities import Organization
from app.auth.seed import seed
from app.billing.entities import Plan, Subscription
from app.db import Base
from app.features.resolver import invalidate_feature_cache
from app.main import create_app
from app.settings import Settings

_FREE_FEATURES = {
    'signup': True, 'invitations': True, 'files': True, 'knowledge': True,
    'workflows': False, 'media': False, 'mcp': False, 'sandbox': False,
}
_TRIAL_FEATURES = {
    'signup': True, 'invitations': True, 'files': True, 'knowledge': True,
    'workflows': True, 'media': True, 'mcp': True, 'sandbox': True,
}


def _plan(plan_id: str, code: str, features: dict) -> Plan:
    return Plan(
        id=plan_id, code=code, name=code, features_json=json.dumps(features),
    )


@pytest.fixture
async def billing_app(tmp_path):
    password = secrets.token_urlsafe(20)
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "plan.db"}',
        bootstrap_admin_password=SecretStr(password),
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            db.add(_plan('plan_free', 'FREE', _FREE_FEATURES))
            db.add(_plan('plan_trial', 'TRIAL', _TRIAL_FEATURES))
            await db.flush()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, database, password


async def login(client, password: str):
    response = await client.post('/api/v1/auth/login', json={
        'username': 'admin', 'password': password,
    })
    assert response.status_code == 200, response.text
    data = response.json()['data']
    return {'Authorization': data['tokenValue']}, data


async def test_changing_the_subscription_plan_moves_me_features(billing_app):
    client, database, password = billing_app
    headers, data = await login(client, password)
    org_id = data['tenantId']

    # Start the tenant on FREE: the gated features are off on /me.
    async with database.sessions.begin() as db:
        db.add(Subscription(
            organization_id=org_id, plan_id='plan_free', status='ACTIVE',
            current_period_start=0, current_period_end=1,
        ))
    invalidate_feature_cache(org_id)
    me = (await client.get('/api/v1/auth/me', headers=headers)).json()['data']
    assert me['features']['workflows'] is False
    assert me['features']['knowledge'] is True

    # Move the very same session to TRIAL; the next /me reflects the new plan.
    async with database.sessions.begin() as db:
        subscription = await db.scalar(
            select(Subscription).where(Subscription.organization_id == org_id)
        )
        subscription.plan_id = 'plan_trial'
    invalidate_feature_cache(org_id)
    me = (await client.get('/api/v1/auth/me', headers=headers)).json()['data']
    assert me['features']['workflows'] is True
    assert me['features']['media'] is True


async def test_signup_attaches_the_trial_subscription_and_backfills_plan(billing_app):
    client, database, _password = billing_app
    response = await client.post('/api/v1/auth/signup', json={
        'email': 'owner@example.com',
        'password': 'correct horse battery',
        'orgName': 'Acme Inc',
        'slug': 'acme',
    })
    assert response.status_code == 200, response.text

    async with database.sessions() as db:
        organization = await db.scalar(
            select(Organization).where(Organization.slug == 'acme')
        )
        assert organization is not None
        subscription = await db.scalar(
            select(Subscription).where(
                Subscription.organization_id == organization.id,
            )
        )
    # Trial deployments start every self-signup on the TRIAL plan, TRIALING, with the
    # organization's plan_id mirror kept in sync.
    assert subscription is not None
    assert subscription.plan_id == 'plan_trial'
    assert subscription.status == 'TRIALING'
    assert organization.plan_id == 'plan_trial'
