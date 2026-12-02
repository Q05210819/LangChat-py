"""Unit checks for the load harness itself, not a capacity measurement.

These tests pin percentile math, request shape, SSE TTFT detection and error mapping with
an in-process ``httpx.MockTransport``. Running the harness against a real backend and a
controlled model upstream is a separate, explicitly recorded operation.
"""

import json

import httpx

from tests.load.scenarios import (
    Sample,
    completion_payload,
    one_request,
    percentile,
    run_scenario,
    summarize,
)

SSE_BODY = (
    b'data: {"id":"chatcmpl-1","choices":[{"delta":{"role":"assistant"}}]}\n\n'
    b'data: {"id":"chatcmpl-1","choices":[{"delta":{"content":"\\u4f60\\u597d"}}]}\n\n'
    b'data: {"id":"chatcmpl-1","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
    b'data: [DONE]\n\n'
)


def test_percentile_uses_nearest_rank_and_handles_empty() -> None:
    values = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
    assert percentile(values, 0.50) == 50
    assert percentile(values, 0.95) == 100
    assert percentile([7], 0.99) == 7
    assert percentile([], 0.95) is None


def test_summarize_reports_rates_and_error_codes() -> None:
    summary = summarize([
        Sample(ok=True, status=200, total_ms=100, ttft_ms=40),
        Sample(ok=True, status=200, total_ms=300, ttft_ms=80),
        Sample(ok=False, status=429, total_ms=5, ttft_ms=None, error='rate_limit_error'),
    ])
    assert summary['requests'] == 3
    assert summary['succeeded'] == 2
    assert summary['failed'] == 1
    assert summary['errorRate'] == 1 / 3
    assert summary['errorCodes'] == {'rate_limit_error': 1}
    assert summary['latencyMs']['p50'] == 100
    assert summary['latencyMs']['max'] == 300
    assert summary['ttftMs']['mean'] == 60

    empty = summarize([])
    assert empty['requests'] == 0
    assert empty['errorRate'] is None
    assert empty['latencyMs']['p50'] is None


def test_completion_payload_requests_streaming_usage() -> None:
    payload = completion_payload('agent-alias', '你好')
    assert payload['model'] == 'agent-alias'
    assert payload['stream'] is True
    assert payload['stream_options'] == {'include_usage': True}
    assert payload['messages'] == [{'role': 'user', 'content': '你好'}]


def test_one_request_measures_ttft_from_first_content_delta() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen['path'] = request.url.path
        seen['auth'] = request.headers.get('authorization')
        seen['body'] = json.loads(request.content)
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'}, content=SSE_BODY,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        sample = one_request(client, 'http://backend.test', 'lc-key', 'agent', '你好')

    assert seen['path'] == '/v1/chat/completions'
    assert seen['auth'] == 'Bearer lc-key'
    assert seen['body']['stream'] is True
    assert sample.ok is True
    assert sample.status == 200
    assert sample.ttft_ms is not None and sample.ttft_ms >= 0
    assert sample.total_ms >= sample.ttft_ms


def test_one_request_maps_openai_error_codes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={
            'error': {'message': 'bad key', 'type': 'authentication_error',
                      'code': 'authentication_error'},
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        sample = one_request(client, 'http://backend.test', 'bad', 'agent', 'hi')

    assert sample.ok is False
    assert sample.status == 401
    assert sample.error == 'authentication_error'


def test_run_scenario_collects_samples_across_workers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'}, content=SSE_BODY,
        )

    summary = run_scenario(
        base_url='http://backend.test',
        api_key='lc-key',
        model='agent',
        concurrency=2,
        duration_seconds=0.3,
        sample_interval=0.05,
        transport=httpx.MockTransport(handler),
    )

    assert summary['concurrency'] == 2
    assert summary['requests'] >= 2
    assert summary['failed'] == 0
    assert len(summary['rawSamples']) == summary['requests']
    assert summary['samples']
