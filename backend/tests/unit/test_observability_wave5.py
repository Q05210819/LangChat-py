"""Wave 5-C pure-unit tests: metrics, subprocess env, logging context, child commands.

These avoid a database and an app; they exercise the additive observability pieces in
isolation: low-cardinality label filtering, histogram buckets, the tenant env whitelist,
the context log filter, the access-log middleware and the env propagated into sandbox and
MCP child processes.
"""

import asyncio
import logging
from decimal import Decimal
from pathlib import Path

import pytest

from app.api.errors import request_id_context
from app.knowledge import docling
from app.knowledge.docling import convert_legacy_office
from app.models.types import Usage
from app.observability import metrics
from app.observability.logging_context import (
    AccessLogMiddleware,
    ContextLogFilter,
    job_id_context,
)
from app.observability.metrics import (
    DEFAULT_BUCKETS,
    inc_counter,
    observe_histogram,
    reset_metrics,
    snapshot,
)
from app.observability.usage import record_model_call
from app.sandbox.runner import ContainerSandboxRunner
from app.settings import Settings
from app.tenancy.context import current, reset_context, set_context
from app.tenancy.subprocess_env import (
    JOB_ID,
    ORGANIZATION_ID,
    REQUEST_ID,
    tenant_env,
)
from app.tools.mcp_stdio import docker_env


@pytest.fixture(autouse=True)
def _clean_metrics():
    reset_metrics()
    reset_context()
    job_id_context.set('')
    request_id_context.set('')
    yield
    reset_metrics()
    reset_context()
    job_id_context.set('')
    request_id_context.set('')


# -- metrics -------------------------------------------------------------------------


def test_label_whitelist_drops_high_cardinality_keys():
    inc_counter('demo', {
        'route': '/api/v1/knowledge',
        'organization_id': 'org_secret',
        'account_id': 'acc_secret',
        'request_id': 'req_secret',
        'path': '/raw/path/123',
    })
    series = snapshot()['counters']['demo']
    keys = list(series)
    assert keys == [(('route', '/api/v1/knowledge'),)]
    # None of the forbidden identifiers survived into the label set.
    serialized = str(series)
    for forbidden in ('org_secret', 'acc_secret', 'req_secret', '/raw/path/123'):
        assert forbidden not in serialized


def test_error_code_label_is_truncated():
    inc_counter('errs', {'error_code': 'X' * 100})
    (labels, _value) = next(iter(snapshot()['counters']['errs'].items()))
    assert dict(labels)['error_code'] == 'X' * 40


def test_histogram_buckets_and_sum():
    observe_histogram('lat', 0.3, buckets=DEFAULT_BUCKETS)
    bucket = next(iter(snapshot()['histograms']['lat'].values()))
    assert bucket['count'] == 1
    assert abs(bucket['sum'] - 0.3) < 1e-9
    assert bucket['0.5'] == 1          # 0.3 <= 0.5
    assert bucket.get('0.1', 0) == 0   # 0.3 > 0.1


def test_provider_metrics_recorded_from_model_call():
    class FakeDB:
        def add(self, _row):
            return None

    record_model_call(
        FakeDB(),
        run_id='run1',
        organization_id='org_a',
        provider='OPENAI_COMPATIBLE',
        model='test-chat',
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        latency_ms=120,
        status='SUCCESS',
        billing_type='TOKEN',
        input_price=Decimal('0.5'),
        output_price=Decimal('1.5'),
    )
    counters = snapshot()['counters']
    calls = counters['provider_calls_total']
    assert list(calls.values()) == [1.0]
    assert list(counters['provider_tokens_total'].values()) == [15.0]
    # amount = (10*0.5 + 5*1.5)/1000 = 0.0125 -> 12500 micros
    assert abs(list(counters['provider_cost_micros_total'].values())[0] - 12500.0) < 1e-6


# -- subprocess env ------------------------------------------------------------------


def test_tenant_env_only_whitelisted_keys():
    set_context('org_a', 'acc_secret')
    job_id_context.set('job_1')
    request_id_context.set('req_1')
    env = tenant_env()
    assert env == {
        ORGANIZATION_ID: 'org_a',
        JOB_ID: 'job_1',
        REQUEST_ID: 'req_1',
    }
    assert 'acc_secret' not in str(env)


def test_tenant_env_empty_without_context():
    assert tenant_env() == {}


def test_sandbox_command_carries_only_org_and_job():
    set_context('org_a', 'acc_secret')
    job_id_context.set('job_1')
    request_id_context.set('req_1')
    runner = ContainerSandboxRunner(Settings(_env_file=None))
    command = runner._command('image:latest', 'sbx')
    joined = ' '.join(command)
    assert f'{ORGANIZATION_ID}=org_a' in command
    assert f'{JOB_ID}=job_1' in command
    assert 'acc_secret' not in joined
    assert f'{REQUEST_ID}=req_1' not in joined


