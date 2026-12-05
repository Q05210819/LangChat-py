"""SaaS Wave 4 acceptance matrix: billing lifecycle, webhook, reconciliation, SUSPENDED.

Everything runs over a real SQLite database. The payment provider is the deterministic
``FakeBillingProvider`` (local HMAC, no network); no real Stripe/Paddle credential is
involved, and the unconfigured path is asserted to fail closed.

Covered:

* (1) provider abstraction + deterministic fake, fail-closed when unconfigured, and the
  idempotent manual grant;
* (2) a replayed webhook (same ``external_event_id``) applies exactly once;
* (3) local invoices reconcile to the metered ledger (and a forged invoice is detected);
* (4) repeated ticks neither double-transition nor double-notify;
* (5) SUSPENDED can read its subscription but cannot spend (the runtime gate is 402);
* (6) the legacy/default organization is never advanced by the tick;
* (7) TRIALING → ACTIVE → PAST_DUE → SUSPENDED → CANCELED with an injected clock.
"""

import hashlib
import hmac
import json
import secrets
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

import app.main  # noqa: F401  (register every ORM model before create_all)
from app.api.errors import PlatformError
from app.auth.entities import Organization
from app.auth.seed import seed
from app.billing import entitlements
from app.billing.entities import (
    BILLING_EVENT_LIFECYCLE,
    BILLING_EVENT_PLAN_CHANGED,
    BillingEvent,
    Invoice,
    Payment,
    Plan,
    PlanQuota,
    Subscription,
    UsageCounter,
    UsageEvent,
)
from app.billing.lifecycle import run_billing_tick
from app.billing.manual import grant_plan
from app.billing.providers import (
    FakeBillingProvider,
    UnconfiguredBillingProvider,
)
from app.billing.reconcile_billing import reconcile_billing
from app.db import Base, Database
from app.main import create_app
from app.settings import Settings

DAY = 86_400_000
BASE = 1_700_000_000_000


def _settings(tmp_path, name: str, **overrides) -> Settings:
    return Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / name}',
        billing_period_days=30,
        billing_grace_days=7,
        billing_suspend_after_days=0,
        billing_cancel_after_days=30,
        billing_tick_seconds=1,
        **overrides,
    )


def _quota(plan_id, metric, limit, window='MONTH'):
    return PlanQuota(
        plan_id=plan_id, metric=metric, limit_value=limit,
        window_kind=window, overage_policy='HARD_BLOCK',
    )


def _seed_plans(session):
    session.add(Plan(id='plan_free', code='FREE', name='Free', price=0))
    session.add(Plan(id='plan_pro', code='PRO', name='Pro', price=100, currency='CNY'))
    session.add(Plan(id='plan_legacy', code='LEGACY', name='Legacy', price=0))
    session.add_all([
        _quota('plan_free', 'run', 5),
        _quota('plan_free', 'knowledge_base', 2),
        _quota('plan_pro', 'run', 1000),
        _quota('plan_pro', 'knowledge_base', 50),
    ])


async def _make_database(tmp_path, name='lifecycle.db', **overrides):
    settings = _settings(tmp_path, name, **overrides)
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.sessions.begin() as session:
        _seed_plans(session)
    return db, settings


async def _subscription(db, org_id):
    async with db.sessions() as session:
        return await session.scalar(
            select(Subscription).where(Subscription.organization_id == org_id),
        )


async def _lifecycle_events(db, org_id):
    async with db.sessions() as session:
        return list(await session.scalars(
            select(BillingEvent).where(
                BillingEvent.organization_id == org_id,
                BillingEvent.event_type == BILLING_EVENT_LIFECYCLE,
            ),
        ))


# --- (1) provider + manual grant --------------------------------------------


def test_fake_provider_is_deterministic_and_unconfigured_fails_closed():
    provider = FakeBillingProvider(SecretStr('shared-secret'), currency='CNY')
    first = provider.create_checkout('org_x', 'PRO', period_days=30)
    second = provider.create_checkout('org_x', 'PRO', period_days=30)
    assert first == second
    assert first['externalRef'].startswith('fake_')

    body = json.dumps({'external_event_id': 'e1', 'event_type': 'invoice.paid',
                       'organization_id': 'org_x'}).encode()
    signature = provider.signature(body)
    assert provider.verify_webhook(body, signature)['external_event_id'] == 'e1'
    with pytest.raises(PlatformError) as missing:
        provider.verify_webhook(body, None)
    assert missing.value.http_status == 401

    with pytest.raises(PlatformError) as unconfigured:
        UnconfiguredBillingProvider().create_checkout('org_x', 'PRO', period_days=30)
    assert unconfigured.value.code == 'BILLING_PROVIDER_UNCONFIGURED'
    assert unconfigured.value.http_status == 503


