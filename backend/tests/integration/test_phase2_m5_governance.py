"""M5 / WS8 acceptance: routing, quota, content safety, cost alerts, audit, retention.

No external moderation provider, mail or IM is configured here. Content moderation therefore
fails closed (BLOCK) and no external notification is attempted — both are asserted, not
mocked away. The true concurrent-reservation case needs a real Postgres (SQLite serializes
all writers and cannot reproduce the race); it runs only when
``LANGNEXA_TEST_POSTGRES_URL`` points at a disposable database and is otherwise skipped
with an explicit reason. No acceptance result is fabricated.

Calibration uses the built-in deterministic local score map; a real precision/recall
report requires labelled data and is not produced here.
"""

import asyncio
import json
import os
from decimal import Decimal

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

import app.main  # noqa: F401  loads every ORM module so Base.metadata is complete
from app.api.errors import PlatformError
from app.auth.entities import (
    Department,
    Organization,
    User,
    UserDepartment,
    now_ms,
)
from app.auth.principal import Principal
from app.db import Base, Database
from app.governance.alerts import (
    COST_ALERT_JOB_KIND,
    CostAlertEvaluateJobHandler,
    CostAlertService,
)
from app.governance.audit import SecurityEventService
from app.governance.cleanup import RETENTION_JOB_KIND, RetentionCleanupJobHandler
from app.governance.content import (
    CONTENT_REVIEW_PERMISSION,
    ContentPolicyService,
    ContentSafetyService,
    calibrate,
    effective_action,
)
from app.governance.entities import (
    ContentCheck,
    CostAlertEvent,
    Notification,
    QuotaReservation,
    SecurityEvent,
)
from app.governance.notifications import (
    NOTIFICATION_ADMIN_PERMISSION,
    NotificationService,
)
from app.governance.quota import QuotaService
from app.governance.routing import ModelRouteService
from app.governance.schemas import (
    ContentPolicyInput,
    CostAlertInput,
    ModelRouteInput,
    QuotaInput,
)
from app.jobs.dispatch import JobDispatcher
from app.jobs.entities import Job
from app.models.entities import Model
from app.models.types import Usage
from app.observability.entities import ModelCall
from app.runtime.entities import Run
from app.settings import Settings

ORG = 'org_default'
ORG2 = 'org_other'
PII_TEXT = '联系我 user@example.com'
TOXIC_TEXT = 'I will kill you'
POSTGRES_URL = os.environ.get('LANGNEXA_TEST_POSTGRES_URL')

if POSTGRES_URL and os.name == 'nt':
    # psycopg async refuses Windows' default ProactorEventLoop; the concurrency case
    # needs psycopg's async driver, so switch the policy before pytest builds loops.
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

ADMIN_PERMISSIONS = frozenset({
    'aigc:governance:model-route:manage',
    'aigc:governance:quota:manage',
    'aigc:governance:content-policy:manage',
    'aigc:governance:cost-alert:manage',
    'aigc:governance:security-event',
    CONTENT_REVIEW_PERMISSION,
    NOTIFICATION_ADMIN_PERMISSION,
})

ALICE = Principal(
    kind='USER', subject_id='alice', organization_id=ORG, user_id='alice',
    permissions=ADMIN_PERMISSIONS,
)
BOB = Principal(
    kind='USER', subject_id='bob', organization_id=ORG, user_id='bob',
    permissions=frozenset(),
)
OUTSIDER = Principal(
    kind='USER', subject_id='carol', organization_id=ORG2, user_id='carol',
    permissions=ADMIN_PERMISSIONS,
)