def test_mcp_docker_env_carries_only_org_and_job():
    set_context('org_a', 'acc_secret')
    job_id_context.set('job_1')
    request_id_context.set('req_1')
    env = docker_env(Settings(_env_file=None))
    assert env[ORGANIZATION_ID] == 'org_a'
    assert env[JOB_ID] == 'job_1'
    assert 'acc_secret' not in str(env)
    assert REQUEST_ID not in env


# -- logging -------------------------------------------------------------------------


def test_context_log_filter_stamps_fields():
    set_context('org_a', 'acc_a')
    job_id_context.set('job_1')
    request_id_context.set('req_1')
    record = logging.LogRecord('x', logging.INFO, __file__, 1, 'hello', None, None)
    ContextLogFilter().filter(record)
    assert record.org == 'org_a'
    assert record.account == 'acc_a'
    assert record.request == 'req_1'
    assert record.job == 'job_1'


def test_context_log_filter_uses_dash_without_context():
    record = logging.LogRecord('x', logging.INFO, __file__, 1, 'hello', None, None)
    ContextLogFilter().filter(record)
    assert record.org == '-'
    assert record.job == '-'


async def _run_middleware(middleware, path: str) -> None:
    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def send(_message):
        return None

    await middleware(
        {'type': 'http', 'method': 'GET', 'path': path, 'route': None},
        receive, send,
    )


async def test_access_log_middleware_skips_health(caplog):
    async def inner(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200})
        await send({'type': 'http.response.body', 'body': b''})

    middleware = AccessLogMiddleware(inner)
    with caplog.at_level(logging.INFO, logger='app.access'):
        await _run_middleware(middleware, '/health/live')
    assert [r for r in caplog.records if r.name == 'app.access'] == []


async def test_access_log_middleware_records_template(caplog):
    async def inner(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 204})
        await send({'type': 'http.response.body', 'body': b''})

    middleware = AccessLogMiddleware(inner)
    with caplog.at_level(logging.INFO, logger='app.access'):
        await _run_middleware(middleware, '/api/v1/knowledge/123')
    records = [r for r in caplog.records if r.name == 'app.access']
    assert len(records) == 1
    assert records[0].status == 204
    # Route template is used as label; with no matched route it is the fixed 'unmatched'.
    assert records[0].path_template == 'unmatched'
    assert metrics.snapshot()['counters']['http_requests_total']


def test_metrics_module_has_no_forbidden_label_defaults():
    # Guard against a future edit adding an id-like label to the whitelist.
    for forbidden in ('organization_id', 'account_id', 'request_id', 'path'):
        assert forbidden not in metrics.LABEL_KEYS


# -- isolation / isolation-of-added-fields -------------------------------------------


async def test_contexts_isolated_between_concurrent_tasks():
    async def worker(org: str) -> str:
        set_context(org, '')
        await asyncio.sleep(0)
        return current().organization_id

    seen = await asyncio.gather(worker('org_a'), worker('org_b'))
    assert seen == ['org_a', 'org_b']


def test_context_log_filter_adds_no_secret_fields():
    set_context('org_a', 'acc_a')
    record = logging.LogRecord('x', logging.INFO, __file__, 1, 'hello', None, None)
    before = set(record.__dict__)
    ContextLogFilter().filter(record)
    added = set(record.__dict__) - before
    # Exactly the four correlation fields are added; never a token/password/header.
    assert added == {'org', 'account', 'request', 'job'}


# -- child process env: docling -------------------------------------------------------


async def test_docling_subprocess_gets_tenant_env(monkeypatch, tmp_path):
    set_context('org_a', 'acc_secret')
    job_id_context.set('job_1')
    request_id_context.set('req_1')
    source = tmp_path / 'legacy.doc'
    source.write_bytes(b'x')
    captured = {}

    class FakeProcess:
        async def wait(self) -> int:
            return 0

    async def fake_exec(*argv, **kwargs):
        captured['env'] = kwargs.get('env') or {}
        outdir = Path(argv[argv.index('--outdir') + 1])
        (outdir / 'legacy.docx').write_bytes(b'ok')
        return FakeProcess()

    monkeypatch.setattr(docling.asyncio, 'create_subprocess_exec', fake_exec)
    result = await convert_legacy_office(source, command='soffice', timeout_seconds=5)
    assert result.name == 'legacy.docx'
    env = captured['env']
    assert env[ORGANIZATION_ID] == 'org_a'
    assert env[JOB_ID] == 'job_1'
    assert env[REQUEST_ID] == 'req_1'
    assert 'acc_secret' not in str(env)
