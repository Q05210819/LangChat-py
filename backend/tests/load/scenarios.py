"""Controlled-load driver for the OpenAI-compatible endpoint (T14 / M8).

This is a client-side harness, not a capacity result. It drives
``POST /v1/chat/completions`` with ``stream=true`` against a running backend whose model
provider points at a controlled upstream, then reports latency percentiles, error rates
and time-to-first-token per concurrency level. It never mocks the backend: an unreachable
or unauthenticated backend is reported as an error, not as a passing run.

Usage (backend must already be running and an Agent API Key must exist)::

    uv run python tests/load/scenarios.py \
        --base-url http://127.0.0.1:8080 --api-key lc-... --model my-agent \
        --concurrency 1 --duration 600 --sample-interval 1 \
        --out load-1.json

Repeat with ``--concurrency 3`` and ``--concurrency 5``. The measured upstream must be a
controlled local stub or a real provider recorded separately; do not mix the two in one
report. See docs/capacity-report.md for the reporting template.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import threading
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

DEFAULT_PROMPT = '用一句话说明当前时间。'


@dataclass(frozen=True)
class Sample:
    """One completed request attempt."""

    ok: bool
    status: int
    total_ms: float
    ttft_ms: float | None
    error: str | None = None


def percentile(values: Iterable[float], fraction: float) -> float | None:
    """Nearest-rank percentile; returns ``None`` for an empty series."""
    ordered = sorted(values)
    if not ordered:
        return None
    rank = max(1, min(len(ordered), math.ceil(fraction * len(ordered))))
    return ordered[rank - 1]


def summarize(samples: list[Sample]) -> dict:
    """Aggregate samples into the fields written to the report."""
    total = len(samples)
    failures = [sample for sample in samples if not sample.ok]
    latencies = [sample.total_ms for sample in samples]
    ttfts = [sample.ttft_ms for sample in samples if sample.ttft_ms is not None]
    error_codes: dict[str, int] = {}
    for sample in failures:
        key = sample.error or f'HTTP_{sample.status}'
        error_codes[key] = error_codes.get(key, 0) + 1
    return {
        'requests': total,
        'succeeded': total - len(failures),
        'failed': len(failures),
        'errorRate': (len(failures) / total) if total else None,
        'errorCodes': error_codes,
        'latencyMs': {
            'mean': statistics.fmean(latencies) if latencies else None,
            'p50': percentile(latencies, 0.50),
            'p95': percentile(latencies, 0.95),
            'p99': percentile(latencies, 0.99),
            'max': max(latencies) if latencies else None,
        },
        'ttftMs': {
            'mean': statistics.fmean(ttfts) if ttfts else None,
            'p50': percentile(ttfts, 0.50),
            'p95': percentile(ttfts, 0.95),
            'p99': percentile(ttfts, 0.99),
            'max': max(ttfts) if ttfts else None,
        },
    }


def completion_payload(model: str, prompt: str) -> dict:
    return {
        'model': model,
        'stream': True,
        'stream_options': {'include_usage': True},
        'messages': [{'role': 'user', 'content': prompt}],
    }


def _error_code(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return f'HTTP_{response.status_code}'
    error = payload.get('error') if isinstance(payload, dict) else None
    if isinstance(error, dict) and isinstance(error.get('code'), str):
        return error['code']
    return f'HTTP_{response.status_code}'


def one_request(
    client: httpx.Client, base_url: str, api_key: str, model: str, prompt: str,
) -> Sample:
    """Send one streaming request and measure TTFT / total latency."""
    started = time.perf_counter()
    ttft: float | None = None
    try:
        with client.stream(
            'POST',
            f'{base_url.rstrip("/")}/v1/chat/completions',
            headers={'Authorization': f'Bearer {api_key}'},
            json=completion_payload(model, prompt),
        ) as response:
            if response.status_code >= 400:
                response.read()
                return Sample(
                    ok=False, status=response.status_code,
                    total_ms=(time.perf_counter() - started) * 1000,
                    ttft_ms=None, error=_error_code(response),
                )
            for line in response.iter_lines():
                if not line.startswith('data:'):
                    continue
                data = line[5:].strip()
                if data == '[DONE]':
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                choices = chunk.get('choices') or []
                if ttft is None and choices:
                    delta = choices[0].get('delta') or {}
                    if delta.get('content'):
                        ttft = (time.perf_counter() - started) * 1000
        return Sample(
            ok=True, status=response.status_code,
            total_ms=(time.perf_counter() - started) * 1000, ttft_ms=ttft,
        )
    except httpx.HTTPError as exc:
        return Sample(
            ok=False, status=0,
            total_ms=(time.perf_counter() - started) * 1000,
            ttft_ms=None, error=type(exc).__name__,
        )


def run_scenario(
    *,
    base_url: str,
    api_key: str,
    model: str,
    concurrency: int,
    duration_seconds: float,
    prompt: str = DEFAULT_PROMPT,
    sample_interval: float = 1.0,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    """Run ``concurrency`` workers until the deadline and return a summary."""
    deadline = time.perf_counter() + duration_seconds
    samples: list[Sample] = []
    samples_lock = threading.Lock()
    snapshots: list[dict] = []

    def worker() -> None:
        with httpx.Client(transport=transport, timeout=120) as client:
            while time.perf_counter() < deadline:
                sample = one_request(client, base_url, api_key, model, prompt)
                with samples_lock:
                    samples.append(sample)

    def sampler() -> None:
        while time.perf_counter() < deadline:
            with samples_lock:
                current = list(samples)
            snapshots.append({
                'at': round(duration_seconds - max(0.0, deadline - time.perf_counter()), 3),
                'requests': len(current),
                'failed': sum(1 for sample in current if not sample.ok),
            })
            time.sleep(min(sample_interval, max(0.0, deadline - time.perf_counter())))

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(concurrency)]
    sampler_thread = threading.Thread(target=sampler, daemon=True)
    for thread in threads:
        thread.start()
    sampler_thread.start()
    for thread in threads:
        thread.join()
    sampler_thread.join(timeout=sample_interval + 1)

    summary = summarize(samples)
    summary.update({
        'baseUrl': base_url,
        'model': model,
        'concurrency': concurrency,
        'durationSeconds': duration_seconds,
        'startedAt': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'samples': snapshots,
        'rawSamples': [asdict(sample) for sample in samples],
    })
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--api-key', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--concurrency', type=int, default=1)
    parser.add_argument('--duration', type=float, default=600)
    parser.add_argument('--sample-interval', type=float, default=1.0)
    parser.add_argument('--prompt', default=DEFAULT_PROMPT)
    parser.add_argument('--out', type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.concurrency < 1:
        raise SystemExit('--concurrency must be >= 1')
    summary = run_scenario(
        base_url=args.base_url,
        api_key=args.api_key,
        model=args.model,
        concurrency=args.concurrency,
        duration_seconds=args.duration,
        prompt=args.prompt,
        sample_interval=args.sample_interval,
    )
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.out:
        args.out.write_text(text, encoding='utf-8')
        print(f'wrote {args.out}')
    else:
        print(text)
    return 0 if summary['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