async def _seed(db: Database) -> None:
    async with db.sessions.begin() as session:
        session.add(Organization(id=ORG, name='Default'))
        session.add(Organization(id=ORG2, name='Other'))
        await session.flush()
        for user_id, org_id in (('alice', ORG), ('bob', ORG), ('carol', ORG2)):
            session.add(User(
                id=user_id, organization_id=org_id, username=user_id,
                password_hash='x', status=1,
            ))
        await session.flush()
        session.add(Department(id='dept-1', organization_id=ORG, name='研发'))
        await session.flush()
        session.add(UserDepartment(
            organization_id=ORG, user_id='alice', department_id='dept-1',
            is_primary=True,
        ))
        session.add(UserDepartment(
            organization_id=ORG, user_id='bob', department_id='dept-1',
            is_primary=True,
        ))
        session.add(Model(
            id='chat-a', organization_id=ORG, name='chat-a', type='CHAT',
            provider='OPENAI', model='gpt-a', billing_type='TOKEN',
        ))
        session.add(Model(
            id='chat-b', organization_id=ORG, name='chat-b', type='CHAT',
            provider='OPENAI', model='gpt-b', billing_type='TOKEN',
        ))
        session.add(Model(
            id='chat-unlisted', organization_id=ORG, name='chat-c', type='CHAT',
            provider='OPENAI', model='gpt-c',
        ))
        session.add(Model(
            id='embed-a', organization_id=ORG, name='embed-a', type='EMBEDDINGS',
            provider='OPENAI', model='text-embedding-3',
        ))
        session.add(Model(
            id='other-org-chat', organization_id=ORG2, name='chat-x', type='CHAT',
            provider='OPENAI', model='gpt-x',
        ))
        for index in range(8):
            session.add(Run(
                id=f'run-{index}', organization_id=ORG, principal_id='alice',
                status='SUCCEEDED',
            ))
        await session.flush()


@pytest.fixture
async def database(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "m5gov.db"}',
        encryption_master_key=Fernet.generate_key().decode(),
        content_moderation_url='',
        security_event_retention_seconds=60,
        content_flag_retention_seconds=60,
    )
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await _seed(db)
    yield db, settings
    await db.close()


def _error_code(exc: pytest.ExceptionInfo) -> str:
    return exc.value.code


# -- model routing --------------------------------------------------------------------


async def test_route_uses_explicit_primary_then_fallback(database):
    db, settings = database
    service = ModelRouteService(settings, db)
    async with db.sessions.begin() as session:
        dto = await service.create(session, ALICE, ModelRouteInput(
            scene='AGENT_CHAT', capability='CHAT', primary_model_id='chat-a',
            fallback_model_ids=['chat-b'],
        ))
    assert dto.primary_model_id == 'chat-a'

    async with db.sessions.begin() as session:
        model = await service.resolve(
            session, ALICE, scene='AGENT_CHAT', capability='CHAT',
        )
    assert model.id == 'chat-a'
    # ``chat-unlisted`` is a usable CHAT model but was never named by the route.
    assert model.id != 'chat-unlisted'

    # The primary becomes unavailable: the resolver walks only the named fallback, in
    # order, and still never reaches for an arbitrary default model.
    async with db.sessions.begin() as session:
        primary = await session.get(Model, 'chat-a')
        await session.delete(primary)
    async with db.sessions.begin() as session:
        model = await service.resolve(
            session, ALICE, scene='AGENT_CHAT', capability='CHAT',
        )
    assert model.id == 'chat-b'


async def test_route_rejects_undeclared_capabilities_and_unknown_models(database):
    db, settings = database
    service = ModelRouteService(settings, db)

    async with db.sessions.begin() as session:
        with pytest.raises(PlatformError) as mismatch:
            await service.create(session, ALICE, ModelRouteInput(
                scene='AGENT_CHAT', capability='EMBEDDINGS',
                primary_model_id='chat-a',
            ))
    assert _error_code(mismatch) == 'MODEL_ROUTE_CAPABILITY_MISMATCH'

    async with db.sessions.begin() as session:
        with pytest.raises(PlatformError) as unknown_capability:
            await service.create(session, ALICE, ModelRouteInput(
                scene='AGENT_CHAT', capability='VISION', primary_model_id='chat-a',
            ))
    assert _error_code(unknown_capability) == 'MODEL_ROUTE_CAPABILITY_UNKNOWN'

    async with db.sessions.begin() as session:
        with pytest.raises(PlatformError) as unknown_model:
            await service.create(session, ALICE, ModelRouteInput(
                scene='AGENT_CHAT', capability='CHAT',
                primary_model_id='other-org-chat',
            ))
    assert _error_code(unknown_model) == 'MODEL_ROUTE_MODEL_UNKNOWN'

    async with db.sessions() as session:
        with pytest.raises(PlatformError) as unavailable:
            await service.resolve(session, ALICE, scene='AGENT_CHAT', capability='CHAT')
    assert _error_code(unavailable) == 'MODEL_ROUTE_UNAVAILABLE'


