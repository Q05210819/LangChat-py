"""CD-02: the LangGraph checkpoint saver is pooled per worker, not per run.

The pre-fix implementation built a fresh ``AsyncPostgresSaver`` from a connection string
on *every* workflow run, so N consecutive runs opened and closed N psycopg connections.
These tests pin the new behaviour without a live PostgreSQL: the pool and saver
constructors are faked so we can assert exactly how many are created across runs, that
consecutive runs share one saver/pool, and that ``aclose()`` releases the pool once.
"""

from __future__ import annotations

import pytest

from app.api.errors import PlatformError
from app.settings import Settings
from app.workflows.execution import WorkflowRunService


class _FakePool:
    instances: list['_FakePool'] = []
    fail_open = False

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.opened = False
        self.closed = False
        self.close_calls = 0
        _FakePool.instances.append(self)

    async def open(self) -> None:
        if _FakePool.fail_open:
            raise RuntimeError('cannot reach postgres')
        self.opened = True

    async def close(self) -> None:
        self.closed = True
        self.close_calls += 1


class _FakeSaver:
    instances: list['_FakeSaver'] = []

    def __init__(self, conn, *args, **kwargs):
        self.conn = conn
        _FakeSaver.instances.append(self)


@pytest.fixture(autouse=True)
def _patch_saver(monkeypatch):
    import langgraph.checkpoint.postgres.aio as aio
    import psycopg_pool

    _FakePool.instances = []
    _FakePool.fail_open = False
    _FakeSaver.instances = []
    monkeypatch.setattr(psycopg_pool, 'AsyncConnectionPool', _FakePool)
    monkeypatch.setattr(aio, 'AsyncPostgresSaver', _FakeSaver)
    yield


def _postgres_service() -> WorkflowRunService:
    settings = Settings(database_url='postgresql+psycopg://langchat@localhost:5432/langchat')
    # A dummy run_service keeps __init__ from building the heavy RunService graph; the
    # checkpointer path only needs the settings.
    return WorkflowRunService(settings, None, run_service=object())


async def test_consecutive_runs_share_one_pooled_saver():
    service = _postgres_service()

    async with service._checkpointer('thread-a') as first:
        pass
    async with service._checkpointer('thread-b') as second:
        pass

    # One pool and one saver for the whole worker, regardless of how many runs execute.
    assert len(_FakePool.instances) == 1
    assert len(_FakeSaver.instances) == 1
    assert first is second
    assert first.conn is _FakePool.instances[0]
    assert _FakePool.instances[0].opened is True
    # The pool is built against the psycopg DSN (driver suffix stripped) with autocommit.
    assert _FakePool.instances[0].kwargs['conninfo'].startswith('postgresql://')
    assert _FakePool.instances[0].kwargs['kwargs']['autocommit'] is True


async def test_aclose_closes_pool_once_and_is_idempotent():
    service = _postgres_service()

    async with service._checkpointer('thread-a'):
        pass
    pool = _FakePool.instances[0]
    assert pool.closed is False

    await service.aclose()
    assert pool.closed is True
    assert pool.close_calls == 1

    # A second close is a no-op (the pool reference is already dropped).
    await service.aclose()
    assert pool.close_calls == 1

    # After closing, the next run lazily rebuilds a fresh pool/saver.
    async with service._checkpointer('thread-c'):
        pass
    assert len(_FakePool.instances) == 2
    assert len(_FakeSaver.instances) == 2


async def test_unreachable_pool_raises_checkpoint_unavailable():
    _FakePool.fail_open = True
    service = _postgres_service()

    with pytest.raises(PlatformError) as excinfo:
        async with service._checkpointer('thread-a'):
            pass
    assert excinfo.value.code == 'RUN_CHECKPOINT_UNAVAILABLE'
    assert excinfo.value.http_status == 503
    # The failed pool is not retained, so the service can retry later.
    assert service._saver is None
    assert service._saver_pool is None


async def test_sqlite_falls_back_to_shared_in_memory_saver():
    settings = Settings(database_url='sqlite+aiosqlite:///:memory:')
    service = WorkflowRunService(settings, None, run_service=object())

    async with service._checkpointer('thread-a') as a:
        pass
    async with service._checkpointer('thread-a') as b:
        pass
    async with service._checkpointer('thread-b') as c:
        pass

    # Same thread → same in-memory saver; different thread → different one.
    assert a is b
    assert a is not c
    # No Postgres pool is ever built on the SQLite path.
    assert _FakePool.instances == []
    await service.aclose()  # no-op, must not raise