async def test_manual_grant_is_idempotent_and_mirrors_plan(tmp_path):
    db, _settings_ = await _make_database(tmp_path)
    try:
        async with db.sessions.begin() as session:
            session.add(Organization(id='org_acme', name='Acme'))
        async with db.sessions.begin() as session:
            sub = await grant_plan(session, 'org_acme', 'PRO', now=BASE)
            assert sub.status == 'ACTIVE'
        async with db.sessions.begin() as session:
            await grant_plan(session, 'org_acme', 'PRO', now=BASE)  # same instant → replay
        async with db.sessions() as session:
            organization = await session.get(Organization, 'org_acme')
            events = list(await session.scalars(select(BillingEvent).where(
                BillingEvent.organization_id == 'org_acme',
                BillingEvent.event_type == BILLING_EVENT_PLAN_CHANGED,
            )))
        assert organization.plan_id == 'plan_pro'
        assert len(events) == 1  # the replay wrote nothing new
    finally:
        await db.close()


# --- (2)(3) webhook replay + invoice reconciliation --------------------------


@pytest.fixture
async def webhook_app(tmp_path):
    secret = 'whsec-test'
    password = secrets.token_urlsafe(20)
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "webhook.db"}',
        bootstrap_admin_password=SecretStr(password),
        billing_provider='fake',
        billing_webhook_secret=SecretStr(secret),
        billing_period_days=30,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            await _seed_plans_async(db)
            db.add(Subscription(
                organization_id='org_default', plan_id='plan_pro', status='TRIALING',
                current_period_start=BASE,
                current_period_end=BASE + 30 * DAY,
                trial_ends_at=BASE + 30 * DAY,
            ))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, database, secret
    await app.state.database.close()


async def _seed_plans_async(db):
    _seed_plans(db)


def _sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