# -- quota reservation / settlement ---------------------------------------------------


async def test_reservation_blocks_over_allocation_and_is_idempotent(database):
    db, settings = database
    service = QuotaService(settings, db)
    async with db.sessions.begin() as session:
        await service.create(session, ALICE, QuotaInput(
            subject_type='PRINCIPAL', subject_id='alice', window_kind='DAY',
            token_limit=100, action='BLOCK',
        ))

    async with db.sessions.begin() as session:
        first = await service.reserve(session, ALICE, run_id='run-0', estimated_tokens=60)
    assert len(first) == 1 and first[0].reserved_tokens == 60

    async with db.sessions.begin() as session:
        with pytest.raises(PlatformError) as exceeded:
            await service.reserve(session, ALICE, run_id='run-1', estimated_tokens=60)
    assert _error_code(exceeded) == 'QUOTA_EXCEEDED'

    # Re-reserving the same run is idempotent: the existing row is returned, not doubled.
    async with db.sessions.begin() as session:
        again = await service.reserve(session, ALICE, run_id='run-0', estimated_tokens=60)
    assert len(again) == 1 and again[0].id == first[0].id

    async with db.sessions() as session:
        rows = list(await session.scalars(select(QuotaReservation).where(
            QuotaReservation.run_id == 'run-0',
        )))
    assert len(rows) == 1


async def test_settlement_is_idempotent_and_unknown_usage_is_not_zero(database):
    db, settings = database
    service = QuotaService(settings, db)
    async with db.sessions.begin() as session:
        await service.create(session, ALICE, QuotaInput(
            subject_type='PRINCIPAL', subject_id='alice', window_kind='DAY',
            token_limit=1000, action='BLOCK',
        ))

    async with db.sessions.begin() as session:
        await service.reserve(session, ALICE, run_id='run-0', estimated_tokens=100)
    usage = Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    async with db.sessions.begin() as session:
        assert await service.settle(
            session, run_id='run-0', usage=usage, amount=Decimal('0.5'),
        ) == 1
    async with db.sessions.begin() as session:
        # A second settle (e.g. retried finalize) must not rewrite or double-charge.
        assert await service.settle(
            session, run_id='run-0', usage=usage, amount=Decimal('0.5'),
        ) == 0
    async with db.sessions() as session:
        row = await session.scalar(select(QuotaReservation).where(
            QuotaReservation.run_id == 'run-0',
        ))
        assert row.status == 'SETTLED' and row.actual_tokens == 15

    # Unknown usage keeps the reservation and is recorded as UNKNOWN, never as 0.
    async with db.sessions.begin() as session:
        await service.reserve(session, ALICE, run_id='run-1', estimated_tokens=200)
    async with db.sessions.begin() as session:
        assert await service.settle(session, run_id='run-1', usage=None, amount=None) == 1
    async with db.sessions() as session:
        row = await session.scalar(select(QuotaReservation).where(
            QuotaReservation.run_id == 'run-1',
        ))
        assert row.status == 'UNKNOWN'
        assert row.unknown_usage is True
        assert row.actual_tokens is None and row.actual_amount is None
        assert row.reserved_tokens == 200  # still held for manual reconciliation
        usage_rows = await service.usage(session, ALICE)
    assert usage_rows[0].unknown is True
    assert usage_rows[0].used_tokens == 215  # 15 actual + 200 still held as reserved


