"""SaaS Wave 1-G: self-service signup, email verification and invitations."""

import hashlib
import secrets

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.auth.entities import (
    Account,
    AccountTrialGrant,
    EmailVerificationToken,
    Organization,
    OrganizationInvitation,
    Role,
    User,
    UserOrganization,
    UserRole,
    now_ms,
)
from app.auth.ratelimit import RateLimiter
from app.auth.turnstile import TurnstileResult, TurnstileVerifier
from app.db import Base
from app.main import create_app
from app.settings import Settings


class FakeRedis:
    """Minimal Redis stand-in: every key is already over budget."""

    def __init__(self, value=999):
        self.value = value

    async def incr(self, _key):
        return self.value

    async def expire(self, _key, _window):
        return True


class RejectingTurnstile:
    async def verify(self, _token, _ip=None):
        return TurnstileResult(False, 'invalid-input-response')


@pytest.fixture
async def signup_app(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "signup.db"}',
        bootstrap_admin_password=SecretStr(secrets.token_urlsafe(20)),
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with app.state.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, app, app.state.database


def signup_body(**overrides):
    body = {
        'email': 'owner@example.com',
        'password': 'correct horse battery',
        'orgName': 'Acme Inc',
        'slug': 'acme',
    }
    body.update(overrides)
    return body


def mail_token(app, subject_fragment: str = '邮箱') -> str:
    """Pull the raw bearer token out of the last matching LogMailer message."""
    for message in reversed(app.state.mailer.outbox):
        if subject_fragment in message.subject:
            token = message.body.rsplit('token=', 1)[-1].strip()
            return token.split()[0]
    raise AssertionError(f'no mail containing {subject_fragment!r} in outbox')


async def login(client, username, password, organization_slug=None):
    payload = {'username': username, 'password': password}
    if organization_slug:
        payload['organizationSlug'] = organization_slug
    return await client.post('/api/v1/auth/login', json=payload)


async def test_signup_provisions_owner_graph_trial_and_verification_mail(signup_app):
    client, app, database = signup_app

    response = await client.post('/api/v1/auth/signup', json=signup_body())
    assert response.status_code == 200, response.text
    data = response.json()['data']
    assert data['email'] == 'owner@example.com'
    assert data['organizationSlug'] == 'acme'
    assert data['emailVerificationRequired'] is True

    async with database.sessions() as db:
        account = await db.scalar(select(Account))
        organization = await db.scalar(select(Organization).where(Organization.slug == 'acme'))
        user = await db.scalar(select(User).where(User.organization_id == organization.id))
        membership = await db.scalar(select(UserOrganization))
        trial = await db.scalar(select(AccountTrialGrant))
        token = await db.scalar(select(EmailVerificationToken))
        role_count = await db.scalar(select(func.count()).select_from(Role).where(
            Role.organization_id == organization.id,
        ))
        admin_grant = await db.scalar(select(UserRole).join(
            Role, Role.id == UserRole.role_id,
        ).where(Role.code == 'ADMIN'))

    assert account.email == 'owner@example.com'
    assert account.email_verified_at is None
    assert organization.owner_account_id == account.id
    assert organization.trial_ends_at and organization.trial_ends_at > now_ms()
    assert user.account_id == account.id
    assert user.username == 'owner@example.com'
    assert membership.account_id == account.id
    assert membership.user_id == user.id
    assert membership.status == 'ACTIVE'
    assert membership.is_default is True
    assert trial.account_id == account.id
    assert trial.plan_code == 'TRIAL'
    # The owner is usable immediately: roles, menus and the ADMIN grant are cloned per org.
    assert role_count == 4
    assert admin_grant is not None
    assert token.account_id == account.id

    # Verification mail went through the log mailer and only the hash is stored.
    assert len(app.state.mailer.outbox) == 1
    raw_token = mail_token(app)
    assert token.token_hash == hashlib.sha256(raw_token.encode()).hexdigest()

    verified = await client.post('/api/v1/auth/signup/verify', json={'token': raw_token})
    assert verified.status_code == 200
    reused = await client.post('/api/v1/auth/signup/verify', json={'token': raw_token})
    assert reused.status_code == 400
    assert reused.json()['code'] == 'SIGNUP_INVALID_TOKEN'
    async with database.sessions() as db:
        assert (await db.scalar(select(Account))).email_verified_at is not None

    # Slug-scoped login works, and the legacy no-slug login keeps behaving as before.
    scoped = await login(client, 'owner@example.com', 'correct horse battery', 'acme')
    assert scoped.status_code == 200
    assert scoped.json()['data']['tenantId'] == organization.id
    legacy = await login(client, 'owner@example.com', 'correct horse battery')
    assert legacy.status_code == 200
    wrong_slug = await login(client, 'owner@example.com', 'correct horse battery', 'other')
    assert wrong_slug.status_code == 401


