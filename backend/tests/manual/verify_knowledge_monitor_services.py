"""Live-stack smoke check for knowledge indexing and monitoring reports.

Run against a running compose stack (nginx on LANGCHAT_HTTP_PORT, default 8080):

    uv run python -m tests.manual.verify_knowledge_monitor_services

Reads bootstrap admin credentials from the repository root ``.env``; secrets are
never printed. Creates a uniquely named throwaway knowledge base and document,
then removes them again. The knowledge base has no embedding model, so indexing
must honestly report ``pending`` rather than pretending vectors exist.
"""
import sys
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[3]


def read_env() -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = ROOT / '.env'
    if env_file.exists():
        for line in env_file.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, _, value = line.partition('=')
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def envelope(response: httpx.Response) -> dict:
    payload = response.json()
    if payload.get('code') != 'SUCCESS':
        raise AssertionError(f'{response.request.method} {response.request.url.path} '
                             f'-> HTTP {response.status_code} {payload.get("code")}')
    return payload['data']


def main() -> int:
    env = read_env()
    port = env.get('LANGCHAT_HTTP_PORT', '8080')
    base = f'http://127.0.0.1:{port}'
    suffix = uuid4().hex[:8]
    with httpx.Client(base_url=base, timeout=60.0) as http:
        login = http.post('/api/v1/auth/login', json={
            'username': env.get('LANGCHAT_BOOTSTRAP_ADMIN_USERNAME', 'admin'),
            'password': env['LANGCHAT_BOOTSTRAP_ADMIN_PASSWORD'],
        })
        token = envelope(login)['tokenValue']
        headers = {'Authorization': token}

        name = f'pg-smoke-{suffix}'
        assert envelope(http.post('/api/v1/aigc/knowledges', headers=headers, json={
            'name': name, 'visibility': 'PRIVATE',
        })) is True
        listing = envelope(http.get('/api/v1/aigc/knowledges', headers=headers))
        knowledge = next(item for item in listing if item['name'] == name)
        body = ('LangChat PG smoke. ' * 20).encode()
        document = envelope(http.post(
            '/api/v1/aigc/docs/upload', headers=headers,
            data={'knowledgeId': knowledge['id'], 'name': 'smoke.txt', 'enabled': 'true'},
            files={'file': ('smoke.txt', body, 'text/plain')},
        ))
        indexed = envelope(http.post(
            f"/api/v1/core/knowledges/{knowledge['id']}/index", headers=headers,
            json={'docsIds': [document['id']], 'chunkSize': 40, 'overlapSize': 5},
        ))
        segments = envelope(http.get(
            f"/api/v1/core/knowledges/{knowledge['id']}/segments", headers=headers,
            params={'docsId': document['id']},
        ))
        status = envelope(http.get(
            f"/api/v1/core/knowledges/{knowledge['id']}/index-status", headers=headers,
        ))
        assert segments, 'Indexing must persist real segments'
        assert all(segment['contentRevision'] == 1 for segment in segments)
        assert indexed['submittedCount'] == 1 and indexed['failedCount'] == 0, indexed
        assert indexed['taskStatus'] == 'PENDING', indexed
        assert status['docs'][0]['segmentCount'] == len(segments)

        monitor = envelope(http.get(
            '/api/v1/monitor/model-calls/overview', headers=headers,
            params={'windowDays': 7},
        ))
        explore = envelope(http.get('/api/v1/explore/overview', headers=headers))
        market = envelope(http.get('/api/v1/market/agents', headers=headers))
        assert 'callCount' in monitor and 'trend' in monitor
        assert isinstance(explore.get('appCount', 0), int)
        assert isinstance(market, list)

        http.delete(f"/api/v1/aigc/docs/{document['id']}", headers=headers)
        http.delete(f"/api/v1/aigc/knowledges/{knowledge['id']}", headers=headers)
        remaining = envelope(http.get('/api/v1/aigc/knowledges', headers=headers))
        assert knowledge['id'] not in {item['id'] for item in remaining}

    print(f'OK knowledge/monitor smoke on PostgreSQL: kb={knowledge["id"]} '
          f'doc={document["id"]} segments={len(segments)} '
          f'monitorCalls={monitor["callCount"]} marketAgents={len(market)}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
