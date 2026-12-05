"""Feature resolution and per-organization gating (SaaS Wave 2-B).

Priority contract: **hard-disable > plan > organization override > default**.
A plan that disables a feature is a ceiling — an organization override cannot re-enable it.
Resolved maps are cached per organization and an override write must invalidate that cache.
"""

import secrets
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app.auth.entities import Account, User
from app.auth.seed import seed
from app.db import Base
from app.features.resolver import (
    DEFAULT_FEATURES,
    FeatureResolver,
    resolve_features,
    set_feature_override,
)
from app.main import create_app
from app.settings import Settings


def flag(key, enabled):
    return SimpleNamespace(feature_key=key, enabled=enabled)


def resolver(flags=(), *, plan=None, hard_disabled=None, defaults=None):
    return FeatureResolver(
        flags, plan=plan, hard_disabled=hard_disabled, defaults=defaults,
    ).effective()


def test_defaults_apply_when_nothing_narrows_them():
    assert resolver() == DEFAULT_FEATURES


def test_organization_override_narrows_an_enabled_default():
    result = resolver([flag('knowledge', False)], defaults={'knowledge': True})
    assert result['knowledge'] is False


def test_organization_override_can_widen_an_enabled_default():
    result = resolver([flag('sandbox', False)], defaults={'sandbox': True})
    assert result['sandbox'] is False
    assert resolver([flag('sandbox', True)], defaults={'sandbox': False})['sandbox'] is True


def test_deployment_hard_disable_beats_everything():
    result = resolver(
        [flag('knowledge', True)],
        plan={'knowledge': True},
        hard_disabled={'knowledge'},
        defaults={'knowledge': True},
    )
    assert result['knowledge'] is False


def test_low_plan_override_cannot_enable():
    # The plan forbids workflows; an organization override asking for it is ignored.
    result = resolver(
        [flag('workflows', True)], plan={'workflows': False},
        defaults={'workflows': True},
    )
    assert result['workflows'] is False


def test_plan_outranks_organization_override():
    assert resolver(
        [flag('media', True)], plan={'media': False}, defaults={'media': True},
    )['media'] is False
    assert resolver(
        [flag('media', False)], plan={'media': True}, defaults={'media': False},
    )['media'] is True


def test_plan_may_introduce_features_absent_from_defaults():
    assert resolver(plan={'extra': True})['extra'] is True


@pytest.fixture
async def feature_app(tmp_path):
    password = secrets.token_urlsafe(20)
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "features.db"}',
        bootstrap_admin_password=SecretStr(password),
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, database, password


async def login(client, password):
    response = await client.post('/api/v1/auth/login', json={
        'username': 'admin', 'password': password,
    })
    assert response.status_code == 200, response.text
    data = response.json()['data']
    return {'Authorization': data['tokenValue']}, data['userId']


async def _features(client, headers) -> dict:
    response = await client.get('/api/v1/auth/organization-profile', headers=headers)
    assert response.status_code == 200, response.text
    return response.json()['data']['features']


async def test_organization_profile_returns_effective_features(feature_app):
    client, _database, password = feature_app
    headers, _user_id = await login(client, password)
    features = await _features(client, headers)
    assert set(features) == set(DEFAULT_FEATURES)
    assert all(features.values())


async def test_override_write_invalidates_the_per_organization_cache(feature_app):
    client, database, password = feature_app
    headers, _user_id = await login(client, password)

    async with database.sessions() as db:
        # Prime the cache with the defaults.
        cached = await resolve_features(db, 'org_default')
    assert cached['files'] is True

    async with database.sessions.begin() as db:
        await set_feature_override(db, 'org_default', 'files', enabled=False)

    async with database.sessions() as db:
        fresh = await resolve_features(db, 'org_default')
    assert fresh['files'] is False

    # The endpoint reads the same cached map, so it must reflect the override too.
    assert (await _features(client, headers))['files'] is False

    async with database.sessions.begin() as db:
        await set_feature_override(db, 'org_default', 'files', enabled=True)
    assert (await _features(client, headers))['files'] is True


async def test_disabled_feature_blocks_the_file_upload_entrypoint(feature_app):
    client, database, password = feature_app
    headers, _user_id = await login(client, password)

    async with database.sessions.begin() as db:
        await set_feature_override(db, 'org_default', 'files', enabled=False)

    response = await client.post(
        '/api/v1/aigc/oss/upload', headers=headers,
        files={'file': ('note.txt', b'hello', 'text/plain')},
    )
    assert response.status_code == 403, response.text
    assert response.json()['code'] == 'FEATURE_DISABLED'

    # Re-enabling lifts the gate at the dependency layer (the upload itself may still
    # fail downstream for storage reasons, but it must get past the feature check).
    async with database.sessions.begin() as db:
        await set_feature_override(db, 'org_default', 'files', enabled=True)
    response = await client.post(
        '/api/v1/aigc/oss/upload', headers=headers,
        files={'file': ('note.txt', b'hello', 'text/plain')},
    )
    assert response.json().get('code') != 'FEATURE_DISABLED', response.text


async def test_signup_honours_deployment_feature_default(feature_app, monkeypatch):
    client, _database, password = feature_app
    headers, _user_id = await login(client, password)
    # Signup runs before a tenant exists; only the deployment default can stop it.
    import app.auth.signup_router as signup_router

    monkeypatch.setattr(signup_router, 'deployment_feature_enabled', lambda _key: False)
    response = await client.post('/api/v1/auth/signup', json={
        'email': 'new@example.com', 'password': 'correct horse battery',
        'orgName': 'New Org', 'slug': 'new-org',
    })
    assert response.status_code == 403, response.text
    assert response.json()['code'] == 'SIGNUP_DISABLED'


async def test_account_password_hash_is_the_only_source_of_truth(feature_app):
    client, database, password = feature_app
    await login(client, password)
    async with database.sessions() as db:
        user = await db.get(User, 'user_admin')
        account = await db.get(Account, user.account_id)
    assert account.password_hash.startswith('$argon2id$')
    # Migration 0028 dropped the per-user column; only the transient ClassVar bridge
    # remains in Python code, never a mapped column.
    assert 'password_hash' not in User.__table__.columns
    assert 'password_hash' in Account.__table__.columns