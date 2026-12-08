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
from sqlalchemy import func, select

import app.tenancy.filter as tenancy_filter
from app.auth import service
from app.auth.entities import (
    Account,
    AccountTrialGrant,
    Organization,
    Role,
    User,
    UserOrganization,
    UserRole,
)
from app.auth.seed import BOOTSTRAP_ADMIN_USER_ID, seed
from app.billing.entities import Plan, Subscription
from app.db import Base
from app.main import create_app
from app.settings import Settings
from app.tenancy.context import tenant_bypass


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
            # The billing catalogue normally comes from migration 0031; the fixture builds
            # tables with metadata.create_all, so insert the two plans these tests use.
            db.add(Plan(id='plan_free', code='FREE', name='FREE', features_json='{}'))
            db.add(Plan(id='plan_trial', code='TRIAL', name='TRIAL', features_json='{}'))
            await db.flush()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, database, password


async def login(client, password, username='admin', organization_slug=None):
    payload = {'username': username, 'password': password}
    if organization_slug:
        payload['organizationSlug'] = organization_slug
    response = await client.post('/api/v1/auth/login', json=payload)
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


async def add_account_with_organization(database, email: str, password: str, slug: str) -> str:
    """Create an account that has never consumed a trial, with one default membership."""
    async with database.sessions.begin() as db:
        account = Account(email=email, password_hash=service.hash_password(password))
        db.add(account)
        await db.flush()
        organization = Organization(
            id=uuid4().hex, name=email, slug=slug, owner_account_id=account.id,
        )
        db.add(organization)
        await db.flush()
        user = User(
            id=uuid4().hex, organization_id=organization.id, username=email, email=email,
            status=1, account_id=account.id,
        )
        db.add(user)
        await db.flush()
        db.add(UserOrganization(
            account_id=account.id, organization_id=organization.id, user_id=user.id,
            status='ACTIVE', is_default=True,
        ))
        account_id = account.id
    return account_id


async def trial_grant_count(database, account_id: str, plan_code: str = 'TRIAL') -> int:
    async with database.sessions() as db:
        return int(await db.scalar(
            select(func.count()).select_from(AccountTrialGrant).where(
                AccountTrialGrant.account_id == account_id,
                AccountTrialGrant.plan_code == plan_code,
            ),
        ))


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


async def test_list_returns_every_membership_under_tenant_enforcement(org_app, monkeypatch):
    """Regression: the ORM tenant filter used to cut the list down to the current org."""
    client, database, password = org_app
    headers, data = await login(client, password)
    account_id = await admin_account_id(database)
    second_org_id = await add_second_organization(database, account_id)

    # Enforcement is off for the fixture's bootstrap writes; turn it on for the read under
    # test so the membership table is actually tenant-filtered without the bypass.
    monkeypatch.setattr(tenancy_filter, 'TENANCY_ENFORCE', True)

    response = await client.get('/api/v1/auth/organizations', headers=headers)
    assert response.status_code == 200, response.text
    organizations = response.json()['data']
    assert len(organizations) == 2
    assert {organization['id'] for organization in organizations} == {
        data['tenantId'], second_org_id,
    }
    current = [o for o in organizations if o['isCurrent']]
    assert len(current) == 1 and current[0]['id'] == data['tenantId']


async def test_list_returns_empty_for_an_account_without_memberships(org_app, monkeypatch):
    """The bypass must still be bounded by the authenticated account id."""
    _client, database, _password = org_app
    async with database.sessions.begin() as db:
        account = Account(email='no-memberships@example.com', password_hash='x')
        db.add(account)
        await db.flush()
        account_id = account.id

    monkeypatch.setattr(tenancy_filter, 'TENANCY_ENFORCE', True)
    async with database.sessions() as db:
        listed = await service.list_organizations(db, account_id, 'org_default')
    assert listed == []


