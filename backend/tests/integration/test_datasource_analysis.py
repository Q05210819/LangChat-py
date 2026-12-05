"""Datasource management and natural-language analysis over a real (SQLite) database.

The analysis stream talks to a controlled model upstream (httpx MockTransport) but the
SQL really executes against a SQLite file, the datasource password is really encrypted and
the structure/catalog endpoints really read persisted rows. PostgreSQL, MySQL, Oracle and
SQL Server connections remain pending a live server; their unsupported-driver path is
asserted honestly instead of being faked.
"""

import json
import secrets
import sqlite3

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select

import app.analysis.entities  # noqa: F401  registers aigc_datasource for create_all
from app.analysis.entities import Datasource
from app.auth.credentials import EncryptedSecret
from app.auth.entities import Credential, Organization, User, UserRole
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.main import create_app
from app.settings import Settings

PASSWORD = secrets.token_urlsafe(20)

STRUCTURE = {
    'tables': [
        {
            'tableName': '用户',
            'sourceTableName': 'users',
            'tableComment': '演示用户',
            'imported': True,
            'enabled': True,
            'columns': [
                {'name': '编号', 'originalName': 'id', 'type': 'INTEGER',
                 'comment': '', 'primaryKey': True, 'nullable': False},
                {'name': '姓名', 'originalName': 'name', 'type': 'TEXT',
                 'comment': '登录名', 'primaryKey': False, 'nullable': False},
                {'name': '分数', 'originalName': 'score', 'type': 'REAL',
                 'comment': '绩效分', 'primaryKey': False, 'nullable': True},
            ],
        },
    ],
}