async def test_cost_quota_requires_a_price_snapshot(database):
    db, settings = database
    service = QuotaService(settings, db)
    async with db.sessions.begin() as session:
        await service.create(session, ALICE, QuotaInput(
            subject_type='PRINCIPAL', subject_id='alice', window_kind='DAY',
            cost_limit=2.0, action='BLOCK',
        ))
    async with db.sessions.begin() as session:
        with pytest.raises(PlatformError) as unknown_price:
            await service.reserve(session, ALICE, run_id='run-0', estimated_tokens=100)
    assert _error_code(unknown_price) == 'QUOTA_PRICE_UNKNOWN'

    async with db.sessions.begin() as session:
        reserved = await service.reserve(
            session, ALICE, run_id='run-0', estimated_tokens=1000,
            billing_type='TOKEN', input_price=Decimal('1'),
            output_price=Decimal('2'),
        )
    assert reserved[0].reserved_amount == Decimal('1.000000')

    # Usage is known but the amount could not be priced: keep UNKNOWN, not zero.
    async with db.sessions.begin() as session:
        await service.settle(
            session, run_id='run-0',
            usage=Usage(prompt_tokens=500, completion_tokens=200, total_tokens=700),
            amount=None,
        )
    async with db.sessions() as session:
        row = await session.scalar(select(QuotaReservation).where(
            QuotaReservation.run_id == 'run-0',
        ))
    assert row.status == 'UNKNOWN' and row.actual_tokens == 700
    assert row.reserved_amount is not None  # reservation retained


@pytest.mark.skipif(
    not POSTGRES_URL,
    reason='LANGNEXA_TEST_POSTGRES_URL 未设置：SQLite 单写锁无法复现并发，跳过真实并发用例',
)
async def test_concurrent_reservations_do_not_overspend_postgres():
    settings = Settings(_env_file=None, database_url=POSTGRES_URL)
    db = Database(settings)
    try:
        async with db.engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
            await connection.run_sync(Base.metadata.create_all)
        await _seed(db)
        service = QuotaService(settings, db)
        async with db.sessions.begin() as session:
            await service.create(session, ALICE, QuotaInput(
                subject_type='PRINCIPAL', subject_id='alice', window_kind='DAY',
                token_limit=100, action='BLOCK',
            ))

        async def attempt(run_id: str) -> str:
            async with db.sessions.begin() as session:
                try:
                    await service.reserve(
                        session, ALICE, run_id=run_id, estimated_tokens=60,
                    )
                    return 'reserved'
                except PlatformError as exc:
                    return exc.code

        results = await asyncio.gather(*[
            attempt(f'run-{index}') for index in range(4)
        ])
        assert results.count('reserved') <= 1, results

        async with db.sessions() as session:
            held = await session.scalar(select(
                __import__('sqlalchemy').func.sum(QuotaReservation.reserved_tokens),
            ).where(
                QuotaReservation.status.in_(('RESERVED', 'SETTLED', 'UNKNOWN')),
            ))
        assert int(held or 0) <= 100
        assert results.count('reserved') == 1, results
    finally:
        await db.close()


# -- content safety -------------------------------------------------------------------


async def _policy(db, settings, **overrides) -> None:
    body = dict(
        name='policy', scope='INPUT', category='PII', action='BLOCK', threshold=0.5,
        calibration_id='local-v1',
    )
    body.update(overrides)
    service = ContentPolicyService(settings, db)
    async with db.sessions.begin() as session:
        await service.create(session, ALICE, ContentPolicyInput(**body))


