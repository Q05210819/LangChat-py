"""Skill packages: secure install, immutable versions, file API and the tool loop.

Real SQLite and a real workspace directory are used; only the model upstream is
controlled. Zip traversal, absolute paths, links and size/count limits are exercised
against the actual installer, and the runtime test proves the model can call a skill
tool, read a bundled reference and continue the answer.
"""

import io
import json
import secrets
import stat
import zipfile

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select

import app.files.entities  # noqa: F401  aigc_docs.oss_id references aigc_oss
from app.api.errors import PlatformError
from app.auth.entities import Organization, User, UserRole
from app.auth.principal import Principal
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base, Database
from app.main import create_app
from app.settings import Settings
from app.skills.entities import SkillVersion
from app.skills.service import SkillService
from app.tools.skills import build_skill_registry
from app.tools.types import ToolCall

ORG = 'org_default'
ALICE = Principal(
    kind='USER', subject_id='alice', organization_id=ORG, user_id='alice',
    permissions=frozenset(),
)
BOB = Principal(
    kind='USER', subject_id='bob', organization_id=ORG, user_id='bob',
    permissions=frozenset(),
)
PASSWORD = secrets.token_urlsafe(20)

SKILL_MD = b"""---
name: demo-skill
title: Demo Skill
description: Reads bundled references
version: 1.0.0
license: MIT
tags:
  - demo
  - reference
---
# Demo

Use the reference guide.
"""

GUIDE = b'# Guide\n\nAlpha reference content.\n'


def make_zip(entries, *, symlink=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        if symlink is not None:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, '../outside')
    return buffer.getvalue()


def flatten(nodes):
    paths = {}
    for node in nodes:
        paths[node['path']] = node
        paths.update(flatten(node['children']))
    return paths


@pytest.fixture
async def skill_app(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "skills.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        file_root=tmp_path / 'files',
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            db.add(User(id='alice', organization_id=ORG, username='alice', status=1,
                        password_hash=hash_password(PASSWORD)))
            db.add(User(id='bob', organization_id=ORG, username='bob', status=1,
                        password_hash=hash_password(PASSWORD)))
            # role_ops carries aigc:model:list, needed to create the test model via the API.
            db.add(UserRole(organization_id=ORG, user_id='alice', role_id='role_ops'))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, app


@pytest.fixture
async def skill_db(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "skills.db"}',
        file_root=tmp_path / 'files',
        skill_archive_max_bytes=4096,
        skill_unpacked_max_bytes=1024,
        skill_max_files=2,
    )
    database = Database(settings)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with database.sessions.begin() as session:
        session.add(Organization(id=ORG, name='Default'))
        for user_id in ('alice', 'bob'):
            session.add(User(id=user_id, organization_id=ORG, username=user_id,
                             password_hash='x', status=1))
    service = SkillService(settings, database)
    yield database, service
    await database.close()


async def login(client, username):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def upload(client, headers, data, name='demo.zip', tags=None):
    form = {'tags': tags} if tags else None
    return await client.post(
        '/api/v1/aigc/skills/upload/package', headers=headers,
        files={'file': (name, data, 'application/zip')}, data=form,
    )