async def test_signup_conflicts_leave_no_partial_rows(signup_app):
    client, _app, database = signup_app
    assert (await client.post('/api/v1/auth/signup', json=signup_body())).status_code == 200

    duplicate_slug = await client.post('/api/v1/auth/signup', json=signup_body(
        email='other@example.com',
    ))
    assert duplicate_slug.status_code == 409
    assert duplicate_slug.json()['code'] == 'SIGNUP_SLUG_TAKEN'

    duplicate_email = await client.post('/api/v1/auth/signup', json=signup_body(
        slug='other-org',
    ))
    assert duplicate_email.status_code == 409
    assert duplicate_email.json()['code'] == 'SIGNUP_EMAIL_TAKEN'

    async with database.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Account)) == 1
        assert await db.scalar(select(func.count()).select_from(Organization)) == 1
        assert await db.scalar(select(func.count()).select_from(User)) == 1


async def test_check_slug_reports_availability(signup_app):
    client, _app, _database = signup_app
    free = await client.get('/api/v1/auth/signup/check-slug', params={'slug': 'free-org'})
    assert free.json()['data'] == {'slug': 'free-org', 'available': True}

    await client.post('/api/v1/auth/signup', json=signup_body())
    taken = await client.get('/api/v1/auth/signup/check-slug', params={'slug': 'acme'})
    assert taken.json()['data']['available'] is False
    invalid = await client.get('/api/v1/auth/signup/check-slug', params={'slug': 'A!b'})
    assert invalid.json()['data']['available'] is False


async def test_turnstile_unconfigured_is_dev_permissive_but_rejects_when_configured(
    signup_app, monkeypatch,
):
    client, app, _database = signup_app
    # No secret configured: signup without a token succeeds and the bypass is logged.
    first = await client.post('/api/v1/auth/signup', json=signup_body())
    assert first.status_code == 200

    # A configured verifier that answers from a stub transport.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={'success': True})

    settings = Settings(
        _env_file=None, turnstile_secret=SecretStr('secret'),
        turnstile_verify_url='https://turnstile.test/verify',
        database_url='sqlite+aiosqlite:///:memory:',
    )
    verifier = TurnstileVerifier(settings, transport=httpx.MockTransport(handler))
    assert verifier.configured is True
    assert (await verifier.verify('token')).success is True
    assert (await verifier.verify(None)).success is False

    app.state.turnstile = verifier
    rejected = await client.post('/api/v1/auth/signup', json=signup_body(
        email='second@example.com', slug='second',
    ))
    assert rejected.status_code == 400
    assert rejected.json()['code'] == 'SIGNUP_TURNSTILE_FAILED'

    app.state.turnstile = RejectingTurnstile()
    rejected_with_token = await client.post('/api/v1/auth/signup', json=signup_body(
        email='third@example.com', slug='third', turnstileToken='whatever',
    ))
    assert rejected_with_token.status_code == 400


async def test_signup_rate_limit_returns_429_without_creating_rows(signup_app):
    client, app, database = signup_app
    assert app.state.rate_limiter is not None
    app.state.rate_limiter = RateLimiter(FakeRedis())

    response = await client.post('/api/v1/auth/signup', json=signup_body())
    assert response.status_code == 429
    assert response.json()['code'] == 'SIGNUP_RATE_LIMITED'
    async with database.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Account)) == 0


async def test_disposable_email_domain_is_rejected(signup_app):
    client, app, database = signup_app
    app.state.settings.disposable_email_domains = ('mailinator.com',)

    response = await client.post('/api/v1/auth/signup', json=signup_body(
        email='burner@mailinator.com',
    ))
    assert response.status_code == 400
    assert response.json()['code'] == 'SIGNUP_DISPOSABLE_EMAIL'
    async with database.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Account)) == 0


async def test_login_lockout_uses_failed_attempts_and_locked_until(signup_app):
    client, _app, database = signup_app
    assert (await client.post('/api/v1/auth/signup', json=signup_body())).status_code == 200

    for _ in range(5):
        failed = await login(client, 'owner@example.com', 'wrong password', 'acme')
        assert failed.status_code == 401

    async with database.sessions() as db:
        account = await db.scalar(select(Account))
        assert account.failed_attempts == 5
        assert account.locked_until and account.locked_until > now_ms()

    # Even the correct password is refused while the lock is active.
    locked = await login(client, 'owner@example.com', 'correct horse battery', 'acme')
    assert locked.status_code == 423
    assert locked.json()['code'] == 'AUTH_1002'


async def test_second_trial_grant_blocked_by_unique_constraint(signup_app):
    client, _app, database = signup_app
    assert (await client.post('/api/v1/auth/signup', json=signup_body())).status_code == 200

    async with database.sessions() as db:
        account = await db.scalar(select(Account))
        db.add(AccountTrialGrant(account_id=account.id, plan_code='TRIAL'))
        with pytest.raises(IntegrityError):
            await db.flush()
        await db.rollback()


