"""Request/job/tenant correlation fields in log records (SaaS Wave 5-C).

The ``ContextLogFilter`` reads the current tenant context and the request/job
contextvars and stamps them onto every log record.  ``install_logging_context()``
is idempotent and appends a compact ``[org=… account=… request=… job=…]`` suffix
to the configured formatters without dropping any existing fields.
"""

from __future__ import annotations

import logging
import time
from contextvars import ContextVar
from typing import Any

from app.api.errors import request_id_context
from app.auth.entities import now_ms
from app.observability.metrics import inc_counter, observe_histogram
from app.observability.tenant_metrics import record_tenant_metric
from app.tenancy.context import current

DASH = '-'
_SKIP_ACCESS_LOG = frozenset({'/health/live', '/health/ready'})

# Job correlation id, set per Celery task / subprocess invocation.
job_id_context: ContextVar[str] = ContextVar('job_id', default='')


class ContextLogFilter(logging.Filter):
    """Stamp organization/account/request/job ids onto log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        context = current()
        record.org = (context.organization_id if context else None) or DASH
        record.account = (context.account_id if context else None) or DASH
        record.request = request_id_context.get() or DASH
        record.job = job_id_context.get() or DASH
        return True


def set_job_context(job_id: str) -> None:
    """Set the current job id contextvar."""
    job_id_context.set(job_id or '')


def reset_job_context(token: Any) -> None:
    """Reset the job id contextvar to a previous token."""
    job_id_context.reset(token)


class _ContextFormatter(logging.Formatter):
    """Append ``[org=… account=… request=… job=…]`` to the wrapped format."""

    def __init__(self, base: logging.Formatter | None) -> None:
        super().__init__()
        self._base = base

    def format(self, record: logging.LogRecord) -> str:
        if self._base is not None:
            base = self._base.format(record)
        else:
            base = super().format(record)
        parts = []
        for name, key in (
            ('org', 'org'),
            ('account', 'account'),
            ('request', 'request'),
            ('job', 'job'),
        ):
            value = getattr(record, key, DASH)
            if value and value != DASH:
                parts.append(f'{name}={value}')
        if parts:
            return f'{base} [{" ".join(parts)}]'
        return base


_MARKER = '_langnexa_context_installed'


def install_logging_context() -> None:
    """Install the context filter/formatter on root and uvicorn loggers.

    Idempotent: re-running will not stack duplicate handlers or filters.
    """
    for name in ('', 'uvicorn', 'uvicorn.error', 'uvicorn.access'):
        logger = logging.getLogger(name)
        for handler in logger.handlers:
            if getattr(handler, _MARKER, False):
                continue
            handler.addFilter(ContextLogFilter())
            handler.setFormatter(_ContextFormatter(handler.formatter))
            setattr(handler, _MARKER, True)


_access_logger = logging.getLogger('app.access')


class AccessLogMiddleware:
    """Pure ASGI access log with tenant correlation and low-cardinality metrics.

    Emits one INFO line after the response (never for ``/health/*``) and records
    global request counters before the tenant context is reset by the wrapper
    middleware around it.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        status = 500

        async def send_wrapper(message: dict) -> None:
            nonlocal status
            if message['type'] == 'http.response.start':
                status = int(message['status'])
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            duration = time.perf_counter() - started
            method = scope.get('method', '')
            path = scope.get('path', '')
            if path not in _SKIP_ACCESS_LOG:
                route = scope.get('route')
                template = getattr(route, 'path', None) or 'unmatched'
                context = current()
                org = (context.organization_id if context else '') or DASH
                account = (context.account_id if context else '') or DASH
                request_id = request_id_context.get() or DASH
                status_class = f'{status // 100}xx'
                _access_logger.info(
                    'access',
                    extra={
                        'method': method,
                        'path_template': template,
                        'status': status,
                        'duration_ms': round(duration * 1000, 2),
                        'request': request_id,
                        'org': org,
                        'account': account,
                        'job': job_id_context.get() or DASH,
                    },
                )
                inc_counter('http_requests_total', {
                    'route': template, 'method': method,
                    'status_class': status_class,
                })
                observe_histogram('http_request_duration_seconds', duration, {
                    'route': template, 'method': method,
                })
                if org != DASH:
                    now = now_ms()
                    record_tenant_metric(
                        org, 'http_requests',
                        window_kind='day',
                        window_start=now - (now % (24 * 60 * 60 * 1000)),
                        dimension_key=f'status_class={status_class}',
                    )


__all__ = [
    'AccessLogMiddleware',
    'ContextLogFilter',
    'install_logging_context',
    'job_id_context',
    'reset_job_context',
    'set_job_context',
]