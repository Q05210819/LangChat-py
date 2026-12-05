"""Organization listing and switching for a signed-in account (SaaS Wave 2-E).

A user belongs to one organization per membership. The account behind it may hold
several memberships; this surface lists them and lets the *same session token* move to
another membership. The token stays valid, but ``/me`` must then reflect the new tenant.
"""

import secrets
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.auth.entities import Account, Organization, User, UserOrganization
from app.auth.seed import BOOTSTRAP_ADMIN_USER_ID, seed
from app.db import Base
from app.main import create_app
from app.settings import Settings


@pytest.fixture
async def org_app(tmp_path):
    password = secrets.token_urlsafe(20)
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "orgs.db"}',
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
    return {'Authorization': data['tokenValue']}, data


async def add_second_organization(database, admin_account_id: str, slug: str = 'acme'):
    """Bind the existing account to a second organization through a fresh membership."""
    org_id = uuid4().hex
    async with database.sessions.begin() as db:
        db.add(Organization(id=org_id, name='Acme', slug=slug))
        await db.flush()
        user = User(
            id=uuid4().hex, organization_id=org_id, username='admin', email=None,
            status=1, account_id=admin_account_id, real_name='Acme Admin',
        )
        db.add(user)
        await db.flush()
        db.add(UserOrganization(
            account_id=admin_account_id, organization_id=org_id, user_id=user.id,
            status='ACTIVE', is_default=False,
        ))
    return org_id


async def admin_account_id(database) -> str:
    async with database.sessions() as db:
        user = await db.get(User, BOOTSTRAP_ADMIN_USER_ID)
        assert isinstance(await db.get(Account, user.account_id), Account)
        return user.account_id


async def test_login_creates_the_default_membership(org_app):
    client, _database, password = org_app
    headers, data = await login(client, password)
    response = await client.get('/api/v1/auth/organizations', headers=headers)
    assert response.status_code == 200, response.text
    organizations = response.json()['data']
    assert len(organizations) == 1
    assert organizations[0]['id'] == data['tenantId']
    assert organizations[0]['isCurrent'] is True


async def test_account_lists_every_membership(org_app):
    client, database, password = org_app
    headers, data = await login(client, password)
    account_id = await admin_account_id(database)
    await add_second_organization(database, account_id)

    response = await client.get('/api/v1/auth/organizations', headers=headers)
    organizations = response.json()['data']
    assert len(organizations) == 2
    # The bootstrap organization predates slug support (slug is None); the second one
    # created for this test carries its public handle.
    assert {organization['slug'] for organization in organizations} == {None, 'acme'}
    current = [o for o in organizations if o['isCurrent']]
    assert len(current) == 1 and current[0]['id'] == data['tenantId']
    assert {o['id'] for o in organizations} >= {data['tenantId']}


async def test_switch_moves_the_session_to_another_organization(org_app):
    client, database, password = org_app
    headers, data = await login(client, password)
    account_id = await admin_account_id(database)
    target_org_id = await add_second_organization(database, account_id)

    response = await client.post(
        '/api/v1/auth/switch-organization', headers=headers,
        json={'organizationSlug': 'acme'},
    )
    assert response.status_code == 200, response.text
    assert response.json()['data']['tenantId'] == target_org_id

    # The very same token now reports the new tenant on /me.
    me = await client.get('/api/v1/auth/me', headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()['data']['tenantId'] == target_org_id

    listed = (await client.get('/api/v1/auth/organizations', headers=headers)).json()['data']
    current = [o for o in listed if o['isCurrent']]
    assert len(current) == 1 and current[0]['id'] == target_org_id


async def test_switch_rejects_an_organization_the_account_does_not_belong_to(org_app):
    client, database, password = org_app
    headers, _data = await login(client, password)
    # Create an organization owned by a *different* account: our admin is not a member.
    async with database.sessions.begin() as db:
        db.add(Organization(id=uuid4().hex, name='Other', slug='other-co'))
        other = Account(email='other@example.com', password_hash='x')
        db.add(other)

    response = await client.post(
        '/api/v1/auth/switch-organization', headers=headers,
        json={'organizationSlug': 'other-co'},
    )
    assert response.status_code == 403, response.text
    assert response.json()['code'] == 'AUTH_ORG_NOT_MEMBER'
