"""Wire-format contract for the platform SSE adapter.

The original frontend splits on ``\\n\\n`` after an incremental UTF-8 decode, so the
adapter must emit complete JSON documents and never rely on packet boundaries. These
tests drive the real adapter with the same incremental decoder the browser uses and
split the byte stream at every possible offset.
"""

import codecs
import json

import pytest

from app.api.sse import platform_sse
from app.runtime.types import RunEvent

RUN_ID = 'run_sse'


def events() -> list[RunEvent]:
    return [
        RunEvent(run_id=RUN_ID, seq=1, type='log.delta', payload={
            'message': '已接收用户消息', 'phase': 'request.accepted', 'status': 'running',
            'detail': {'conversation_id': 'conv_1'},
        }),
        RunEvent(run_id=RUN_ID, seq=2, type='message.start', payload={'model': 'test-chat'}),
        RunEvent(run_id=RUN_ID, seq=3, type='message.delta', payload={'text': '你好世界'}),
        RunEvent(run_id=RUN_ID, seq=4, type='tool.before', payload={
            'tool_name': 'get_weather', 'request_id': 'call_1', 'status': 'running',
        }),
        RunEvent(run_id=RUN_ID, seq=5, type='rag.retrieved', payload={
            'items': [{'docsName': '说明.md', 'score': 0.9}], 'status': 'completed',
        }),
        RunEvent(run_id=RUN_ID, seq=6, type='message.completed', payload={
            'conversation_id': 'conv_1', 'message_id': 'msg_1',
            'finish_reason': 'stop', 'status': 'completed',
            'usage': {'prompt_tokens': 7, 'completion_tokens': 3, 'total_tokens': 10},
        }),
        RunEvent(run_id=RUN_ID, seq=7, type='message.stop', payload={'finish_reason': 'stop'}),
    ]


async def stream():
    for event in events():
        yield event


async def collect() -> bytes:
    return b''.join([chunk async for chunk in platform_sse(stream())])


def parse_blocks(raw: bytes) -> list[dict | str]:
    text = raw.decode('utf-8')
    parsed: list[dict | str] = []
    for block in text.split('\n\n'):
        for line in block.splitlines():
            line = line.strip()
            if not line or line.startswith(':'):
                continue
            assert line.startswith('data:'), line
            data = line[5:].strip()
            parsed.append('[DONE]' if data == '[DONE]' else json.loads(data))
    return parsed


def feed(raw: bytes, cut: int) -> list[dict | str]:
    """Feed two network packets split at ``cut`` through an incremental decoder."""
    decoder = codecs.getincrementaldecoder('utf-8')()
    buffer = ''
    parsed: list[dict | str] = []
    for packet in (raw[:cut], raw[cut:]):
        buffer += decoder.decode(packet, final=False)
        blocks = buffer.split('\n\n')
        buffer = blocks.pop()
        parsed.extend(parse_blocks(('\n\n'.join(blocks) + '\n\n').encode()))
    buffer += decoder.decode(b'', final=True)
    if buffer.strip():
        parsed.extend(parse_blocks(buffer.encode()))
    return parsed


async def test_utf8_stream_can_be_split_at_every_byte_offset():
    raw = await collect()
    assert '你好世界'.encode() in raw
    expected = parse_blocks(raw)
    assert len(expected) == 8
    assert expected[-1] == '[DONE]'

    for cut in range(1, len(raw)):
        assert feed(raw, cut) == expected, f'stream corrupted at byte {cut}'


async def test_multiple_events_arrive_in_one_packet_in_protocol_order():
    raw = await collect()
    parsed = parse_blocks(raw)

    chunk_ids = {item['id'] for item in parsed[:-1] if isinstance(item, dict)}
    assert chunk_ids == {f'chatcmpl-{RUN_ID}'}
    assert all(item['object'] == 'chat.completion.chunk' for item in parsed[:-1])

    log_event = parsed[0]['choices'][0]['delta']['event']
    assert log_event['name'] == 'log.delta'
    assert log_event['detail']['conversation_id'] == 'conv_1'

    assert parsed[1]['choices'][0]['delta']['role'] == 'assistant'
    assert parsed[2]['choices'][0]['delta']['content'] == '你好世界'

    tool_event = parsed[3]['choices'][0]['delta']['event']
    assert tool_event['name'] == 'tool.before'
    assert tool_event['type'] == 'tool'
    assert tool_event['tool_name'] == 'get_weather'

    rag_event = parsed[4]['choices'][0]['delta']['event']
    assert rag_event['name'] == 'rag.retrieved'
    assert rag_event['type'] == 'rag'
    assert rag_event['items'][0]['docsName'] == '说明.md'

    completed = parsed[5]['choices'][0]['delta']['event']
    assert completed['name'] == 'message.completed'
    assert completed['message_id'] == 'msg_1'
    assert completed['conversation_id'] == 'conv_1'
    assert completed['usage']['total_tokens'] == 10

    assert parsed[6]['choices'][0]['finish_reason'] == 'stop'
    assert parsed[7] == '[DONE]'


async def test_heartbeat_comments_are_ignored_by_the_original_parser():
    async def slow():
        yield RunEvent(run_id=RUN_ID, seq=1, type='message.start', payload={'model': 'm'})
        import asyncio

        await asyncio.sleep(0.15)
        yield RunEvent(run_id=RUN_ID, seq=2, type='message.stop', payload={'finish_reason': 'stop'})

    raw = b''.join([chunk async for chunk in platform_sse(slow(), heartbeat_seconds=0.05)])
    assert b': ping\n\n' in raw
    parsed = parse_blocks(raw)
    assert [item['choices'][0]['delta'].get('role') for item in parsed[:-1]
            if isinstance(item, dict)][0] == 'assistant'
    assert parsed[-1] == '[DONE]'


@pytest.mark.parametrize('event_type', ['error', 'timeout'])
async def test_failure_events_are_nested_under_delta_event(event_type):
    async def one():
        yield RunEvent(run_id=RUN_ID, seq=1, type=event_type, payload={
            'code': 'MODEL_TIMEOUT', 'message': '超时', 'status': 'failed',
        })

    raw = b''.join([chunk async for chunk in platform_sse(one())])
    parsed = parse_blocks(raw)
    nested = parsed[0]['choices'][0]['delta']['event']
    assert nested['name'] == event_type
    assert nested['type'] == 'error'
    assert nested['code'] == 'MODEL_TIMEOUT'
    assert parsed[-1] == '[DONE]'
