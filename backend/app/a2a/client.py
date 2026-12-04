"""Pinned A2A v1.0 HTTP+JSON client.

Binding used by M3 (no push webhook, no streaming):

* ``GET  {cardUrl}``                      -> Agent Card
* ``POST {interfaceUrl}/message:send``    -> Message or Task
* ``GET  {interfaceUrl}/tasks/{taskId}``  -> Task (poll while non-terminal)

Every request carries ``A2A-Version: 1.0``. Non-terminal tasks are polled inside the
caller's timeout budget; exhausting it is an explicit failure. A completed task with no
content is also a failure: the client never reports an empty success.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from app.a2a.card import AgentCard, parse_agent_card
from app.api.errors import PlatformError
from app.settings import Settings
from app.tools.outbound import OutboundClient

A2A_VERSION = '1.0'
TERMINAL_STATES = frozenset({'completed', 'failed', 'canceled', 'cancelled', 'rejected'})
NON_TERMINAL_STATES = frozenset({'submitted', 'working'})

_TRANSLATE = {
    'CONNECTOR_AUTH_FAILED': 'A2A_AUTH_FAILED',
    'CONNECTOR_TIMEOUT': 'A2A_TIMEOUT',
    'CONNECTOR_SSRF_BLOCKED': 'A2A_SSRF_BLOCKED',
    'CONNECTOR_REDIRECT_BLOCKED': 'A2A_REDIRECT_BLOCKED',
    'CONNECTOR_TLS_ERROR': 'A2A_TLS_ERROR',
    'CONNECTOR_DNS_FAILED': 'A2A_DNS_FAILED',
    'CONNECTOR_RESPONSE_TOO_LARGE': 'A2A_RESPONSE_TOO_LARGE',
    'CONNECTOR_HTTP_ERROR': 'A2A_HTTP_ERROR',
    'CONNECTOR_UNREACHABLE': 'A2A_UNREACHABLE',
}


def _a2a_error(exc: PlatformError) -> PlatformError:
    code = _TRANSLATE.get(exc.code)
    if code is None:
        return exc
    return PlatformError(code, exc.message, exc.http_status)


@dataclass(frozen=True)
class A2AResult:
    task_id: str | None
    state: str
    text: str
    raw: dict[str, Any]


def _parts_text(parts: Any) -> str:
    if not isinstance(parts, list):
        return ''
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get('kind') not in (None, 'text') and part.get('type') not in (None, 'text'):
            continue
        text = part.get('text')
        if isinstance(text, str):
            chunks.append(text)
    return '\n'.join(chunk for chunk in chunks if chunk)


def _message_text(message: Any) -> str:
    return _parts_text(message.get('parts')) if isinstance(message, dict) else ''


def _task_text(task: dict[str, Any]) -> str:
    chunks: list[str] = []
    for artifact in task.get('artifacts') or []:
        if isinstance(artifact, dict):
            text = _parts_text(artifact.get('parts'))
            if text:
                chunks.append(text)
    if chunks:
        return '\n'.join(chunks)
    status = task.get('status')
    if isinstance(status, dict):
        return _message_text(status.get('message'))
    return ''


class A2AClient:
    def __init__(self, settings: Settings, outbound: OutboundClient):
        self.settings = settings
        self.outbound = outbound

    async def _request(self, method: str, url: str, **kwargs):
        try:
            return await self.outbound.request(method, url, **kwargs)
        except PlatformError as exc:
            raise _a2a_error(exc) from exc

    def _headers(self, credential: str | None) -> dict[str, str]:
        headers = {'A2A-Version': A2A_VERSION, 'Accept': 'application/json'}
        if credential:
            headers['Authorization'] = f'Bearer {credential}'
        return headers

    async def fetch_card(
        self, card_url: str, *, credential: str | None = None,
        timeout_seconds: float | None = None,
    ) -> AgentCard:
        response = await self._request(
            'GET', card_url, headers=self._headers(credential),
            timeout_seconds=timeout_seconds,
        )
        if response.json is None:
            raise PlatformError('A2A_CARD_INVALID', 'Agent Card 不是合法 JSON', 400)
        return parse_agent_card(response.json)

    async def send(
        self, interface_url: str, *, text: str, skill_id: str | None = None,
        credential: str | None = None, timeout_seconds: float | None = None,
    ) -> A2AResult:
        timeout = timeout_seconds or self.settings.connector_timeout_seconds
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        body: dict[str, Any] = {
            'message': {
                'role': 'user',
                'parts': [{'kind': 'text', 'text': text}],
            },
        }
        if skill_id:
            body['message']['metadata'] = {'skillId': skill_id}
        response = await self._request(
            'POST', f'{interface_url.rstrip("/")}/message:send',
            headers={**self._headers(credential), 'Content-Type': 'application/json'},
            json_body=body, timeout_seconds=timeout,
        )
        payload = response.json
        if not isinstance(payload, dict):
            raise PlatformError('A2A_INVALID_RESPONSE', 'A2A 响应不是 JSON 对象', 502)
        if isinstance(payload.get('error'), dict):
            raise PlatformError('A2A_REMOTE_ERROR', 'A2A 远端返回错误', 502)
        if isinstance(payload.get('result'), dict):
            payload = payload['result']

        if isinstance(payload.get('message'), dict):
            content = _message_text(payload['message'])
            if not content:
                raise PlatformError('A2A_EMPTY_RESULT', 'A2A 返回空消息', 502)
            return A2AResult(None, 'completed', content, payload)

        task = payload.get('task') if isinstance(payload.get('task'), dict) else payload
        if not isinstance(task, dict):
            raise PlatformError('A2A_INVALID_RESPONSE', 'A2A 响应缺少 task/message', 502)
        task_id = task.get('id')
        while True:
            state = self._state(task)
            if state == 'completed':
                content = _task_text(task)
                if not content:
                    raise PlatformError('A2A_EMPTY_RESULT', 'A2A 任务完成但无内容', 502)
                return A2AResult(str(task_id) if task_id else None, state, content, task)
            if state in {'failed', 'canceled', 'cancelled', 'rejected'}:
                raise PlatformError('A2A_TASK_FAILED', f'A2A 任务结束状态 {state}', 502)
            if state == 'input-required':
                raise PlatformError('A2A_TASK_INPUT_REQUIRED', 'A2A 任务需要用户输入', 502)
            if state not in NON_TERMINAL_STATES:
                raise PlatformError('A2A_INVALID_RESPONSE', f'A2A 未知任务状态 {state}', 502)
            if not task_id:
                raise PlatformError('A2A_INVALID_RESPONSE', 'A2A 非终态任务缺少 id', 502)
            if loop.time() >= deadline:
                raise PlatformError('A2A_TIMEOUT', 'A2A 任务在超时预算内未完成', 504)
            await asyncio.sleep(min(self.settings.a2a_poll_interval_seconds, 1.0))
            response = await self._request(
                'GET',
                f'{interface_url.rstrip("/")}/tasks/{quote(str(task_id), safe="")}',
                headers=self._headers(credential),
                timeout_seconds=max(0.1, deadline - loop.time()),
            )
            polled = response.json
            if not isinstance(polled, dict):
                raise PlatformError('A2A_INVALID_RESPONSE', 'A2A 任务响应不是 JSON 对象', 502)
            if isinstance(polled.get('result'), dict):
                polled = polled['result']
            task = polled.get('task') if isinstance(polled.get('task'), dict) else polled
            if not isinstance(task, dict):
                raise PlatformError('A2A_INVALID_RESPONSE', 'A2A 任务响应缺少 task', 502)

    @staticmethod
    def _state(task: dict[str, Any]) -> str:
        status = task.get('status')
        if isinstance(status, dict):
            state = status.get('state')
        else:
            state = task.get('state')
        if not isinstance(state, str) or not state.strip():
            raise PlatformError('A2A_INVALID_RESPONSE', 'A2A 任务缺少状态', 502)
        return state.strip().lower()