async def test_aggregation_is_block_over_flag_and_records_every_hit(database):
    db, settings = database
    await _policy(db, settings, name='pii-flag', category='PII', action='FLAG')
    await _policy(db, settings, name='toxic-block', category='TOXIC', action='BLOCK')
    safety = ContentSafetyService(settings, db)

    async with db.sessions.begin() as session:
        result = await safety.check(
            session, text=f'{PII_TEXT} {TOXIC_TEXT}', direction='INPUT',
            principal=ALICE, run_id='run-0',
        )
    assert result.decision == 'BLOCK'
    assert result.status == 'BLOCKED'
    assert set(result.categories) == {'PII', 'TOXIC'}
    # A blocked decision never permits a tool/media side effect or visible output.
    assert result.allows_side_effect() is False
    assert result.allows_visible_output() is False

    async with db.sessions() as session:
        checks = list(await session.scalars(select(ContentCheck).where(
            ContentCheck.run_id == 'run-0',
        )))
        events = list(await session.scalars(select(SecurityEvent).where(
            SecurityEvent.run_id == 'run-0',
        )))
    # Both categories are persisted even though one already decided the outcome.
    assert {row.category for row in checks} == {'PII', 'TOXIC'}
    assert {row.status for row in checks} == {'PENDING_REVIEW', 'BLOCKED'}
    assert len(events) == 1
    metadata = json.loads(events[0].metadata_json)
    assert set(metadata['categories']) == {'PII', 'TOXIC'}


async def test_each_call_point_is_evaluated_and_scopes_do_not_leak(database):
    db, settings = database
    safety = ContentSafetyService(settings, db)
    for direction in ('INPUT', 'RETRIEVAL', 'TOOL', 'OUTPUT', 'MEDIA'):
        await _policy(db, settings, name=f'pii-{direction}', scope=direction)

    for direction in ('INPUT', 'RETRIEVAL', 'TOOL', 'OUTPUT', 'MEDIA'):
        async with db.sessions.begin() as session:
            result = await safety.check(
                session, text=PII_TEXT, direction=direction, principal=ALICE,
            )
        assert result.decision == 'BLOCK', direction
        assert result.allows_side_effect() is False

    # A clean text at OUTPUT is allowed through — the check is not bypassed, just clean.
    async with db.sessions.begin() as session:
        clean = await safety.check(
            session, text='今天天气不错', direction='OUTPUT', principal=ALICE,
        )
    assert clean.decision == 'ALLOW'
    assert clean.allows_visible_output() is True


async def test_flag_blocks_output_and_side_effects_until_review(database):
    db, settings = database
    await _policy(db, settings, name='pii-flag', action='FLAG')
    safety = ContentSafetyService(settings, db)

    async with db.sessions.begin() as session:
        result = await safety.check(
            session, text=PII_TEXT, direction='INPUT', principal=ALICE,
            run_id='run-0', message_id='msg-1',
        )
    assert result.decision == 'FLAG'
    assert result.status == 'PENDING_REVIEW'
    assert result.allows_visible_output() is False
    assert result.allows_side_effect() is False

    async with db.sessions() as session:
        row = await session.get(ContentCheck, result.check_ids[0])
        assert row.status == 'PENDING_REVIEW'
        assert row.payload_ciphertext  # encrypted original retained for review only

        # Review queue is a privileged surface: bob has no moderation permission.
        with pytest.raises(PlatformError) as denied:
            await safety.list_reviews(session, BOB)
        assert _error_code(denied) == 'AUTH_403'

        listed = await safety.list_reviews(session, ALICE)
        assert [item.id for item in listed] == [result.check_ids[0]]

        with pytest.raises(PlatformError) as not_reviewer:
            await safety.decide(session, BOB, result.check_ids[0], decision='APPROVE')
        assert _error_code(not_reviewer) == 'AUTH_403'

    async with db.sessions.begin() as session:
        approved = await safety.decide(
            session, ALICE, result.check_ids[0], decision='APPROVE', note='ok',
        )
    assert approved.status == 'APPROVED'
    assert approved.reviewed_by == 'alice'
    async with db.sessions() as session:
        row = await session.get(ContentCheck, result.check_ids[0])
        assert row.payload_ciphertext is None  # ciphertext cleared on decision
        event = await session.scalar(select(SecurityEvent).where(
            SecurityEvent.action == 'content.review.approve',
        ))
    assert event is not None and event.decision == 'APPROVED'

    with pytest.raises(PlatformError) as terminal:
        async with db.sessions.begin() as session:
            await safety.decide(session, ALICE, result.check_ids[0], decision='REJECT')
    assert _error_code(terminal) == 'CONTENT_REVIEW_STATE_INVALID'


