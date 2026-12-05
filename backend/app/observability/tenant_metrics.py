"""Per-tenant metric aggregation (SaaS Wave 5-C).

Buffers metric increments in-process and flushes them into
``aigc_tenant_metric`` with an UPSERT that adds the new value onto the
existing one.  Also provides the current-tenant overview query used by the
monitor API.
"""

from __future__ import annotations

import threading
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import now_ms
from app.db import Database
from app.observability.entities import ModelCall
from app.tenancy.context import tenant_bypass
from app.tenancy.entities import TenantMetric

_LOCK = threading.Lock()
_BUFFER: dict[tuple, int] = {}


def _key(
    org: str, metric: str, window_kind: str, window_start: int, dimension_key: str
) -> tuple:
    return (org, metric, window_kind, int(window_start), dimension_key)


def record_tenant_metric(
    organization_id: str,
    metric: str,
    *,
    window_kind: str = "day",
    window_start: int,
    dimension_key: str = "",
    delta: int = 1,
) -> None:
    """Buffer a per-tenant metric increment."""
    key = _key(organization_id, metric, window_kind, window_start, dimension_key)
    with _LOCK:
        _BUFFER[key] = _BUFFER.get(key, 0) + int(delta)


def pending_metrics() -> dict[tuple, int]:
    with _LOCK:
        return dict(_BUFFER)


def _insert_statement(dialect: str, row: dict) -> Any:
    values = {
        "organization_id": row["organization_id"],
        "metric": row["metric"],
        "window_kind": row["window_kind"],
        "window_start": row["window_start"],
        "dimension_key": row["dimension_key"],
        "value": row["value"],
        "update_time": row["update_time"],
    }
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = pg_insert(TenantMetric).values(**values)
        excluded = stmt.excluded
        return stmt.on_conflict_do_update(
            index_elements=[
                "organization_id",
                "metric",
                "window_kind",
                "window_start",
                "dimension_key",
            ],
            set_={
                "value": TenantMetric.value + excluded.value,
                "update_time": now_ms(),
            },
        )
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    stmt = sqlite_insert(TenantMetric).values(**values)
    excluded = stmt.excluded
    return stmt.on_conflict_do_update(
        index_elements=[
            "organization_id",
            "metric",
            "window_kind",
            "window_start",
            "dimension_key",
        ],
        set_={
            "value": TenantMetric.value + excluded.value,
            "update_time": now_ms(),
        },
    )


async def flush_tenant_metrics(database: Database) -> int:
    """Flush buffered metrics into the database.  Returns number of rows."""
    with _LOCK:
        pending = dict(_BUFFER)
        _BUFFER.clear()
    if not pending:
        return 0
    dialect = database.engine.dialect.name
    # The buffered rows span many tenants (the reconciler flushes them), so the upsert
    # must run with tenancy bypassed; each row is keyed by its own organization_id.
    with tenant_bypass("tenant metric flush: buffered rows span tenants"):
        async with database.sessions() as session:
            for (org, metric, window_kind, window_start, dimension_key), value in pending.items():
                stmt = _insert_statement(
                    dialect,
                    {
                        "organization_id": org,
                        "metric": metric,
                        "window_kind": window_kind,
                        "window_start": window_start,
                        "dimension_key": dimension_key,
                        "value": value,
                        "update_time": now_ms(),
                    },
                )
                await session.execute(stmt)
            await session.commit()
    return len(pending)


async def purge_tenant_metrics(database: Database, *, retention_days: int) -> int:
    """Delete tenant metric rows older than the retention window."""
    cutoff = now_ms() - retention_days * 24 * 60 * 60 * 1000
    with tenant_bypass("tenant metric retention cleanup"):
        async with database.sessions() as session:
            result = await session.execute(
                delete(TenantMetric).where(TenantMetric.window_start < cutoff)
            )
            await session.commit()
    return int(result.rowcount or 0)


def _day_start(ts: int) -> int:
    return ts - (ts % (24 * 60 * 60 * 1000))


def _percentile(values: list[int], pct: int) -> int | None:
    if not values:
        return None
    index = max(0, min(len(values) - 1, (pct * len(values)) // 100))
    return int(values[index])


async def tenant_overview(
    session: AsyncSession, principal: Any, window_days: int | None = None
) -> dict[str, Any]:
    """Compute the current tenant's aggregated observability overview."""
    window_days = window_days if window_days is not None else 7
    organization_id = principal.organization_id
    first = now_ms() - (window_days - 1) * 24 * 60 * 60 * 1000
    first_day = _day_start(first)

    rows = list(
        await session.execute(
            select(
                TenantMetric.metric,
                TenantMetric.dimension_key,
                func.sum(TenantMetric.value),
            )
            .where(
                TenantMetric.organization_id == organization_id,
                TenantMetric.window_start >= first_day,
            )
            .group_by(TenantMetric.metric, TenantMetric.dimension_key)
        )
    )
    model_rows = list(
        await session.scalars(
            select(ModelCall).where(
                ModelCall.organization_id == organization_id,
                ModelCall.create_time >= first,
            )
        )
    )

    request_count = 0
    error_count = 0
    job_success = 0
    job_failure = 0
    for metric, dimension_key, total in rows:
        total = int(total or 0)
        if metric == "http_requests":
            request_count += total
            if "status_class=4" in dimension_key or "status_class=5" in dimension_key:
                error_count += total
        elif metric == "jobs":
            if "outcome=success" in dimension_key:
                job_success += total
            elif "outcome=error" in dimension_key:
                job_failure += total

    provider_calls = len(model_rows)
    tokens = sum(int(row.total_tokens or 0) for row in model_rows)
    cost_micros = 0
    for row in model_rows:
        if row.amount is not None:
            cost_micros += int(row.amount * 1_000_000)
    latencies = sorted(
        int(row.latency_ms) for row in model_rows if row.latency_ms is not None
    )

    return {
        "requestCount": request_count,
        "errorRate": (error_count / request_count) if request_count else 0.0,
        "latencyP50": _percentile(latencies, 50),
        "latencyP95": _percentile(latencies, 95),
        "jobSuccess": job_success,
        "jobFailure": job_failure,
        "providerCalls": provider_calls,
        "tokens": tokens,
        "costMicros": cost_micros,
        "windows": [{"windowKind": "day", "windowStart": first_day}],
    }


__all__ = [
    "flush_tenant_metrics",
    "pending_metrics",
    "purge_tenant_metrics",
    "record_tenant_metric",
    "tenant_overview",
]