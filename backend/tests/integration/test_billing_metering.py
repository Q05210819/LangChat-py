"""SaaS Wave 3 acceptance matrix: single-egress metering, enforcement, reconciliation.

These tests exercise the real billing code over a real (SQLite) database. Only the
provider upstream is faked: a scripted model adapter and a media adapter, exactly the
objects :func:`instrument_adapter` wraps in production. No Redis or real provider
credential is involved; the distributed lease path is driven through
``MemoryLeaseStore``, which implements the same ``LeaseStore`` protocol as the Redis one.

What is pinned here:

* a wrapped adapter is the one egress: a stream/embed call writes ``model_call`` plus
  (when the provider reported it) ``token`` to the ledger and the counter;
* a replayed idempotency key never double-counts;
* a ``HARD_BLOCK`` quota records the overage and *then* refuses, so billing can see it;
* reserve -> actual usage -> release nets to the real consumption and the ledger sum
  still equals the counter (the one-writer invariant);
* a canceled subscription is gated and falls back to the FREE plan;
* two app instances sharing one lease store enforce the same run/job concurrency bound;
* a metering outage retries once and then surfaces ``METERING_FAILED`` (500);
* the startup guard passes on this tree and still detects a raw adapter call.
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import select

# Import the application package so every ORM model (and the foreign keys the metered
# observability rows point at) is registered in the shared metadata before create_all.
import app.main  # noqa: F401
from app.api.errors import PlatformError
from app.auth.entities import Organization, User
from app.billing import entitlements, metering
from app.billing.adapters import (
    InstrumentedModelAdapter,
    instrument_adapter,
    instrument_media_adapter,
)
from app.billing.entities import (
    METRIC_JOB_CONCURRENCY,
    METRIC_MODEL_CALL,
    METRIC_SEAT,
    METRIC_TOKEN,
    OVERAGE_HARD_BLOCK,
    SOURCE_RUNTIME,
    SUB_STATUS_ACTIVE,
    SUB_STATUS_CANCELED,
    WINDOW_TOTAL,
    Plan,
    PlanQuota,
    Subscription,
    UsageCounter,
    UsageEvent,
)
from app.billing.limiter import (
    MemoryLeaseStore,
    admission_slot,
    configure_lease_store,
    job_admission_slot,
    reset_lease_store,
)
from app.db import Base, Database
from app.models.types import EmbeddingBatch, ModelChunk, ModelRequest, Usage
from app.settings import Settings

ORG = 'org_default'

# The FREE plan used by these tests: every quota is HARD_BLOCK over TOTAL so a single
# small limit is enough to observe enforcement and reconciliation.
_QUOTAS = {
    METRIC_TOKEN: 100,
    METRIC_MODEL_CALL: 50,
    METRIC_SEAT: 3,
    METRIC_JOB_CONCURRENCY: 1,
    'run': 5,
    'run_concurrency': 2,
    'storage_byte': 1000,
    'vector_byte': 10_000,
    'knowledge_base': 2,
}


def _seed_catalogue(session) -> None:
    session.add(Organization(id=ORG, name='Default'))
    session.add(User(
        id='alice', organization_id=ORG, username='alice',
        password_hash='x', status=1,
    ))
    session.add(Plan(
        id='plan_free', code='FREE', name='Free',
        included_seats=3, included_tokens=100, included_storage_bytes=1000,
        included_vector_bytes=10_000, included_knowledge_bases=2,
        features_json='{"workflows": false, "knowledge": true}',
    ))
    for metric, limit in _QUOTAS.items():
        session.add(PlanQuota(
            plan_id='plan_free', metric=metric, limit_value=limit,
            window_kind=WINDOW_TOTAL, overage_policy=OVERAGE_HARD_BLOCK,
        ))
    session.add(Subscription(
        organization_id=ORG, plan_id='plan_free', status=SUB_STATUS_ACTIVE,
        current_period_start=0, current_period_end=1,
    ))


@pytest.fixture
async def database(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "billing.db"}',
        max_attempts=3,
    )
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.sessions.begin() as session:
        _seed_catalogue(session)
    yield db, settings
    await db.close()


@pytest.fixture
async def billing(database):
    """A database with the plan catalogue and the process-wide metering installed."""
    db, settings = database
    metering.configure_metering(settings, db)
    try:
        yield db, settings
    finally:
        metering.reset_metering()


@pytest.fixture
async def leases():
    """A process-wide lease store, so admission behaves as if two instances share Redis."""
    configure_lease_store(MemoryLeaseStore())
    try:
        yield
    finally:
        reset_lease_store()


# --- fakes -------------------------------------------------------------------


class FakeStreamAdapter:
    """A scripted provider that reports token usage in the stream."""

    provider = 'FAKE'

    async def stream(self, request):
        yield ModelChunk(type='TEXT', text='hello')
        yield ModelChunk(
            type='USAGE',
            usage=Usage(prompt_tokens=7, completion_tokens=5, total_tokens=12),
        )
        yield ModelChunk(type='FINISH', finish_reason='stop')


class BrokenEmbedder:
    provider = 'FAKE'

    async def embed(self, texts):
        raise PlatformError('MODEL_EMBEDDING_INVALID', '向量响应格式不合法', 502)


class FakeMediaAdapter:
    provider = 'FAKE'
    capabilities = frozenset()

    async def generate_image(self, request, context):
        return {'id': 'img-1'}

    async def poll_video(self, ref, context):
        return {'status': 'SUCCESS'}


async def _ledger(db, metric):
    async with db.sessions() as session:
        return list(await session.scalars(
            select(UsageEvent)
            .where(UsageEvent.organization_id == ORG, UsageEvent.metric == metric)
            .order_by(UsageEvent.create_time, UsageEvent.id)
        ))


async def _counter(db, metric):
    async with db.sessions() as session:
        return int(await session.scalar(select(UsageCounter.used).where(
            UsageCounter.organization_id == ORG, UsageCounter.metric == metric,
        )) or 0)


async def _assert_reconciled(db, metric):
    rows = await _ledger(db, metric)
    assert sum(row.quantity for row in rows) == await _counter(db, metric)


# --- single egress -----------------------------------------------------------


async def test_instrumented_stream_records_call_and_tokens(billing):
    db, _settings = billing
    adapter = instrument_adapter(FakeStreamAdapter(), model_id='model-1')
    assert isinstance(adapter, InstrumentedModelAdapter)

    chunks = []
    with metering.metering_context(organization_id=ORG, run_id='run-1'):
        async for chunk in adapter.stream(ModelRequest(messages=())):
            chunks.append(chunk)

    assert [chunk.type for chunk in chunks] == ['TEXT', 'USAGE', 'FINISH']
    calls = await _ledger(db, METRIC_MODEL_CALL)
    tokens = await _ledger(db, METRIC_TOKEN)
    assert [row.quantity for row in calls] == [1]
    assert [row.quantity for row in tokens] == [12]
    assert calls[0].idempotency_key.endswith(':call')
    assert tokens[0].idempotency_key.endswith(':token')
    assert await _counter(db, METRIC_MODEL_CALL) == 1
    await _assert_reconciled(db, METRIC_MODEL_CALL)
    await _assert_reconciled(db, METRIC_TOKEN)


async def test_failed_embed_still_bills_the_call_but_not_tokens(billing):
    db, _settings = billing
    adapter = instrument_adapter(BrokenEmbedder(), model_id='embed-1')
    with pytest.raises(PlatformError):
        with metering.metering_context(organization_id=ORG):
            await adapter.embed(['alpha'])

    assert [row.quantity for row in await _ledger(db, METRIC_MODEL_CALL)] == [1]
    assert await _ledger(db, METRIC_TOKEN) == []
    assert await _counter(db, METRIC_MODEL_CALL) == 1


async def test_media_generation_is_billed_but_polling_is_not(billing):
    db, _settings = billing
    adapter = instrument_media_adapter(FakeMediaAdapter())
    context = SimpleNamespace(organization_id=ORG)
    request = SimpleNamespace(model_id='img-model', idempotency_key='req-1')

    await adapter.generate_image(request, context)
    await adapter.poll_video(SimpleNamespace(task_id='t-1'), context)

    rows = await _ledger(db, METRIC_MODEL_CALL)
    assert len(rows) == 1
    assert rows[0].source == 'MEDIA_IMAGE'
    assert await _counter(db, METRIC_MODEL_CALL) == 1


async def test_successful_embed_without_reported_usage_records_only_the_call(billing):
    db, _settings = billing

    class QuietEmbedder:
        provider = 'FAKE'

        async def embed(self, texts):
            return EmbeddingBatch(
                model_fingerprint='FAKE:1', dimension=1,
                vectors=tuple((0.1,) for _ in texts), usage=None,
            )

    adapter = instrument_adapter(QuietEmbedder(), model_id='embed-1')
    with metering.metering_context(organization_id=ORG):
        await adapter.embed(['alpha', 'beta'])

    assert [row.quantity for row in await _ledger(db, METRIC_MODEL_CALL)] == [1]
    assert await _ledger(db, METRIC_TOKEN) == []


# --- idempotency -------------------------------------------------------------


async def test_replayed_idempotency_key_is_not_double_counted(billing):
    db, _settings = billing
    async with db.sessions.begin() as session:
        first = await metering.record(
            organization_id=ORG, metric=METRIC_MODEL_CALL, quantity=1,
            idempotency_key='same-key', db=session,
        )
        replay = await metering.record(
            organization_id=ORG, metric=METRIC_MODEL_CALL, quantity=1,
            idempotency_key='same-key', db=session,
        )

    assert first is True
    assert replay is False
    assert len(await _ledger(db, METRIC_MODEL_CALL)) == 1
    assert await _counter(db, METRIC_MODEL_CALL) == 1


# --- enforcement -------------------------------------------------------------


async def test_hard_block_records_the_overage_then_refuses(billing):
    db, _settings = billing
    async with db.sessions.begin() as session:
        with pytest.raises(PlatformError) as excinfo:
            await metering.record(
                organization_id=ORG, metric=METRIC_TOKEN, quantity=150,
                idempotency_key='overage:1', db=session,
            )

    assert excinfo.value.code == 'QUOTA_EXCEEDED'
    assert excinfo.value.http_status == 402
    # Record first, then refuse: the overage is visible to the billing page.
    assert [row.quantity for row in await _ledger(db, METRIC_TOKEN)] == [150]
    assert await _counter(db, METRIC_TOKEN) == 150


async def test_seat_quota_counts_live_members_through_used_override(billing):
    db, _settings = billing
    async with db.sessions.begin() as session:
        # Two members plus one invite = three, exactly the plan's included seats.
        await entitlements.check_available(
            session, ORG, METRIC_SEAT, 1, used_override=2,
        )
        with pytest.raises(PlatformError) as excinfo:
            await entitlements.check_available(
                session, ORG, METRIC_SEAT, 1, used_override=3,
            )

    assert excinfo.value.code == 'QUOTA_EXCEEDED'


async def test_reserve_actual_and_release_net_to_real_consumption(billing):
    db, _settings = billing
    async with db.sessions.begin() as session:
        assert await entitlements.reserve(
            session, organization_id=ORG, metric=METRIC_TOKEN, quantity=60,
            idempotency_key='run:r1:token-reserve', source=SOURCE_RUNTIME,
            run_id='r1',
        )
        await metering.record(
            organization_id=ORG, metric=METRIC_TOKEN, quantity=40,
            idempotency_key='run:r1:token-actual', run_id='r1', db=session,
        )
        assert await entitlements.release(
            session, organization_id=ORG, metric=METRIC_TOKEN, quantity=60,
            reserved_key='run:r1:token-reserve',
            idempotency_key='run:r1:token-release',
            source=SOURCE_RUNTIME, run_id='r1',
        )
        # Releasing the same reservation twice is a no-op, not negative usage.
        assert not await entitlements.release(
            session, organization_id=ORG, metric=METRIC_TOKEN, quantity=60,
            reserved_key='run:r1:token-reserve',
            idempotency_key='run:r1:token-release',
            source=SOURCE_RUNTIME, run_id='r1',
        )

    assert [row.quantity for row in await _ledger(db, METRIC_TOKEN)] == [60, 40, -60]
    assert await _counter(db, METRIC_TOKEN) == 40
    await _assert_reconciled(db, METRIC_TOKEN)


async def test_reservation_that_crosses_a_hard_limit_is_refused(billing):
    db, _settings = billing
    async with db.sessions.begin() as session:
        with pytest.raises(PlatformError) as excinfo:
            await entitlements.reserve(
                session, organization_id=ORG, metric=METRIC_TOKEN, quantity=101,
                idempotency_key='run:r2:token-reserve', source=SOURCE_RUNTIME,
            )

    assert excinfo.value.code == 'QUOTA_EXCEEDED'
    assert await _ledger(db, METRIC_TOKEN) == []


async def test_canceled_subscription_is_gated_and_falls_back_to_free(billing):
    db, _settings = billing
    async with db.sessions.begin() as session:
        subscription = await session.scalar(
            select(Subscription).where(Subscription.organization_id == ORG)
        )
        subscription.status = SUB_STATUS_CANCELED

    async with db.sessions.begin() as session:
        with pytest.raises(PlatformError) as excinfo:
            await entitlements.status_gate(session, ORG)
        plan = await entitlements.resolve_plan(session, ORG)

    assert excinfo.value.code == 'SUBSCRIPTION_INACTIVE'
    assert plan is not None and plan.code == 'FREE'


# --- distributed admission ---------------------------------------------------


async def test_two_instances_share_the_run_concurrency_bound(billing, leases):
    # Each ``admission_slot`` call constructs its own DistributedAdmission, standing in
    # for a second app instance talking to the same lease store.
    async with admission_slot(
        organization_id=ORG, subject_id='alice', global_limit=1, principal_limit=1,
    ):
        with pytest.raises(PlatformError) as same_principal:
            async with admission_slot(
                organization_id=ORG, subject_id='alice',
                global_limit=1, principal_limit=1,
            ):
                pass
        with pytest.raises(PlatformError) as other_principal:
            async with admission_slot(
                organization_id=ORG, subject_id='bob',
                global_limit=1, principal_limit=1,
            ):
                pass

    assert same_principal.value.code == 'RUNADMISSION_EXCEEDED'
    assert other_principal.value.code == 'RUNADMISSION_EXCEEDED'
    # The lease is released on exit, so the next run is admitted.
    async with admission_slot(
        organization_id=ORG, subject_id='bob', global_limit=1, principal_limit=1,
    ):
        pass


async def test_two_instances_share_the_job_concurrency_bound(billing, leases):
    async with job_admission_slot(organization_id=ORG, limit=1):
        with pytest.raises(PlatformError) as excinfo:
            async with job_admission_slot(organization_id=ORG, limit=1):
                pass

    assert excinfo.value.code == 'JOBADMISSION_EXCEEDED'
    async with job_admission_slot(organization_id=ORG, limit=1):
        pass


# --- metering outage ---------------------------------------------------------


class _BrokenSessions:
    def __init__(self):
        self.attempts = 0

    @asynccontextmanager
    async def begin(self):
        self.attempts += 1
        raise RuntimeError('database unavailable')
        yield  # pragma: no cover - makes this an async context manager


async def test_metering_outage_retries_once_then_fails_the_request(billing):
    _db, settings = billing
    broken = _BrokenSessions()
    service = metering.MeteringService(
        settings, SimpleNamespace(sessions=broken),
    )

    with pytest.raises(PlatformError) as excinfo:
        await service.record(
            organization_id=ORG, metric=METRIC_TOKEN, quantity=1,
            idempotency_key='outage:1',
        )

    assert excinfo.value.code == 'METERING_FAILED'
    assert excinfo.value.http_status == 500
    assert broken.attempts == 2


# --- startup guard -----------------------------------------------------------


def test_application_wiring_is_metered():
    from app.billing import instrumentation_guard as guard

    assert guard.violations() == []
    guard.assert_instrumentation()


def test_startup_guard_detects_a_raw_adapter_call(tmp_path, monkeypatch):
    from app.billing import instrumentation_guard as guard

    root = tmp_path / 'app'
    (root / 'models').mkdir(parents=True)
    (root / 'models' / 'leaky.py').write_text(
        'from app.models.adapters import create_adapter\n'
        'adapter = create_adapter("OPENAI", object())\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(guard, '_APP_ROOT', root)
    monkeypatch.setattr(guard, '_ALLOWED_CREATE_CALLERS', set())
    monkeypatch.setattr(guard, '_REQUIRED_WIRING', {})

    problems = guard.violations()
    assert any('leaky.py' in problem for problem in problems)
    with pytest.raises(RuntimeError):
        guard.assert_instrumentation()