async def test_install_package_browse_files_and_edit(skill_app):
    client, app = skill_app
    alice = await login(client, 'alice')
    data = make_zip({
        'demo/SKILL.md': SKILL_MD,
        'demo/references/guide.md': GUIDE,
    })

    response = await upload(client, alice, data, tags='["uploaded"]')
    assert response.status_code == 200, response.text
    skill = response.json()['data']
    assert skill['name'] == 'demo-skill'
    assert skill['title'] == 'Demo Skill'
    assert skill['description'] == 'Reads bundled references'
    assert skill['version'] == '1.0.0'
    assert skill['license'] == 'MIT'
    assert skill['entryFile'] == 'SKILL.md'
    assert skill['enabled'] is True
    assert skill['fileCount'] == 2
    assert skill['packageSize'] == len(data)
    assert json.loads(skill['tags']) == ['demo', 'reference']

    listing = (await client.get('/api/v1/aigc/skills', headers=alice)).json()['data']
    assert [item['id'] for item in listing] == [skill['id']]

    files = (await client.get(
        f'/api/v1/aigc/skills/{skill["id"]}/files', headers=alice,
    )).json()['data']
    nodes = flatten(files)
    assert set(nodes) == {'SKILL.md', 'references', 'references/guide.md'}
    assert nodes['references']['directory'] is True
    assert nodes['references/guide.md']['size'] == len(GUIDE)

    entry = (await client.get(
        f'/api/v1/aigc/skills/{skill["id"]}/file', headers=alice,
        params={'path': 'SKILL.md'},
    )).json()['data']
    # The file API returns the raw stored bytes so the editor round-trips frontmatter;
    # only the model-facing tool strips it.
    assert entry['content'] == SKILL_MD.decode()
    assert entry['binary'] is False

    guide = (await client.get(
        f'/api/v1/aigc/skills/{skill["id"]}/file', headers=alice,
        params={'path': 'references/guide.md'},
    )).json()['data']
    assert guide['content'] == GUIDE.decode()

    updated = await client.put(
        f'/api/v1/aigc/skills/{skill["id"]}/file', headers=alice,
        json={'path': 'references/guide.md', 'content': '# Guide v2\n'},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()['data']['id'] == skill['id']
    guide = (await client.get(
        f'/api/v1/aigc/skills/{skill["id"]}/file', headers=alice,
        params={'path': 'references/guide.md'},
    )).json()['data']
    assert guide['content'] == '# Guide v2\n'

    download = await client.get(
        f'/api/v1/aigc/skills/{skill["id"]}/download', headers=alice,
    )
    assert download.status_code == 200
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        assert sorted(archive.namelist()) == ['SKILL.md', 'references/guide.md']

    toggled = await client.put(
        f'/api/v1/aigc/skills/{skill["id"]}', headers=alice, json={'enabled': False},
    )
    assert toggled.status_code == 200, toggled.text
    detail = (await client.get(
        f'/api/v1/aigc/skills/{skill["id"]}', headers=alice,
    )).json()['data']
    assert detail['enabled'] is False


async def test_rejects_unsafe_or_invalid_packages(skill_app):
    client, app = skill_app
    alice = await login(client, 'alice')

    cases = [
        {'../evil.md': b'x', 'SKILL.md': SKILL_MD},
        {'/etc/passwd': b'x', 'SKILL.md': SKILL_MD},
        {'C:/windows/evil.md': b'x', 'SKILL.md': SKILL_MD},
        {'nested/readme.md': b'no root entry'},
    ]
    for entries in cases:
        response = await upload(client, alice, make_zip(entries))
        assert response.status_code == 400, (entries, response.text)
        assert response.json()['code'] == 'SKILL_PACKAGE_INVALID'

    response = await upload(
        client, alice, make_zip({'SKILL.md': SKILL_MD, 'link.md': b'x'},
                                symlink='link.md'),
    )
    assert response.status_code == 400, response.text
    assert response.json()['code'] == 'SKILL_PACKAGE_INVALID'

    response = await upload(client, alice, make_zip({
        'SKILL.md': SKILL_MD, 'references/guide.md': GUIDE,
    }))
    assert response.status_code == 200, response.text
    skill_id = response.json()['data']['id']

    for path in ('../../secret.txt', '/etc/passwd', 'references/../../escape.md'):
        response = await client.get(
            f'/api/v1/aigc/skills/{skill_id}/file', headers=alice,
            params={'path': path},
        )
        assert response.status_code == 400, (path, response.text)
        assert response.json()['code'] == 'SKILL_PATH_INVALID'

    response = await client.put(
        f'/api/v1/aigc/skills/{skill_id}/file', headers=alice,
        json={'path': '../escape.md', 'content': 'x'},
    )
    assert response.status_code == 400
    assert response.json()['code'] == 'SKILL_PATH_INVALID'


async def test_archive_unpacked_and_file_count_limits(skill_db):
    database, service = skill_db

    too_large = make_zip({'SKILL.md': SKILL_MD, 'blob.bin': secrets.token_bytes(8000)})
    assert len(too_large) > 4096
    async with database.sessions.begin() as session:
        with pytest.raises(PlatformError) as rejected:
            await service.install_package(session, ALICE, too_large)
    assert rejected.value.code == 'SKILL_PACKAGE_TOO_LARGE'

    bomb = make_zip({'SKILL.md': SKILL_MD, 'zeros.bin': b'\0' * 4096})
    assert len(bomb) < 4096
    async with database.sessions.begin() as session:
        with pytest.raises(PlatformError) as rejected:
            await service.install_package(session, ALICE, bomb)
    assert rejected.value.code == 'SKILL_PACKAGE_TOO_LARGE'

    many = make_zip({
        'SKILL.md': SKILL_MD, 'a.txt': b'a', 'b.txt': b'b', 'c.txt': b'c',
    })
    async with database.sessions.begin() as session:
        with pytest.raises(PlatformError) as rejected:
            await service.install_package(session, ALICE, many)
    assert rejected.value.code == 'SKILL_PACKAGE_TOO_MANY_FILES'


async def test_private_skills_are_owner_only_and_org_shared_readable(skill_db):
    database, service = skill_db
    async with database.sessions.begin() as session:
        skill = await service.install_package(
            session, ALICE, make_zip({'SKILL.md': SKILL_MD, 'references/guide.md': GUIDE}),
        )
        version_id = skill.current_version_id

    with pytest.raises(PlatformError) as denied:
        await service.read_skill_document(BOB, version_id, 'SKILL.md')
    assert denied.value.http_status == 403
    with pytest.raises(PlatformError) as denied:
        async with database.sessions.begin() as session:
            await service.read_file(session, BOB, skill.id, 'SKILL.md')
    assert denied.value.http_status == 403

    async with database.sessions.begin() as session:
        await service.update(session, ALICE, skill.id, {'visibility': 'ORG'})
    async with database.sessions.begin() as session:
        content = await service.read_file(session, BOB, skill.id, 'SKILL.md')
    assert '# Demo' in content['content']

    with pytest.raises(PlatformError) as denied:
        async with database.sessions.begin() as session:
            await service.write_file(session, BOB, skill.id, 'SKILL.md', 'hijacked')
    assert denied.value.http_status == 403
    with pytest.raises(PlatformError) as denied:
        async with database.sessions.begin() as session:
            await service.delete(session, BOB, skill.id)
    assert denied.value.http_status == 403


async def test_edit_creates_a_new_immutable_version(skill_db):
    database, service = skill_db
    async with database.sessions.begin() as session:
        skill = await service.install_package(
            session, ALICE, make_zip({'SKILL.md': SKILL_MD, 'references/guide.md': GUIDE}),
        )
        first_version_id = skill.current_version_id

    async with database.sessions.begin() as session:
        edited = await service.write_file(
            session, ALICE, skill.id, 'references/guide.md', '# Guide v2\n',
        )
        second_version_id = edited.current_version_id
    assert second_version_id != first_version_id

    async with database.sessions.begin() as session:
        versions = list(await session.scalars(select(SkillVersion).where(
            SkillVersion.skill_id == skill.id,
        ).order_by(SkillVersion.version_no)))
        assert [version.version_no for version in versions] == [1, 2]
        assert versions[0].id == first_version_id
        assert versions[1].id == second_version_id

    assert 'Alpha reference' in await service.read_skill_document(
        ALICE, first_version_id, 'references/guide.md',
    )
    assert await service.read_skill_document(
        ALICE, second_version_id, 'references/guide.md',
    ) == '# Guide v2\n'

    updated_skill_md = SKILL_MD.replace(b'version: 1.0.0', b'version: 1.1.0') \
        .replace(b'title: Demo Skill', b'title: Demo Skill 2')
    async with database.sessions.begin() as session:
        await service.write_file(session, ALICE, skill.id, 'SKILL.md',
                                 updated_skill_md.decode())
    async with database.sessions.begin() as session:
        refreshed = await service.load_visible(session, ALICE, skill.id)
        assert refreshed.version == '1.1.0'
        assert refreshed.title == 'Demo Skill 2'
        assert refreshed.current_version_id not in (first_version_id, second_version_id)


async def test_tool_registry_reads_skill_and_validates_arguments(skill_db):
    database, service = skill_db
    async with database.sessions.begin() as session:
        skill = await service.install_package(
            session, ALICE, make_zip({'SKILL.md': SKILL_MD, 'references/guide.md': GUIDE}),
        )
        pairs = await service.for_run(session, ALICE, [skill.id])
    registry = build_skill_registry(ALICE, service, pairs)
    specs = registry.specs()
    assert [spec.name for spec in specs] == ['demo-skill']
    assert specs[0].parameters['properties']['path']['type'] == 'string'

    result = await registry.execute(
        ToolCall(id='call-1', name='demo-skill', arguments='{"path": "references/guide.md"}'),
        timeout_seconds=5,
    )
    assert result.status == 'completed'
    assert 'Alpha reference' in result.content

    entry = await registry.execute(
        ToolCall(id='call-2', name='demo-skill', arguments='{}'), timeout_seconds=5,
    )
    assert entry.status == 'completed'
    assert entry.content.startswith('# Demo')

    invalid = await registry.execute(
        ToolCall(id='call-3', name='demo-skill', arguments='{"path": 1}'),
        timeout_seconds=5,
    )
    assert invalid.status == 'failed'
    assert '参数' in invalid.content

    unknown = await registry.execute(
        ToolCall(id='call-4', name='nope', arguments='{}'), timeout_seconds=5,
    )
    assert unknown.status == 'failed'
    assert '工具' in unknown.content


class ToolUpstream:
    """First model turn asks for the skill tool; the second answers with its content."""

    def __init__(self, tool_name):
        self.tool_name = tool_name
        self.chat_requests = []

    async def __call__(self, request):
        body = json.loads(request.content)
        self.chat_requests.append(body)
        if len(self.chat_requests) == 1:
            events = [
                {'choices': [{'index': 0, 'delta': {'role': 'assistant'},
                              'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {'tool_calls': [{
                    'index': 0,
                    'id': 'call-skill-1',
                    'type': 'function',
                    'function': {
                        'name': self.tool_name,
                        'arguments': json.dumps({'path': 'references/guide.md'}),
                    },
                }]}, 'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}]},
            ]
        else:
            events = [
                {'choices': [{'index': 0, 'delta': {'role': 'assistant'},
                              'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {'content': '已读取技能文档'},
                              'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]},
            ]
        payload = ''.join(
            f'data: {json.dumps(event, ensure_ascii=False)}\n\n' for event in events
        ) + 'data: [DONE]\n\n'
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'}, content=payload.encode(),
        )


def parse_events(raw):
    events = []
    for block in raw.split('\n\n'):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith('data:') and line[5:].strip() != '[DONE]':
                events.append(json.loads(line[5:].strip()))
    return events


async def test_run_executes_skill_tool_and_continues(skill_app):
    client, app = skill_app
    alice = await login(client, 'alice')
    response = await upload(client, alice, make_zip({
        'SKILL.md': SKILL_MD, 'references/guide.md': GUIDE,
    }))
    assert response.status_code == 200, response.text
    skill = response.json()['data']

    model = await client.post('/api/v1/aigc/models', headers=alice, json={
        'name': '对话模型', 'type': 'CHAT', 'provider': 'OPENAI_COMPATIBLE',
        'model': 'test-chat', 'baseUrl': 'http://model.test/v1', 'apiKey': 'sk-test',
        'contextWindow': 8192, 'maxToken': 512,
    })
    assert model.status_code == 200, model.text
    listing = (await client.get('/api/v1/aigc/models', headers=alice)).json()['data']
    model_id = next(item['id'] for item in listing if item['name'] == '对话模型')

    agent = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': '技能智能体', 'status': 'ENABLED', 'visibility': 'PRIVATE',
        'reasoningModelId': model_id, 'skillIds': [skill['id']],
    })
    assert agent.status_code == 200, agent.text
    agents = (await client.get('/api/v1/aigc/agents', headers=alice)).json()['data']
    agent_id = next(item['id'] for item in agents if item['agentName'] == '技能智能体')

    upstream = ToolUpstream('demo-skill')
    app.state.run_service.client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(upstream),
    )

    response = await client.post('/api/v1/chat/completions', headers=alice, json={
        'agentId': agent_id,
        'messages': [{'role': 'user', 'content': '请读取技能参考并回答'}],
        'stream': True,
    })
    assert response.status_code == 200, response.text
    events = parse_events(response.text)
    tool_events = [
        event['choices'][0]['delta']['event'] for event in events
        if 'event' in event['choices'][0]['delta']
        and event['choices'][0]['delta']['event'].get('type') == 'tool'
    ]
    before = [event for event in tool_events if event['name'] == 'tool.before']
    executed = [event for event in tool_events if event['name'] == 'tool.executed']
    assert len(before) == 1 and len(executed) == 1
    assert before[0]['status'] == 'running'
    assert before[0]['tool_name'] == 'demo-skill'
    assert 'references/guide.md' in before[0]['arguments']
    assert before[0]['request_id']
    assert executed[0]['status'] == 'completed'
    assert executed[0]['failed'] is False
    assert 'Alpha reference' in executed[0]['result']
    assert executed[0]['request_id'] == before[0]['request_id']

    deltas = [
        event['choices'][0]['delta'].get('content') for event in events
        if event['choices'][0]['delta'].get('content')
    ]
    assert '已读取技能文档' in ''.join(deltas)

    assert len(upstream.chat_requests) == 2
    tools = upstream.chat_requests[0].get('tools') or []
    assert tools[0]['function']['name'] == 'demo-skill'
    second = upstream.chat_requests[1]['messages']
    assert second[-1]['role'] == 'tool'
    assert second[-1]['tool_call_id'] == 'call-skill-1'
    assert 'Alpha reference' in second[-1]['content']
    assert any(
        message.get('tool_calls') for message in second if message['role'] == 'assistant'
    )