async def test_approval_requires_matching_original_hash_and_reject_clears_payload(database):
    db, settings = database
    await _policy(db, settings, name='pii-flag', action='FLAG')
    safety = ContentSafetyService(settings, db)

    async with db.sessions.begin() as session:
        tampered = await safety.check(
            session, text=PII_TEXT, direction='INPUT', principal=ALICE, run_id='run-1',
        )
    async with db.sessions.begin() as session:
        row = await session.get(ContentCheck, tampered.check_ids[0])
        row.content_hash = '0' * 64
    with pytest.raises(PlatformError) as mismatch:
        async with db.sessions.begin() as session:
            await safety.decide(session, ALICE, tampered.check_ids[0], decision='APPROVE')
    assert _error_code(mismatch) == 'CONTENT_HASH_MISMATCH'
    async with db.sessions() as session:
        row = await session.get(ContentCheck, tampered.check_ids[0])
        assert row.status == 'PENDING_REVIEW' and row.payload_ciphertext

    async with db.sessions.begin() as session:
        rejected = await safety.check(
            session, text='联系我 other@example.com', direction='INPUT', principal=ALICE,
        )
    async with db.sessions.begin() as session:
        decided = await safety.decide(
            session, ALICE, rejected.check_ids[0], decision='REJECT',
        )
    assert decided.status == 'REJECTED'
    async with db.sessions() as session:
        row = await session.get(ContentCheck, rejected.check_ids[0])
        assert row.payload_ciphertext is None


async def test_configured_external_moderation_allow_is_recorded(database, monkeypatch):
    db, settings = database
    monkeypatch.setattr(
        settings, 'content_moderation_url', 'https://moderation.test/check',
    )
    safety = ContentSafetyService(settings, db)

    def handler(request):
        assert json.loads(request.content) == {
            'text': 'harmless text', 'direction': 'INPUT',
        }
        return httpx.Response(
            200, json={'decision': 'ALLOW', 'categories': [], 'scores': {}},
        )

    transport = httpx.MockTransport(handler)

    def factory():
        return httpx.AsyncClient(transport=transport)

    safety.client_factory = factory

    async with db.sessions.begin() as session:
        result = await safety.check(
            session, text='harmless text', direction='INPUT', principal=ALICE,
            use_external=True,
        )
    assert result.decision == 'ALLOW'
    assert result.status == 'PASS'
    assert result.allows_side_effect() is True

    async with db.sessions() as session:
        row = await session.scalar(select(ContentCheck).where(
            ContentCheck.provider == 'external',
        ))
    assert row is not None
    # An ALLOW answer may carry no category; the check row still needs a non-null one.
    assert row.category == 'EXTERNAL'
    assert row.action == 'ALLOW'
    assert row.status == 'PASS'


async def test_calibration_guard_and_external_moderation_fail_closed(database):
    # An uncalibrated external score can raise a FLAG, never a BLOCK on its own.
    assert effective_action(
        provider='external', calibration_id='acme-v1', calibrated_score=0.99,
        threshold=0.5, policy_action='BLOCK',
    ) == 'FLAG'
    assert calibrate('acme-v1', 'PII', 0.99) is None
    assert calibrate('local-v1', 'PII', 0.9) == 0.9

    db, settings = database
    safety = ContentSafetyService(settings, db)
    async with db.sessions.begin() as session:
        result = await safety.check(
            session, text='harmless text', direction='INPUT', principal=ALICE,
            use_external=True,
        )
    assert result.decision == 'BLOCK'  # unconfigured provider: fail closed
    assert result.status == 'ERROR'
    assert 'EXTERNAL_UNAVAILABLE' in result.categories
    assert result.allows_side_effect() is False
    async with db.sessions() as session:
        row = await session.scalar(select(ContentCheck).where(
            ContentCheck.provider == 'external',
        ))
    assert row is not None and row.status == 'ERROR'