async def test_webhook_replay_applies_once(webhook_app):
    client, database, secret = webhook_app
    body = json.dumps({
        'external_event_id': 'evt_100',
        'event_type': 'invoice.paid',
        'organization_id': 'org_default',
        'plan_code': 'PRO',
        'amount': '100.00',
        'period_start': BASE + 30 * DAY,
        'period_end': BASE + 60 * DAY,
    }).encode()
    headers = {'X-Billing-Signature': _sign(secret, body)}

    first = await client.post('/api/v1/billing/webhook', content=body, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()['data']['status'] == 'invoice_paid'

    second = await client.post('/api/v1/billing/webhook', content=body, headers=headers)
    assert second.status_code == 200, second.text
    assert second.json()['data']['status'] == 'duplicate'

    async with database.sessions() as db:
        sub = await db.scalar(
            select(Subscription).where(Subscription.organization_id == 'org_default'),
        )
        invoices = list(await db.scalars(select(Invoice)))
        payments = list(await db.scalars(select(Payment)))
    assert sub.status == 'ACTIVE'
    assert len(invoices) == 1 and len(payments) == 1


async def test_webhook_rejects_bad_signature(webhook_app):
    client, _database, _secret = webhook_app
    body = json.dumps({
        'external_event_id': 'evt_bad', 'event_type': 'invoice.paid',
        'organization_id': 'org_default',
    }).encode()
    response = await client.post(
        '/api/v1/billing/webhook', content=body,
        headers={'X-Billing-Signature': 'deadbeef'},
    )
    assert response.status_code == 401


async def test_invoice_reconciles_to_metering(tmp_path):
    db, _s = await _make_database(tmp_path, name='recon.db')
    try:
        window_start, window_end = entitlements.window_bounds('MONTH', BASE)
        async with db.sessions.begin() as session:
            session.add(Organization(id='org_acme', name='Acme'))
            session.add(UsageEvent(
                organization_id='org_acme', metric='token', quantity=1000,
                amount=Decimal('12.500000'), source='runtime', idempotency_key='u1',
                create_time=BASE + 10,
            ))
            # The single writer folds every event into exactly one counter bucket.
            session.add(UsageCounter(
                organization_id='org_acme', metric='token',
                window_start=window_start, window_end=window_end,
                used=1000, cost_used=Decimal('12.500000'),
            ))
            session.add(Invoice(
                organization_id='org_acme', period_start=BASE, period_end=BASE + DAY,
                amount=Decimal('12.500000'), currency='CNY', status='OPEN', create_time=BASE,
            ))
        result = await reconcile_billing(db)
        assert result['consistent'] is True
        assert result['invoices'][0]['matches'] is True

        # Corrupt the invoice and confirm the reconciliation catches it.
        async with db.sessions.begin() as session:
            invoice = await session.scalar(select(Invoice))
            invoice.amount = Decimal('99.000000')
        result = await reconcile_billing(db)
        assert result['consistent'] is False
        assert result['invoices'][0]['matches'] is False
    finally:
        await db.close()


# --- (4) repeated ticks are idempotent --------------------------------------


async def test_repeated_ticks_do_not_double_apply(tmp_path):
    db, settings = await _make_database(tmp_path, name='repeat.db')
    try:
        async with db.sessions.begin() as session:
            session.add(Organization(id='org_acme', name='Acme'))
            session.add(Subscription(
                organization_id='org_acme', plan_id='plan_pro', status='ACTIVE',
                current_period_start=BASE, current_period_end=BASE + 30 * DAY,
            ))
        first = await run_billing_tick(db, BASE + 30 * DAY, settings=settings)
        assert first['elected'] is True
        second = await run_billing_tick(db, BASE + 30 * DAY + 5_000, settings=settings)
        assert second['elected'] is True
        sub = await _subscription(db, 'org_acme')
        events = await _lifecycle_events(db, 'org_acme')
        assert sub.status == 'PAST_DUE'
        assert len([e for e in events if '->PAST_DUE' in e.external_event_id]) == 1
        # A third run inside the same deadline window changes nothing either.
        await run_billing_tick(db, BASE + 30 * DAY + 10_000, settings=settings)
        assert len(await _lifecycle_events(db, 'org_acme')) == len(events)
    finally:
        await db.close()


async def test_tick_watermark_skips_when_not_due(tmp_path):
    db, settings = await _make_database(tmp_path, name='watermark.db')
    try:
        async with db.sessions.begin() as session:
            session.add(Organization(id='org_acme', name='Acme'))
            session.add(Subscription(
                organization_id='org_acme', plan_id='plan_pro', status='ACTIVE',
                current_period_start=BASE, current_period_end=BASE + 30 * DAY,
            ))
        first = await run_billing_tick(db, BASE, settings=settings)
        assert first['elected'] is True
        # Only 100 ms later: below billing_tick_seconds (1s) → another runner owns it.
        again = await run_billing_tick(db, BASE + 100, settings=settings)
        assert again['elected'] is False
        assert again['skipped'] == 'not_due'
    finally:
        await db.close()


# --- (5) SUSPENDED can read but not spend -----------------------------------


async def test_suspended_reads_but_cannot_spend(tmp_path):
    db, _s = await _make_database(tmp_path, name='suspend.db')
    try:
        async with db.sessions.begin() as session:
            session.add(Organization(id='org_acme', name='Acme', status='SUSPENDED'))
            session.add(Subscription(
                organization_id='org_acme', plan_id='plan_pro', status='SUSPENDED',
                current_period_start=BASE, current_period_end=BASE + 30 * DAY,
            ))
        # Reads work: the plan resolves to the *real* paid plan, never a FREE fallback.
        async with db.sessions() as session:
            plan = await entitlements.resolve_plan(session, 'org_acme')
            assert plan.code == 'PRO'
        # Spending is refused at the gate the runtime spends through
        # (``app/runtime/service.py`` calls ``entitlements.status_gate``).
        async with db.sessions() as session:
            with pytest.raises(PlatformError) as blocked:
                await entitlements.status_gate(session, 'org_acme')
        assert blocked.value.code == 'SUBSCRIPTION_INACTIVE'
        assert blocked.value.http_status == 402
    finally:
        await db.close()


# --- (6) legacy organization is skipped -------------------------------------


async def test_legacy_organization_is_never_advanced(tmp_path):
    db, settings = await _make_database(tmp_path, name='legacy.db')
    try:
        async with db.sessions.begin() as session:
            session.add(Organization(id='org_default', name='Default'))
            session.add(Organization(id='org_old', name='Old'))
            session.add(Subscription(
                organization_id='org_default', plan_id='plan_pro', status='ACTIVE',
                current_period_start=0, current_period_end=1,
            ))
            session.add(Subscription(
                organization_id='org_old', plan_id='plan_legacy', status='ACTIVE',
                current_period_start=0, current_period_end=1,
            ))
        stats = await run_billing_tick(db, BASE, settings=settings)
        assert stats['legacySkipped'] >= 2
        # Neither legacy subscription moved, and neither produced a transition event.
        assert (await _subscription(db, 'org_default')).status == 'ACTIVE'
        assert (await _subscription(db, 'org_old')).status == 'ACTIVE'
        assert await _lifecycle_events(db, 'org_default') == []
        assert await _lifecycle_events(db, 'org_old') == []
    finally:
        await db.close()


# --- (7) full lifecycle state machine ---------------------------------------


async def test_full_lifecycle_state_machine(tmp_path):
    db, settings = await _make_database(tmp_path, name='machine.db')
    try:
        async with db.sessions.begin() as session:
            session.add(Organization(id='org_acme', name='Acme'))
            session.add(Subscription(
                organization_id='org_acme', plan_id='plan_pro', status='TRIALING',
                current_period_start=BASE, current_period_end=BASE + 30 * DAY,
                trial_ends_at=BASE + 30 * DAY,
            ))
            # A successful payment within the trial means the trial converts, not lapses.
            session.add(Payment(
                organization_id='org_acme', amount=Decimal('100'), currency='CNY',
                status='SUCCEEDED', provider='fake', external_ref='pay_trial',
                paid_at=BASE + 1, create_time=BASE + 1,
            ))

        # TRIALING → ACTIVE at the trial end (paid), period advanced by 30 days.
        await run_billing_tick(db, BASE + 30 * DAY, settings=settings)
        sub = await _subscription(db, 'org_acme')
        assert sub.status == 'ACTIVE'
        assert sub.current_period_start == BASE + 30 * DAY
        assert sub.current_period_end == BASE + 60 * DAY

        # ACTIVE → PAST_DUE once the paid period lapses unpaid.
        await run_billing_tick(db, BASE + 60 * DAY, settings=settings)
        assert (await _subscription(db, 'org_acme')).status == 'PAST_DUE'

        # PAST_DUE → SUSPENDED after grace (billing_grace_days=7).
        await run_billing_tick(db, BASE + 60 * DAY + 7 * DAY + 1, settings=settings)
        sub = await _subscription(db, 'org_acme')
        assert sub.status == 'SUSPENDED'
        async with db.sessions() as session:
            organization = await session.get(Organization, 'org_acme')
        assert organization.status == 'SUSPENDED'
        assert organization.suspended_at is not None

        # SUSPENDED → CANCELED after billing_cancel_after_days (30).
        cancel_deadline = organization.suspended_at + 30 * DAY
        await run_billing_tick(db, cancel_deadline + 1, settings=settings)
        assert (await _subscription(db, 'org_acme')).status == 'CANCELED'

        # CANCELED is terminal: further ticks do nothing.
        before = len(await _lifecycle_events(db, 'org_acme'))
        await run_billing_tick(db, cancel_deadline + 60 * DAY, settings=settings)
        assert (await _subscription(db, 'org_acme')).status == 'CANCELED'
        assert len(await _lifecycle_events(db, 'org_acme')) == before
    finally:
        await db.close()


async def test_trial_without_payment_goes_past_due(tmp_path):
    db, settings = await _make_database(tmp_path, name='trial.db')
    try:
        async with db.sessions.begin() as session:
            session.add(Organization(id='org_acme', name='Acme'))
            session.add(Subscription(
                organization_id='org_acme', plan_id='plan_pro', status='TRIALING',
                current_period_start=BASE, current_period_end=BASE + 14 * DAY,
                trial_ends_at=BASE + 14 * DAY,
            ))
        await run_billing_tick(db, BASE + 14 * DAY, settings=settings)
        assert (await _subscription(db, 'org_acme')).status == 'PAST_DUE'
    finally:
        await db.close()


# --- (D) read APIs: envelope + SUSPENDED readable ---------------------------


@pytest.fixture
async def read_app(tmp_path):
    password = secrets.token_urlsafe(20)
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "read.db"}',
        bootstrap_admin_password=SecretStr(password),
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            _seed_plans(db)
            await db.flush()
            db.add(Subscription(
                organization_id='org_default', plan_id='plan_pro', status='SUSPENDED',
                current_period_start=BASE, current_period_end=BASE + 30 * DAY,
            ))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, password
    await app.state.database.close()


async def _login(client, password):
    response = await client.post('/api/v1/auth/login', json={
        'username': 'admin', 'password': password,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def test_subscription_endpoint_is_readable_when_suspended(read_app):
    client, password = read_app
    headers = await _login(client, password)
    response = await client.get('/api/v1/billing/subscription', headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()['data']
    assert data['plan']['code'] == 'PRO'
    assert data['status'] == 'SUSPENDED'
    assert data['currentPeriodStart'] == BASE
    assert data['cancelAtPeriodEnd'] is False
    # provider reference is redacted, never echoed whole.
    assert data['externalRef'] is None or data['externalRef'].startswith('****')


async def test_usage_endpoint_lists_plan_quotas(read_app):
    client, password = read_app
    headers = await _login(client, password)
    response = await client.get('/api/v1/billing/usage', headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()['data']
    metrics = {item['metric'] for item in data['items']}
    assert {'run', 'knowledge_base'} <= metrics
    run_item = next(item for item in data['items'] if item['metric'] == 'run')
    assert run_item['limit'] == 1000
    assert run_item['window'] == 'MONTH'