class AnalysisUpstream:
    """First model turn asks for a query, the second writes the summary."""

    def __init__(self):
        self.chat_requests: list[dict] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.chat_requests.append(body)
        if len(self.chat_requests) == 1:
            arguments = json.dumps({
                'sql': 'SELECT name, score FROM users ORDER BY score DESC',
                'title': '用户分数',
                'chartType': 'bar',
            }, ensure_ascii=False)
            events = [
                {'choices': [{'index': 0, 'delta': {'role': 'assistant'},
                              'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {'tool_calls': [{
                    'index': 0, 'id': 'call_1', 'type': 'function',
                    'function': {'name': 'query_data', 'arguments': arguments},
                }]}, 'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}]},
            ]
        else:
            events = [
                {'choices': [{'index': 0, 'delta': {'role': 'assistant'},
                              'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {'content': '分数最高的是 Alice。'},
                              'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]},
            ]
        payload = ''.join(
            f'data: {json.dumps(event, ensure_ascii=False)}\n\n' for event in events
        ) + 'data: [DONE]\n\n'
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'}, content=payload.encode(),
        )


def make_demo_db(path):
    connection = sqlite3.connect(path)
    connection.executescript(
        '''
        CREATE TABLE users (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            score REAL
        );
        INSERT INTO users (id, name, score) VALUES
            (1, 'Alice', 91.5), (2, 'Bob', 78.0), (3, 'Cara', 88.25);
        ''',
    )
    connection.commit()
    connection.close()


@pytest.fixture
async def analysis_app(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "analysis.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        file_root=tmp_path / 'files',
    )
    app = create_app(settings)
    demo_db = tmp_path / 'demo.db'
    make_demo_db(demo_db)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            for username, role_id in (('alice', 'role_user'), ('analyst', 'role_analyst')):
                user = User(organization_id='org_default', username=username, status=1,
                            password_hash=hash_password(PASSWORD))
                db.add(user)
                await db.flush()
                db.add(UserRole(organization_id='org_default', user_id=user.id, role_id=role_id))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, app, demo_db


async def login(client, username):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def create_model(client, headers):
    response = await client.post('/api/v1/aigc/models', headers=headers, json={
        'name': '分析模型', 'type': 'CHAT', 'provider': 'OPENAI_COMPATIBLE',
        'model': 'test-chat', 'baseUrl': 'http://model.test/v1', 'apiKey': 'sk-test',
        'contextWindow': 8192, 'maxToken': 512,
    })
    assert response.status_code == 200, response.text
    listing = (await client.get('/api/v1/aigc/models', headers=headers)).json()['data']
    return next(item for item in listing if item['name'] == '分析模型')


async def create_datasource(client, headers, **overrides):
    payload = {
        'name': '演示库', 'dbType': 'POSTGRESQL', 'host': '127.0.0.1', 'port': 5432,
        'databaseName': 'demo', 'username': 'readonly', 'password': 's3cret',
        'schemaName': 'public', 'remark': '演示数据源', 'enabled': True,
    }
    payload.update(overrides)
    response = await client.post('/api/v1/datasources', headers=headers, json=payload)
    assert response.status_code == 200, response.text
    listing = (await client.get('/api/v1/datasources', headers=headers)).json()['data']
    return next(item for item in listing if item['name'] == payload['name'])


async def insert_sqlite_datasource(app, demo_db, *, enabled=True, structure=STRUCTURE):
    async with app.state.database.sessions.begin() as db:
        row = Datasource(
            organization_id='org_default',
            name='SQLite 演示库',
            db_type='SQLITE',
            url=str(demo_db),
            enabled=enabled,
            structure_json=json.dumps(structure, ensure_ascii=False),
        )
        db.add(row)
        await db.flush()
        return row.id


def parse_sse(raw: str) -> list[dict]:
    events = []
    for block in raw.split('\n\n'):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith('data:') and line[5:].strip() != '[DONE]':
                events.append(json.loads(line[5:].strip()))
    return events


def custom_events(chunks: list[dict]) -> list[dict]:
    events = []
    for chunk in chunks:
        delta = chunk['choices'][0].get('delta') or {}
        event = delta.get('event')
        if event:
            events.append(event)
    return events


async def test_datasource_crud_encrypts_password_and_hides_other_organizations(analysis_app):
    client, app, _ = analysis_app
    admin = await login(client, 'admin')

    created = await create_datasource(client, admin)
    assert created['password'] == ''
    assert created['dbType'] == 'POSTGRESQL'
    assert created['databaseName'] == 'demo'
    assert created['structureJson'] == ''

    async with app.state.database.sessions() as db:
        credential = await db.scalar(select(Credential).where(
            Credential.purpose == f'datasource:{created["id"]}',
        ))
        assert credential is not None
        assert credential.ciphertext != 's3cret'
        assert 's3cret' not in credential.ciphertext
        decrypted = app.state.datasource_service.credentials.decrypt(
            EncryptedSecret(credential.ciphertext, credential.key_version),
        )
        assert decrypted == 's3cret'

    updated = await client.put(
        f'/api/v1/datasources/{created["id"]}', headers=admin,
        json={'name': '演示库-改', 'remark': '新备注'},
    )
    assert updated.status_code == 200, updated.text
    detail = (await client.get(
        f'/api/v1/datasources/{created["id"]}', headers=admin,
    )).json()['data']
    assert detail['name'] == '演示库-改'
    assert detail['remark'] == '新备注'

    # Omitting the password keeps the stored credential; supplying one rotates it.
    async with app.state.database.sessions() as db:
        credential = await db.scalar(select(Credential).where(
            Credential.purpose == f'datasource:{created["id"]}',
        ))
        assert credential is not None
        first_ciphertext = credential.ciphertext
    await client.put(
        f'/api/v1/datasources/{created["id"]}', headers=admin, json={'remark': '再改'},
    )
    async with app.state.database.sessions() as db:
        credential = await db.scalar(select(Credential).where(
            Credential.purpose == f'datasource:{created["id"]}',
        ))
        assert credential.ciphertext == first_ciphertext

    await client.put(
        f'/api/v1/datasources/{created["id"]}', headers=admin,
        json={'password': 'rotated-secret'},
    )
    async with app.state.database.sessions() as db:
        credential = await db.scalar(select(Credential).where(
            Credential.purpose == f'datasource:{created["id"]}',
        ))
        assert app.state.datasource_service.credentials.decrypt(
            EncryptedSecret(credential.ciphertext, credential.key_version),
        ) == 'rotated-secret'

    # A row owned by another organization never appears in this organization's list.
    async with app.state.database.sessions.begin() as db:
        db.add(Organization(id='org_other', name='Other'))
        await db.flush()
        db.add(Datasource(
            organization_id='org_other', name='别家数据源', db_type='POSTGRESQL',
            host='10.0.0.1', port=5432, database_name='other', username='u',
        ))
    listing = (await client.get('/api/v1/datasources', headers=admin)).json()['data']
    assert [item['name'] for item in listing] == ['演示库-改']

    deleted = await client.delete(
        f'/api/v1/datasources/{created["id"]}', headers=admin,
    )
    assert deleted.status_code == 200, deleted.text
    assert (await client.get('/api/v1/datasources', headers=admin)).json()['data'] == []
    async with app.state.database.sessions() as db:
        assert await db.scalar(select(Credential).where(
            Credential.purpose == f'datasource:{created["id"]}',
        )) is None


async def test_datasource_writes_require_the_datasource_permission(analysis_app):
    client, _, _ = analysis_app
    alice = await login(client, 'alice')
    analyst = await login(client, 'analyst')

    forbidden = await client.post('/api/v1/datasources', headers=alice, json={
        'name': '越权库', 'dbType': 'POSTGRESQL', 'host': '127.0.0.1',
        'port': 5432, 'databaseName': 'x', 'username': 'u',
    })
    assert forbidden.status_code == 403
    assert forbidden.json()['code'] == 'AUTH_403'

    created = await client.post('/api/v1/datasources', headers=analyst, json={
        'name': '分析师库', 'dbType': 'POSTGRESQL', 'host': '127.0.0.1',
        'port': 5432, 'databaseName': 'x', 'username': 'u',
    })
    assert created.status_code == 200, created.text
    # Reads stay open to every authenticated member.
    assert (await client.get('/api/v1/datasources', headers=alice)).status_code == 200


async def test_structure_roundtrip_catalog_and_validation(analysis_app):
    client, _, _ = analysis_app
    admin = await login(client, 'admin')
    alice = await login(client, 'alice')
    created = await create_datasource(client, admin)

    invalid = await client.put(
        f'/api/v1/datasources/{created["id"]}/structure', headers=admin,
        json={'structureJson': '{not json'},
    )
    assert invalid.status_code == 400
    assert invalid.json()['code'] == 'COMMON_400'

    wrong_shape = await client.put(
        f'/api/v1/datasources/{created["id"]}/structure', headers=admin,
        json={'structureJson': json.dumps({'tables': 'nope'})},
    )
    assert wrong_shape.status_code == 400

    saved_text = json.dumps(STRUCTURE, ensure_ascii=False)
    saved = await client.put(
        f'/api/v1/datasources/{created["id"]}/structure', headers=admin,
        json={'structureJson': saved_text},
    )
    assert saved.status_code == 200, saved.text
    fetched = (await client.get(
        f'/api/v1/datasources/{created["id"]}/structure', headers=admin,
    )).json()['data']
    assert json.loads(fetched['structureJson']) == STRUCTURE

    catalog = (await client.get(
        '/api/v1/core/data-analysis/catalog', headers=alice,
    )).json()['data']
    assert len(catalog) == 1
    item = catalog[0]
    assert item['datasourceId'] == created['id']
    assert item['datasourceName'] == '演示库'
    assert item['dbType'] == 'POSTGRESQL'
    assert item['tables'] == [{
        'name': '用户', 'sourceName': 'users', 'comment': '演示用户', 'columnCount': 3,
    }]

    disabled_table = json.loads(saved_text)
    disabled_table['tables'][0]['enabled'] = False
    await client.put(
        f'/api/v1/datasources/{created["id"]}/structure', headers=admin,
        json={'structureJson': json.dumps(disabled_table, ensure_ascii=False)},
    )
    catalog = (await client.get(
        '/api/v1/core/data-analysis/catalog', headers=alice,
    )).json()['data']
    # A datasource with no imported+enabled table is not offered at all.
    assert catalog == []

    await client.put(
        f'/api/v1/datasources/{created["id"]}', headers=admin, json={'enabled': False},
    )
    catalog = (await client.get(
        '/api/v1/core/data-analysis/catalog', headers=alice,
    )).json()['data']
    assert catalog == []


async def test_connection_test_reports_missing_driver_honestly(analysis_app, monkeypatch):
    client, _, _ = analysis_app
    admin = await login(client, 'admin')
    monkeypatch.setattr(
        'app.analysis.drivers.importlib.util.find_spec', lambda name: None,
    )
    response = await client.post('/api/v1/datasources/test', headers=admin, json={
        'dbType': 'MYSQL', 'host': '127.0.0.1', 'port': 3306,
        'databaseName': 'demo', 'username': 'readonly', 'password': 'secret',
    })
    assert response.status_code == 503
    assert response.json()['code'] == 'ANALYSIS_DRIVER_UNAVAILABLE'

    unsupported = await client.post('/api/v1/datasources/test', headers=admin, json={
        'dbType': 'MONGODB', 'host': '127.0.0.1', 'databaseName': 'demo',
        'username': 'readonly', 'password': 'secret',
    })
    assert unsupported.status_code == 400
    assert unsupported.json()['code'] == 'ANALYSIS_DRIVER_UNSUPPORTED'


async def test_analysis_stream_queries_real_data_and_emits_table_and_chart(analysis_app):
    client, app, demo_db = analysis_app
    admin = await login(client, 'admin')
    alice = await login(client, 'alice')
    model = await create_model(client, admin)
    datasource_id = await insert_sqlite_datasource(app, demo_db)

    upstream = AnalysisUpstream()
    app.state.analysis_service.client_factory = (
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    )

    response = await client.post(
        '/api/v1/core/data-analysis/chat/stream', headers=alice, json={
            'datasourceId': datasource_id,
            'modelId': model['id'],
            'question': '按分数从高到低展示用户',
            'tableNames': ['users'],
        },
    )
    assert response.status_code == 200, response.text
    chunks = parse_sse(response.text)
    events = custom_events(chunks)
    names = [event['name'] for event in events]

    assert any(
        chunk['choices'][0]['delta'].get('role') == 'assistant' for chunk in chunks
    )
    assert 'tool.before' in names
    assert 'tool.executed' in names
    assert 'analysis.table' in names
    assert 'analysis.echart' in names
    # message.stop is a finish_reason on the chunk, not a custom delta event.
    assert any(
        chunk['choices'][0].get('finish_reason') == 'stop' for chunk in chunks
    )

    table = next(event for event in events if event['name'] == 'analysis.table')
    assert table['title'] == '用户分数'
    assert table['sql'] == 'SELECT name, score FROM users ORDER BY score DESC'
    assert table['row_count'] == 3
    assert table['columns'] == ['name', 'score']
    assert [row['name'] for row in table['rows']] == ['Alice', 'Cara', 'Bob']

    chart = next(event for event in events if event['name'] == 'analysis.echart')
    assert chart['chart_type'] == 'bar'
    assert chart['option']['xAxis']['data'] == ['Alice', 'Cara', 'Bob']
    assert chart['option']['series'][0]['data'] == [91.5, 88.25, 78.0]

    text = ''.join(
        chunk['choices'][0]['delta'].get('content', '') for chunk in chunks
    )
    assert '分数最高的是 Alice。' in text

    # The model was told which tools and physical tables it may use.
    first = upstream.chat_requests[0]
    tool_names = {tool['function']['name'] for tool in first['tools']}
    assert {'query_data', 'inspect_selected_tables', 'get_current_time'} <= tool_names
    assert 'users' in first['messages'][0]['content']

    # The query result was fed back as a tool message before the summary turn.
    second = upstream.chat_requests[1]
    tool_messages = [m for m in second['messages'] if m['role'] == 'tool']
    assert tool_messages and json.loads(tool_messages[0]['content'])['rowCount'] == 3


async def test_analysis_stream_rejects_tables_that_are_not_imported_or_enabled(analysis_app):
    client, app, demo_db = analysis_app
    admin = await login(client, 'admin')
    alice = await login(client, 'alice')
    model = await create_model(client, admin)
    datasource_id = await insert_sqlite_datasource(app, demo_db)

    response = await client.post(
        '/api/v1/core/data-analysis/chat/stream', headers=alice, json={
            'datasourceId': datasource_id, 'modelId': model['id'],
            'question': '查订单', 'tableNames': ['orders'],
        },
    )
    assert response.status_code == 400
    assert response.json()['code'] == 'COMMON_400'
    assert '未导入或未启用' in response.json()['message']


async def test_analysis_stream_rejects_a_disabled_datasource(analysis_app):
    client, app, demo_db = analysis_app
    admin = await login(client, 'admin')
    alice = await login(client, 'alice')
    model = await create_model(client, admin)
    datasource_id = await insert_sqlite_datasource(app, demo_db, enabled=False)

    response = await client.post(
        '/api/v1/core/data-analysis/chat/stream', headers=alice, json={
            'datasourceId': datasource_id, 'modelId': model['id'],
            'question': '查用户', 'tableNames': ['users'],
        },
    )
    assert response.status_code == 400
    assert '数据源不存在或已停用' in response.json()['message']