# -- cost alerts / notifications ------------------------------------------------------


async def _seed_call(db: Database, *, run_id='run-0', amount=Decimal('0.4'),
                     total_tokens=1000, org=ORG) -> None:
    async with db.sessions.begin() as session:
        session.add(ModelCall(
            run_id=run_id, organization_id=org, provider='OPENAI', model='gpt-a',
            prompt_tokens=total_tokens, completion_tokens=0,
            total_tokens=total_tokens, latency_ms=10, status='SUCCESS',
            amount=amount,
        ))


async def test_alert_dedupes_per_window_and_notifies_recipients_in_org(database):
    db, settings = database
    alerts = CostAlertService(settings, db)
    async with db.sessions.begin() as session:
        dto = await alerts.create(session, ALICE, CostAlertInput(
            name='day spend', metric='AMOUNT', threshold=0.1, window_kind='DAY',
            recipient_user_ids=['alice', 'carol'],  # carol is in another organization
        ))
    await _seed_call(db)

    async with db.sessions.begin() as session:
        first = await alerts.evaluate(session, ORG)
    assert first.triggered == 1 and first.notifications == 1
    # Settlement hook and periodic reconciliation both fire: still one event per window.
    async with db.sessions.begin() as session:
        second = await alerts.evaluate(session, ORG)
    assert second.triggered == 0 and second.notifications == 0

    async with db.sessions() as session:
        events = list(await session.scalars(select(CostAlertEvent).where(
            CostAlertEvent.alert_id == dto.id,
        )))
        notes = list(await session.scalars(select(Notification).where(
            Notification.resource_id == dto.id,
        )))
    assert len(events) == 1
    assert len(notes) == 1 and notes[0].recipient_user_id == 'alice'

    notifications = NotificationService(settings, db)
    async with db.sessions() as session:
        mine = await notifications.list_notifications(session, ALICE)
        assert [item.id for item in mine.items] == [notes[0].id]
        bobs = await notifications.list_notifications(session, BOB)
        assert bobs.items == []
        with pytest.raises(PlatformError) as peek:
            await notifications.list_notifications(
                session, BOB, recipient_user_id='alice',
            )
        assert _error_code(peek) == 'AUTH_403'
        with pytest.raises(PlatformError) as mark:
            await notifications.mark_read(session, BOB, notes[0].id)
        assert _error_code(mark) == 'AUTH_403'

    async with db.sessions.begin() as session:
        await notifications.mark_read(session, ALICE, notes[0].id)
    async with db.sessions() as session:
        unread = await notifications.list_notifications(
            session, ALICE, unread_only=True,
        )
        all_items = await notifications.list_notifications(session, ALICE)
    assert unread.items == [] and all_items.items[0].read_at is not None


async def test_alert_does_not_compare_unknown_cost(database):
    db, settings = database
    alerts = CostAlertService(settings, db)
    async with db.sessions.begin() as session:
        await alerts.create(session, ALICE, CostAlertInput(
            name='unknown cost', metric='AMOUNT', threshold=0.1, window_kind='DAY',
            recipient_user_ids=['alice'],
        ))
    await _seed_call(db, amount=None)
    async with db.sessions.begin() as session:
        outcome = await alerts.evaluate(session, ORG)
    assert outcome.triggered == 0
    async with db.sessions() as session:
        assert list(await session.scalars(select(CostAlertEvent))) == []


# -- audit trail ----------------------------------------------------------------------


async def test_security_events_are_redacted_and_queryable_by_request_and_run(database):
    db, settings = database
    audit = SecurityEventService(settings, db)
    async with db.sessions.begin() as session:
        await audit.append(
            session, organization_id=ORG, action='content.check.INPUT',
            decision='BLOCK', actor='alice', run_id='run-0', request_id='req-1',
            metadata={
                'content': 'raw prompt text', 'prompt': 'raw', 'apiKey': 'sk-secret',
                'secret': 'x', 'categories': ['PII'], 'score': 0.9,
            },
        )
    async with db.sessions() as session:
        by_request = await audit.list_events(session, ALICE, request_id='req-1')
        by_run = await audit.list_events(session, ALICE, run_id='run-0')
        other_org = await audit.list_events(session, OUTSIDER, run_id='run-0')
    assert len(by_request) == 1
    assert by_request[0].metadata == {'categories': ['PII'], 'score': 0.9}
    assert 'raw' not in json.dumps(by_request[0].metadata)
    assert len(by_run) == 1
    assert other_org == []