async def test_list_still_returns_every_membership_after_switching(org_app, monkeypatch):
    client, database, password = org_app
    headers, _data = await login(client, password)
    account_id = await admin_account_id(database)
    second_org_id = await add_second_organization(database, account_id)
    switched = await client.post(
        '/api/v1/auth/switch-organization', headers=headers,
        json={'organizationSlug': 'acme'},
    )
    assert switched.status_code == 200, switched.text

    monkeypatch.setattr(tenancy_filter, 'TENANCY_ENFORCE', True)
    response = await client.get('/api/v1/auth/organizations', headers=headers)
    assert response.status_code == 200, response.text
    organizations = response.json()['data']
    assert len(organizations) == 2
    current = [o for o in organizations if o['isCurrent']]
    assert len(current) == 1 and current[0]['id'] == second_org_id


async def test_create_organization_returns_owner_and_is_listed(org_app, monkeypatch):
    client, database, password = org_app
    headers, _data = await login(client, password)
    account_id = await admin_account_id(database)

    # Run the whole create path under production-shaped enforcement. The explicit
    # tenant_bypass inside provisioning is what keeps the tenant-table writes legal.
    monkeypatch.setattr(tenancy_filter, 'TENANCY_ENFORCE', True)

    response = await client.post(
        '/api/v1/organizations', headers=headers,
        json={'name': '  New Co  ', 'slug': 'new-co'},
    )
    assert response.status_code == 200, response.text
    created = response.json()['data']
    assert created['name'] == 'New Co'
    assert created['slug'] == 'new-co'

    with tenant_bypass('test: verify the created organization graph'):
        async with database.sessions() as db:
            organization = await db.get(Organization, created['id'])
            assert organization.owner_account_id == account_id
            owner = await db.scalar(select(User).where(
                User.organization_id == created['id'], User.account_id == account_id,
            ))
            assert owner is not None
            membership = await db.scalar(select(UserOrganization).where(
                UserOrganization.organization_id == created['id'],
                UserOrganization.account_id == account_id,
            ))
            assert membership.status == 'ACTIVE'
            assert membership.is_default is False
            role_code = await db.scalar(
                select(Role.code)
                .join(UserRole, UserRole.role_id == Role.id)
                .where(
                    UserRole.organization_id == created['id'],
                    UserRole.user_id == owner.id,
                ),
            )
    assert role_code == 'ADMIN'

    listed = await client.get('/api/v1/auth/organizations', headers=headers)
    assert listed.status_code == 200, listed.text
    assert created['id'] in {o['id'] for o in listed.json()['data']}


async def test_create_organization_rejects_taken_slug(org_app):
    client, _database, password = org_app
    headers, _data = await login(client, password)
    first = await client.post(
        '/api/v1/organizations', headers=headers, json={'name': 'Taken', 'slug': 'taken-co'},
    )
    assert first.status_code == 200, first.text

    response = await client.post(
        '/api/v1/organizations', headers=headers, json={'name': 'Taken too', 'slug': 'taken-co'},
    )
    assert response.status_code == 409, response.text
    assert response.json()['code'] == 'SIGNUP_SLUG_TAKEN'


async def test_create_organization_requires_authentication(org_app):
    client, _database, _password = org_app
    response = await client.post(
        '/api/v1/organizations', json={'name': 'Anonymous', 'slug': 'anon-co'},
    )
    assert response.status_code == 401, response.text
    assert response.json()['code'] == 'AUTH_401'


async def test_create_organization_rejects_uppercase_slug_like_signup(org_app):
    client, _database, password = org_app
    headers, _data = await login(client, password)
    response = await client.post(
        '/api/v1/organizations', headers=headers,
        json={'name': 'Upper', 'slug': 'Upper-Co'},
    )
    assert response.status_code == 400, response.text
    assert response.json()['code'] == 'COMMON_400'

    # Signup applies the same ``Slug`` type, so the rejection must match there too.
    signup = await client.post('/api/v1/auth/signup', json={
        'email': 'upper@example.com', 'password': 'a-long-enough-password',
        'orgName': 'Upper', 'slug': 'Upper-Co',
    })
    assert signup.status_code == 400, signup.text
    assert signup.json()['code'] == 'COMMON_400'


