"""Low-cardinality in-process metrics (SaaS Wave 5-C).

Pure standard library.  Aggregates counters, gauges and histograms keyed by a
small label whitelist.  No Prometheus exporter is wired here; a later wave can
read :func:`snapshot` and publish it.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Any

_LOCK = threading.Lock()

# Labels that are safe for global aggregation.  Anything else is dropped so
# tenant/request dimensions never explode cardinality.
LABEL_KEYS = frozenset({
    'route',
    'method',
    'status_class',
    'job_kind',
    'outcome',
    'error_code',
    'provider',
    'operation',
    'window',
})

_MAX_LABEL_LEN = 120
_MAX_ERROR_CODE_LEN = 40

# Fixed latency buckets in seconds.
DEFAULT_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

_counters: dict[str, dict[tuple, float]] = defaultdict(lambda: defaultdict(float))
_gauges: dict[str, dict[tuple, float]] = defaultdict(lambda: defaultdict(float))
_histograms: dict[str, dict[tuple, dict[str, Any]]] = defaultdict(
    lambda: defaultdict(dict)
)


def _sanitize(labels: dict[str, Any] | None) -> dict[str, str]:
    clean: dict[str, str] = {}
    for key, value in (labels or {}).items():
        if key not in LABEL_KEYS:
            continue
        text = str(value)
        if key == 'error_code':
            text = text[:_MAX_ERROR_CODE_LEN]
        clean[key] = text[:_MAX_LABEL_LEN]
    return clean


def _key(labels: dict[str, str]) -> tuple:
    return tuple(sorted(labels.items()))


def inc_counter(name: str, labels: dict[str, Any] | None = None, amount: float = 1.0) -> None:
    """Increment a counter."""
    key = _key(_sanitize(labels))
    with _LOCK:
        _counters[name][key] += amount


def set_gauge(name: str, value: float, labels: dict[str, Any] | None = None) -> None:
    """Set a gauge to an absolute value."""
    key = _key(_sanitize(labels))
    with _LOCK:
        _gauges[name][key] = value


def observe_histogram(
    name: str,
    value: float,
    labels: dict[str, Any] | None = None,
    buckets: tuple[float, ...] = DEFAULT_BUCKETS,
) -> None:
    """Record a value into a histogram with fixed buckets."""
    key = _key(_sanitize(labels))
    with _LOCK:
        bucket = _histograms[name][key]
        bucket['count'] = bucket.get('count', 0) + 1
        bucket['sum'] = bucket.get('sum', 0.0) + value
        for edge in buckets:
            if value <= edge:
                label = f'{edge:g}'
                bucket[label] = bucket.get(label, 0) + 1


def reset_metrics() -> None:
    """Clear all metrics (used by tests)."""
    with _LOCK:
        _counters.clear()
        _gauges.clear()
        _histograms.clear()


def snapshot() -> dict[str, Any]:
    """Return a plain-dict snapshot of all metrics."""
    with _LOCK:
        counters = {
            name: {key: value for key, value in series.items()}
            for name, series in _counters.items()
        }
        gauges = {
            name: {key: value for key, value in series.items()}
            for name, series in _gauges.items()
        }
        histograms = {
            name: {key: dict(bucket) for key, bucket in series.items()}
            for name, series in _histograms.items()
        }
    return {'counters': counters, 'gauges': gauges, 'histograms': histograms}


__all__ = [
    'DEFAULT_BUCKETS',
    'LABEL_KEYS',
    'inc_counter',
    'observe_histogram',
    'reset_metrics',
    'set_gauge',
    'snapshot',
]