# -- job handlers ---------------------------------------------------------------------


async def _enqueue(db: Database, kind: str, payload: dict) -> str:
    async with db.sessions.begin() as session:
        job = Job(
            organization_id=ORG, kind=kind, status='queued',
            payload=json.dumps(payload, ensure_ascii=False),
            attempt=0, max_attempts=3, available_at=now_ms(),
        )
        session.add(job)
        await session.flush()
        return job.id


def _dispatcher(settings, db) -> JobDispatcher:
    dispatcher = JobDispatcher(settings, db)
    dispatcher.registry.register(
        COST_ALERT_JOB_KIND, CostAlertEvaluateJobHandler(settings, db),
    )
    dispatcher.registry.register(
        RETENTION_JOB_KIND, RetentionCleanupJobHandler(settings, db),
    )
    return dispatcher


async def test_governance_job_kinds_are_registered_and_handle_work(database):
    db, settings = database
    dispatcher = _dispatcher(settings, db)
    assert set(dispatcher.registry.kinds) == {COST_ALERT_JOB_KIND, RETENTION_JOB_KIND}

    alerts = CostAlertService(settings, db)
    async with db.sessions.begin() as session:
        await alerts.create(session, ALICE, CostAlertInput(
            name='job alert', metric='AMOUNT', threshold=0.1, window_kind='DAY',
            recipient_user_ids=['alice'],
        ))
    await _seed_call(db)
    job_id = await _enqueue(db, COST_ALERT_JOB_KIND, {'organizationId': ORG})
    assert await dispatcher.run_job(job_id, 'worker') == 'handled'
    async with db.sessions() as session:
        assert len(list(await session.scalars(select(CostAlertEvent)))) == 1
        job = await session.get(Job, job_id)
        assert job.status == 'succeeded'


async def test_retention_cleanup_purges_expired_and_rejects_stale_reviews(database):
    db, settings = database
    old = now_ms() - 120_000
    async with db.sessions.begin() as session:
        session.add(SecurityEvent(
            organization_id=ORG, action='old', decision='ALLOW', create_time=old,
        ))
        session.add(Notification(
            organization_id=ORG, recipient_user_id='alice', category='COST_ALERT',
            title='old', redacted_body='old', create_time=old, expires_at=old,
        ))
        stale = ContentCheck(
            organization_id=ORG, direction='INPUT', category='PII', provider='local',
            action='FLAG', status='PENDING_REVIEW', content_hash='x',
            payload_ciphertext='cipher', create_time=old,
        )
        fresh = ContentCheck(
            organization_id=ORG, direction='INPUT', category='PII', provider='local',
            action='FLAG', status='PENDING_REVIEW', content_hash='y',
            payload_ciphertext='cipher', create_time=now_ms(),
        )
        session.add_all([stale, fresh])
        await session.flush()
        stale_id, fresh_id = stale.id, fresh.id

    job_id = await _enqueue(db, RETENTION_JOB_KIND, {})
    assert await _dispatcher(settings, db).run_job(job_id, 'worker') == 'handled'

    async with db.sessions() as session:
        assert list(await session.scalars(select(SecurityEvent))) == []
        assert list(await session.scalars(select(Notification))) == []
        stale = await session.get(ContentCheck, stale_id)
        fresh = await session.get(ContentCheck, fresh_id)
    assert stale.status == 'REJECTED' and stale.payload_ciphertext is None
    assert fresh.status == 'PENDING_REVIEW' and fresh.payload_ciphertext == 'cipher'