async def test_consumed_trial_account_does_not_get_a_second_trial(org_app):
    """A normally registered account already owns the one-time grant."""
    client, database, _password = org_app
    password = 'correct horse battery'
    signup = await client.post('/api/v1/auth/signup', json={
        'email': 'trial-owner@example.com', 'password': password,
        'orgName': 'Trial Co', 'slug': 'trial-co',
    })
    assert signup.status_code == 200, signup.text
    headers, _data = await login(
        client, password, username='trial-owner@example.com',
        organization_slug='trial-co',
    )
    async with database.sessions() as db:
        account = await db.scalar(select(Account).where(
            Account.email == 'trial-owner@example.com',
        ))
        account_id = account.id
    assert await trial_grant_count(database, account_id) == 1

    response = await client.post(
        '/api/v1/organizations', headers=headers,
        json={'name': 'Second Co', 'slug': 'second-co'},
    )
    assert response.status_code == 200, response.text
    created = response.json()['data']

    assert await trial_grant_count(database, account_id) == 1
    async with database.sessions() as db:
        subscription = await db.scalar(select(Subscription).where(
            Subscription.organization_id == created['id'],
        ))
    assert subscription is not None
    assert subscription.status == 'ACTIVE'
    assert subscription.plan_id == 'plan_free'


async def test_first_organization_of_an_unconsumed_account_gets_the_trial(org_app):
    """An account that never received a grant gets exactly one TRIALING subscription."""
    client, database, _password = org_app
    password = 'another long password'
    account_id = await add_account_with_organization(
        database, 'fresh-owner@example.com', password, 'fresh-co',
    )
    headers, _data = await login(
        client, password, username='fresh-owner@example.com',
        organization_slug='fresh-co',
    )

    response = await client.post(
        '/api/v1/organizations', headers=headers,
        json={'name': 'Fresh Two', 'slug': 'fresh-two'},
    )
    assert response.status_code == 200, response.text
    created = response.json()['data']

    assert await trial_grant_count(database, account_id) == 1
    async with database.sessions() as db:
        organization = await db.get(Organization, created['id'])
        subscription = await db.scalar(select(Subscription).where(
            Subscription.organization_id == created['id'],
        ))
    assert organization.trial_ends_at and organization.trial_ends_at > 0
    assert subscription is not None
    assert subscription.plan_id == 'plan_trial'
    assert subscription.status == 'TRIALING'


async def test_two_created_organizations_share_at_most_one_trial(org_app):
    """The second organization of the same account starts on FREE, not another trial."""
    client, database, _password = org_app
    password = 'long enough password'
    account_id = await add_account_with_organization(
        database, 'twice-owner@example.com', password, 'twice-co',
    )
    headers, _data = await login(
        client, password, username='twice-owner@example.com',
        organization_slug='twice-co',
    )

    first = await client.post(
        '/api/v1/organizations', headers=headers,
        json={'name': 'Twice One', 'slug': 'twice-one'},
    )
    assert first.status_code == 200, first.text
    second = await client.post(
        '/api/v1/organizations', headers=headers,
        json={'name': 'Twice Two', 'slug': 'twice-two'},
    )
    assert second.status_code == 200, second.text
    first_id = first.json()['data']['id']
    second_id = second.json()['data']['id']

    assert await trial_grant_count(database, account_id) == 1
    async with database.sessions() as db:
        subscriptions = list(await db.scalars(select(Subscription).where(
            Subscription.organization_id.in_([first_id, second_id]),
        )))
    by_organization = {row.organization_id: row for row in subscriptions}
    assert by_organization[first_id].status == 'TRIALING'
    assert by_organization[first_id].plan_id == 'plan_trial'
    assert by_organization[second_id].status == 'ACTIVE'
    assert by_organization[second_id].plan_id == 'plan_free'
    assert sum(row.status == 'TRIALING' for row in subscriptions) == 1