async def test_invitations_count_toward_seats_and_membership_on_accept(signup_app):
    client, app, database = signup_app
    app.state.settings.seats_per_organization = 2
    assert (await client.post('/api/v1/auth/signup', json=signup_body())).status_code == 200
    login_data = (await login(
        client, 'owner@example.com', 'correct horse battery', 'acme',
    )).json()['data']
    headers = {'Authorization': login_data['tokenValue']}

    created = await client.post('/api/v1/auth/invitations', headers=headers, json={
        'email': 'invitee@example.com', 'roleCode': 'USER',
    })
    assert created.status_code == 200, created.text
    assert created.json()['data']['status'] == 'PENDING'

    # owner(1 active) + 1 pending = 2 seats, so a second invitation no longer fits.
    full = await client.post('/api/v1/auth/invitations', headers=headers, json={
        'email': 'extra@example.com', 'roleCode': 'USER',
    })
    assert full.status_code == 409
    assert full.json()['code'] == 'ORG_SEATS_EXCEEDED'

    invitation_token = mail_token(app, '邀请')
    accepted = await client.post('/api/v1/auth/invitations/accept', json={
        'token': invitation_token, 'password': 'another long password',
    })
    assert accepted.status_code == 200, accepted.text

    async with database.sessions() as db:
        organization = await db.scalar(select(Organization).where(Organization.slug == 'acme'))
        invitation = await db.scalar(select(OrganizationInvitation))
        invitee = await db.scalar(select(Account).where(
            Account.email == 'invitee@example.com',
        ))
        membership = await db.scalar(select(UserOrganization).where(
            UserOrganization.account_id == invitee.id,
        ))
    assert invitation.status == 'ACCEPTED'
    assert invitation.accepted_at is not None
    assert membership.organization_id == organization.id
    assert membership.status == 'ACTIVE'

    # The invitee can now log in with the organization slug and sees the USER role menus.
    invitee_login = await login(client, 'invitee@example.com', 'another long password', 'acme')
    assert invitee_login.status_code == 200
    assert 'USER' in invitee_login.json()['data']['roles']

    # A consumed invitation token cannot be replayed.
    replay = await client.post('/api/v1/auth/invitations/accept', json={
        'token': invitation_token, 'password': 'another long password',
    })
    assert replay.status_code == 400
    assert replay.json()['code'] == 'INVITE_INVALID'


async def test_login_rate_limit_returns_429_without_failed_attempts(signup_app):
    client, app, database = signup_app
    assert (await client.post('/api/v1/auth/signup', json=signup_body())).status_code == 200

    # Every key is already over budget for the login counter.
    app.state.rate_limiter = RateLimiter(FakeRedis())
    limited = await login(client, 'owner@example.com', 'wrong password', 'acme')
    assert limited.status_code == 429
    assert limited.json()['code'] == 'AUTH_RATE_LIMITED'

    # Throttling is not a wrong password: the lockout counters must stay untouched.
    async with database.sessions() as db:
        account = await db.scalar(select(Account))
        assert (account.failed_attempts or 0) == 0
        assert account.locked_until is None


async def test_login_rate_limit_allows_within_budget(signup_app):
    client, app, _database = signup_app
    assert (await client.post('/api/v1/auth/signup', json=signup_body())).status_code == 200
    app.state.rate_limiter = RateLimiter(FakeRedis(1))

    allowed = await login(client, 'owner@example.com', 'correct horse battery', 'acme')
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()['data']['tenantId']


async def test_verification_endpoints_are_rate_limited(signup_app):
    client, app, database = signup_app
    assert (await client.post('/api/v1/auth/signup', json=signup_body())).status_code == 200
    app.state.rate_limiter = RateLimiter(FakeRedis())

    resend = await client.post('/api/v1/auth/signup/resend', json={
        'email': 'owner@example.com',
    })
    assert resend.status_code == 429
    assert resend.json()['code'] == 'SIGNUP_RATE_LIMITED'

    verify = await client.post('/api/v1/auth/signup/verify', json={'token': 'x' * 32})
    assert verify.status_code == 429
    assert verify.json()['code'] == 'SIGNUP_RATE_LIMITED'

    async with database.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Account)) == 1


async def test_login_without_slug_rejects_ambiguous_username(signup_app):
    client, _app, database = signup_app
    assert (await client.post('/api/v1/auth/signup', json=signup_body())).status_code == 200
    second = await client.post('/api/v1/auth/signup', json=signup_body(
        email='other@example.com', slug='other-org',
    ))
    assert second.status_code == 200, second.text

    # Make the second organization's user answer to the same handle.
    async with database.sessions() as db:
        await db.execute(update(User).where(User.email == 'other@example.com').values(
            username='owner@example.com',
        ))
        await db.commit()

    ambiguous = await login(client, 'owner@example.com', 'correct horse battery')
    assert ambiguous.status_code == 409
    assert ambiguous.json()['code'] == 'AUTH_ORG_REQUIRED'

    # Supplying the organization slug resolves the ambiguity.
    resolved = await login(client, 'owner@example.com', 'correct horse battery', 'acme')
    assert resolved.status_code == 200, resolved.text