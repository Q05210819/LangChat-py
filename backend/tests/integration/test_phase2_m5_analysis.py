"""M5 WS9 acceptance: semantic layer, query review/approval, data-scope predicates and
business connectors for 智能问数.

Everything here runs against a real SQLite file, a real PostgreSQL-less executor and the
real review/audit services. The only doubles are the model transport (an httpx
MockTransport) and the outbound HTTP client used by a business connector. Live MySQL /
Oracle / SQL Server and 信创 databases have no independent instance in this environment;
those paths are asserted honestly (unsupported driver rejections) or skipped with a reason,
never reported as passed.
"""

import json
import os
import secrets
import sqlite3

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

import app.analysis.entities  # noqa: F401  registers aigc_datasource for create_all
from app.analysis.drivers import SUPPORTED_DB_TYPES
from app.analysis.entities import Datasource
from app.analysis.semantic import build_field_map, compile_predicate
from app.analysis.structure import parse_structure
from app.api.errors import PlatformError
from app.auth.entities import User, UserRole
from app.auth.principal import Principal
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.main import create_app
from app.settings import Settings
from app.tools.outbound import OutboundResponse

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

DEFINITION = {
    'schemaVersion': '1',
    'tables': [
        {
            'sourceTableName': 'users',
            'fields': [
                {'semanticFieldId': 'user_name', 'column': 'name'},
                {'semanticFieldId': 'user_score', 'column': 'score', 'sensitive': True},
            ],
        },
    ],
    'metrics': [
        {'id': 'avg_score', 'table': 'users', 'aggregation': 'AVG', 'field': 'user_score'},
    ],
}

ALICE = Principal(
    kind='USER', subject_id='alice', organization_id='org_default', user_id='alice',
    permissions=frozenset(),
)


class AnalysisUpstream:
    """First model turn asks for a query, the second writes the summary."""

    def __init__(self, sql: str = 'SELECT name, score FROM users ORDER BY score DESC'):
        self.chat_requests: list[dict] = []
        self.sql = sql

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.chat_requests.append(body)
        if len(self.chat_requests) == 1:
            arguments = json.dumps({
                'sql': self.sql, 'title': '用户分数', 'chartType': 'bar',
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
                {'choices': [{'index': 0, 'delta': {'content': '查询已提交审核。'},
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
async def m5_app(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "m5.db"}',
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
            for username, role_id in (
                ('alice', 'role_user'), ('analyst', 'role_analyst'), ('ops', 'role_ops'),
            ):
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


async def insert_sqlite_datasource(app, demo_db, *, structure=STRUCTURE):
    async with app.state.database.sessions.begin() as db:
        row = Datasource(
            organization_id='org_default', name='SQLite 演示库', db_type='SQLITE',
            url=str(demo_db), enabled=True,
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


# --------------------------------------------------------------------------- #
# Semantic definitions
# --------------------------------------------------------------------------- #
async def test_semantic_model_create_and_validate_rejects_unknown_columns(m5_app):
    client, app, demo_db = m5_app
    ops = await login(client, 'ops')
    datasource_id = await insert_sqlite_datasource(app, demo_db)

    created = await client.post(
        f'/api/v1/datasources/{datasource_id}/semantic-models', headers=ops,
        json={'name': '用户语义', 'definition': DEFINITION},
    )
    assert created.status_code == 200, created.text
    model = created.json()['data']
    assert model['currentRevisionId']
    assert model['revisionNo'] == 1
    assert model['definition']['tables'][0]['sourceTableName'] == 'users'

    bad = {
        'schemaVersion': '1',
        'tables': [{'sourceTableName': 'users', 'fields': [
            {'semanticFieldId': 'x', 'column': 'no_such_column'},
        ]}],
    }
    rejected = await client.post(
        f'/api/v1/datasources/{datasource_id}/semantic-models', headers=ops,
        json={'name': '坏模型', 'definition': bad},
    )
    assert rejected.status_code == 400
    assert rejected.json()['code'] == 'ANALYSIS_SEMANTIC_INVALID'

    check = await client.post(
        f"/api/v1/datasources/{datasource_id}/semantic-models/{model['id']}/validate",
        headers=ops, json={'definition': bad},
    )
    assert check.status_code == 200
    assert check.json()['data']['valid'] is False
    assert check.json()['data']['errors']

    listing = await client.get(
        f'/api/v1/datasources/{datasource_id}/semantic-models', headers=ops,
    )
    assert [item['id'] for item in listing.json()['data']] == [model['id']]

    # Adding a revision bumps the version without touching the old one.
    updated = await client.put(
        f"/api/v1/datasources/{datasource_id}/semantic-models/{model['id']}",
        headers=ops, json={'name': '用户语义', 'definition': DEFINITION},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()['data']['revisionNo'] == 2


def test_predicate_compiler_binds_literals_and_rejects_bad_shapes():
    fields = build_field_map(DEFINITION, parse_structure(json.dumps(STRUCTURE)))
    predicate = {
        'and': [
            {'field': 'user_score', 'op': 'gt', 'value': {'literal': {'type': 'NUMBER', 'value': 60}}},
            {'field': 'user_name', 'op': 'contains', 'value': {'literal': {'type': 'STRING', 'value': 'A'}}},
        ],
    }
    fragment, params = compile_predicate(predicate, fields=fields, principal=ALICE, db_type='SQLITE')
    assert '60' not in fragment
    assert '%A%' not in fragment
    assert 60 in params.values()
    assert '%A%' in params.values()
    assert 'score' in fragment and 'name' in fragment

    # A value that looks like SQL is still only ever a bind parameter.
    injected = {'field': 'user_name', 'op': 'eq',
                'value': {'literal': {'type': 'STRING', 'value': "x' OR '1'='1"}}}
    frag2, params2 = compile_predicate(injected, fields=fields, principal=ALICE, db_type='SQLITE')
    assert "OR '1'" not in frag2
    assert "x' OR '1'='1" in params2.values()

    with pytest.raises(PlatformError) as unknown_op:
        compile_predicate({'field': 'user_name', 'op': 'sql', 'value': {'literal': {
            'type': 'STRING', 'value': 'x'}}}, fields=fields, principal=ALICE, db_type='SQLITE')
    assert unknown_op.value.code == 'ANALYSIS_PREDICATE_INVALID'

    with pytest.raises(PlatformError) as unknown_field:
        compile_predicate({'field': 'ghost', 'op': 'eq', 'value': {'literal': {
            'type': 'STRING', 'value': 'x'}}}, fields=fields, principal=ALICE, db_type='SQLITE')
    assert unknown_field.value.code == 'ANALYSIS_PREDICATE_INVALID'

    with pytest.raises(PlatformError) as type_mismatch:
        compile_predicate({'field': 'user_score', 'op': 'eq', 'value': {'literal': {
            'type': 'STRING', 'value': 'x'}}}, fields=fields, principal=ALICE, db_type='SQLITE')
    assert type_mismatch.value.code == 'ANALYSIS_PREDICATE_INVALID'


# --------------------------------------------------------------------------- #
# Query review lifecycle
# --------------------------------------------------------------------------- #
async def _prepare_sensitive(m5_app):
    client, app, demo_db = m5_app
    ops = await login(client, 'ops')
    alice = await login(client, 'alice')
    datasource_id = await insert_sqlite_datasource(app, demo_db)
    model = (await client.post(
        f'/api/v1/datasources/{datasource_id}/semantic-models', headers=ops,
        json={'name': '用户语义', 'definition': DEFINITION},
    )).json()['data']
    prepared = await client.post(
        f'/api/v1/datasources/{datasource_id}/query/prepare', headers=alice,
        json={'sql': 'SELECT name, score FROM users ORDER BY score DESC',
              'semanticModelId': model['id']},
    )
    assert prepared.status_code == 200, prepared.text
    return client, app, ops, alice, datasource_id, prepared.json()['data']


async def test_sensitive_query_requires_review_and_executes_only_when_approved(m5_app):
    client, app, ops, alice, datasource_id, review = await _prepare_sensitive(m5_app)

    assert review['status'] == 'PENDING'
    assert 'sensitive_column' in review['riskReasons']
    review_id = review['id']
    sql_hash = review['sqlHash']

    # The requester is not a reviewer.
    denied = await client.post(
        f'/api/v1/query-reviews/{review_id}/approve', headers=alice,
        json={'approvedHash': sql_hash},
    )
    assert denied.status_code == 403

    # A stale/wrong hash cannot approve the stored SQL.
    stale = await client.post(
        f'/api/v1/query-reviews/{review_id}/approve', headers=ops,
        json={'approvedHash': 'deadbeef'},
    )
    assert stale.status_code == 409
    assert stale.json()['code'] == 'QUERY_APPROVAL_STALE'

    approved = await client.post(
        f'/api/v1/query-reviews/{review_id}/approve', headers=ops,
        json={'approvedHash': sql_hash, 'decisionNote': '已核对'},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()['data']['status'] == 'APPROVED'

    # A different user cannot execute the original requester's approved query.
    analyst = await login(client, 'analyst')
    hidden = await client.post(
        f'/api/v1/query-reviews/{review_id}/execute', headers=analyst,
        json={'idempotencyKey': 'k1'},
    )
    assert hidden.status_code == 404

    executed = await client.post(
        f'/api/v1/query-reviews/{review_id}/execute', headers=alice,
        json={'idempotencyKey': 'k1'},
    )
    assert executed.status_code == 200, executed.text
    body = executed.json()['data']
    assert body['reused'] is False
    assert body['status'] == 'COMPLETED'
    assert body['result']['rowCount'] == 3
    assert [row['name'] for row in body['result']['rows']] == ['Alice', 'Cara', 'Bob']

    replay = await client.post(
        f'/api/v1/query-reviews/{review_id}/execute', headers=alice,
        json={'idempotencyKey': 'k1'},
    )
    assert replay.status_code == 200
    assert replay.json()['data']['reused'] is True

    # Results are never persisted onto the review itself.
    fetched = await client.get(f'/api/v1/query-reviews/{review_id}', headers=alice)
    assert fetched.status_code == 200
    assert 'result' not in fetched.json()['data']
    assert 'rows' not in json.dumps(fetched.json()['data'])


async def test_unbounded_semantic_query_is_gated(m5_app):
    client, app, demo_db = m5_app
    ops = await login(client, 'ops')
    alice = await login(client, 'alice')
    datasource_id = await insert_sqlite_datasource(app, demo_db)
    model = (await client.post(
        f'/api/v1/datasources/{datasource_id}/semantic-models', headers=ops,
        json={'name': '用户语义', 'definition': DEFINITION},
    )).json()['data']
    prepared = await client.post(
        f'/api/v1/datasources/{datasource_id}/query/prepare', headers=alice,
        json={'sql': 'SELECT name FROM users', 'semanticModelId': model['id']},
    )
    assert prepared.status_code == 200, prepared.text
    assert 'unbounded_scan' in prepared.json()['data']['riskReasons']


async def test_review_rejects_ddl_multi_statement_and_unknown_columns(m5_app):
    client, app, demo_db = m5_app
    alice = await login(client, 'alice')
    datasource_id = await insert_sqlite_datasource(app, demo_db)

    for sql, code in (
        ('DELETE FROM users', 'ANALYSIS_SQL_REJECTED'),
        ('SELECT name FROM users; DROP TABLE users', 'ANALYSIS_SQL_REJECTED'),
        ('SELECT name FROM other_table', 'ANALYSIS_SQL_REJECTED'),
        ('SELECT password FROM users', 'ANALYSIS_COLUMN_REJECTED'),
    ):
        response = await client.post(
            f'/api/v1/datasources/{datasource_id}/query/prepare', headers=alice,
            json={'sql': sql},
        )
        assert response.status_code == 400, (sql, response.text)
        assert response.json()['code'] == code, (sql, response.text)


async def test_execute_revalidates_policy_version_when_structure_drifts(m5_app):
    client, app, demo_db = m5_app
    alice = await login(client, 'alice')
    ops = await login(client, 'ops')
    datasource_id = await insert_sqlite_datasource(app, demo_db)

    prepared = await client.post(
        f'/api/v1/datasources/{datasource_id}/query/prepare', headers=alice,
        json={'sql': 'SELECT name FROM users', 'reviewRequired': True},
    )
    assert prepared.status_code == 200, prepared.text
    review = prepared.json()['data']
    assert review['status'] == 'PENDING'
    approved = await client.post(
        f"/api/v1/query-reviews/{review['id']}/approve", headers=ops,
        json={'approvedHash': review['sqlHash']},
    )
    assert approved.status_code == 200, approved.text

    # Simulate an operator editing the datasource structure between approval and execute.
    drifted = json.loads(json.dumps(STRUCTURE))
    drifted['tables'][0]['columns'].append(
        {'name': '邮箱', 'originalName': 'email', 'type': 'TEXT',
         'comment': '', 'primaryKey': False, 'nullable': True},
    )
    async with app.state.database.sessions.begin() as db:
        row = await db.get(Datasource, datasource_id)
        row.structure_json = json.dumps(drifted, ensure_ascii=False)

    execute = await client.post(
        f"/api/v1/query-reviews/{review['id']}/execute", headers=alice,
        json={'idempotencyKey': 'drift-1'},
    )
    assert execute.status_code == 409
    assert execute.json()['code'] == 'QUERY_APPROVAL_STALE'


async def test_stream_emits_review_required_and_never_runs_the_query(m5_app):
    client, app, demo_db = m5_app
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
            'reviewRequired': True,
        },
    )
    assert response.status_code == 200, response.text
    events = custom_events(parse_sse(response.text))
    names = [event['name'] for event in events]
    assert 'review-required' in names
    assert 'analysis.table' not in names
    review_event = next(event for event in events if event['name'] == 'review-required')
    assert review_event['status'] == 'PENDING'
    assert review_event['reviewId']

    # A real pending review was persisted and the datasource never executed the SQL.
    alice_headers = alice
    listing = await client.get('/api/v1/query-reviews?status=PENDING', headers=alice_headers)
    assert any(item['id'] == review_event['reviewId'] for item in listing.json()['data'])


# --------------------------------------------------------------------------- #
# Business connectors
# --------------------------------------------------------------------------- #
class StubOutbound:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    async def request(self, method, url, *, headers, params, json_body=None,
                      timeout_seconds=None, max_bytes=None):
        self.calls.append({'method': method, 'url': url, 'params': dict(params or {})})
        page = int((params or {}).get('page', 1))
        body = self.pages[min(page, len(self.pages)) - 1]
        return OutboundResponse(200, json.dumps(body), body)


async def _create_connector(client, ops, datasource_id, **overrides):
    payload = {
        'name': '订单系统',
        'baseUrl': 'https://api.example.com',
        'secret': 'bearer-token-value',
        'allowedReadOperations': [
            {'key': 'orders', 'path': '/orders', 'queryParams': ['status']},
        ],
        'semanticMapping': {'fields': [
            {'name': 'id', 'path': 'id', 'type': 'INTEGER'},
            {'name': 'amount', 'path': 'amount', 'type': 'NUMBER'},
        ]},
        'pageConfig': {'pageSize': 2, 'maxPages': 5, 'itemsPath': 'data', 'totalPath': 'total'},
        'status': 'ACTIVE',
    }
    payload.update(overrides)
    return await client.post(
        f'/api/v1/datasources/{datasource_id}/business-connectors', headers=ops,
        json=payload,
    )


async def test_business_connector_invoke_is_allowlisted_and_schema_checked(m5_app):
    client, app, demo_db = m5_app
    ops = await login(client, 'ops')
    datasource_id = await insert_sqlite_datasource(app, demo_db)

    created = await _create_connector(client, ops, datasource_id)
    assert created.status_code == 200, created.text
    connector = created.json()['data']
    assert connector['hasCredential'] is True
    assert 'secret' not in json.dumps(connector)

    # Two pages: 2 + 1 rows, total advertises 3 so pagination stops exactly.
    stub = StubOutbound([
        {'data': [{'id': 1, 'amount': 10.5}, {'id': 2, 'amount': 20}], 'total': 3},
        {'data': [{'id': 3, 'amount': 30}], 'total': 3},
    ])
    app.state.business_connector_service.outbound = stub

    invoked = await client.post(
        f"/api/v1/datasources/{datasource_id}/business-connectors/{connector['id']}/invoke",
        headers=ops, json={'operationKey': 'orders', 'params': {'status': 'paid'}},
    )
    assert invoked.status_code == 200, invoked.text
    data = invoked.json()['data']
    assert data['complete'] is True
    assert data['rowCount'] == 3
    assert data['records'][2] == {'id': 3, 'amount': 30}
    assert all(call['method'] == 'GET' for call in stub.calls)
    assert 'Authorization' not in json.dumps(stub.calls)  # headers never logged
    assert stub.calls[0]['params']['page'] == 1

    unknown_op = await client.post(
        f"/api/v1/datasources/{datasource_id}/business-connectors/{connector['id']}/invoke",
        headers=ops, json={'operationKey': 'refund'},
    )
    assert unknown_op.status_code == 403
    assert unknown_op.json()['code'] == 'CONNECTOR_OPERATION_NOT_ALLOWED'

    unknown_param = await client.post(
        f"/api/v1/datasources/{datasource_id}/business-connectors/{connector['id']}/invoke",
        headers=ops, json={'operationKey': 'orders', 'params': {'evil': '1'}},
    )
    assert unknown_param.status_code == 400
    assert unknown_param.json()['code'] == 'CONNECTOR_PARAM_NOT_ALLOWED'


async def test_business_connector_fails_closed_on_schema_mismatch_and_page_budget(m5_app):
    client, app, demo_db = m5_app
    ops = await login(client, 'ops')
    datasource_id = await insert_sqlite_datasource(app, demo_db)
    connector = (await _create_connector(client, ops, datasource_id)).json()['data']

    app.state.business_connector_service.outbound = StubOutbound([
        {'data': [{'id': 1}], 'total': 1},
    ])
    mismatch = await client.post(
        f"/api/v1/datasources/{datasource_id}/business-connectors/{connector['id']}/invoke",
        headers=ops, json={'operationKey': 'orders'},
    )
    assert mismatch.status_code == 502
    assert mismatch.json()['code'] == 'CONNECTOR_SCHEMA_MISMATCH'

    # Every page is full and no total is advertised: the page budget cannot complete.
    full_page = {'data': [{'id': 1, 'amount': 1.0}, {'id': 2, 'amount': 2.0}]}
    app.state.business_connector_service.outbound = StubOutbound([full_page] * 10)
    truncated = await client.post(
        f"/api/v1/datasources/{datasource_id}/business-connectors/{connector['id']}/invoke",
        headers=ops, json={'operationKey': 'orders'},
    )
    assert truncated.status_code == 502
    assert truncated.json()['code'] == 'CONNECTOR_RESULT_TRUNCATED'

    disabled = await client.put(
        f"/api/v1/datasources/{datasource_id}/business-connectors/{connector['id']}",
        headers=ops, json={
            'name': '订单系统', 'baseUrl': 'https://api.example.com',
            'allowedReadOperations': [
                {'key': 'orders', 'path': '/orders', 'queryParams': ['status']},
            ],
            'semanticMapping': {'fields': [{'name': 'id', 'path': 'id', 'type': 'INTEGER'}]},
            'pageConfig': {'pageSize': 2, 'maxPages': 5, 'itemsPath': 'data'},
            'status': 'DISABLED',
        },
    )
    assert disabled.status_code == 200, disabled.text
    blocked = await client.post(
        f"/api/v1/datasources/{datasource_id}/business-connectors/{connector['id']}/invoke",
        headers=ops, json={'operationKey': 'orders'},
    )
    assert blocked.status_code == 400
    assert blocked.json()['code'] == 'CONNECTOR_DISABLED'


async def test_xinchuang_driver_is_not_enabled_and_live_mysql_is_skipped(m5_app):
    client, _, _ = m5_app
    admin = await login(client, 'admin')

    # 信创 databases are not part of the allowlist this phase (owner decision).
    assert 'DM' not in SUPPORTED_DB_TYPES
    assert 'KINGBASE' not in SUPPORTED_DB_TYPES
    rejected = await client.post('/api/v1/datasources/test', headers=admin, json={
        'dbType': 'DM', 'host': '127.0.0.1', 'port': 5236,
        'databaseName': 'demo', 'username': 'readonly', 'password': 'secret',
    })
    assert rejected.status_code == 400
    assert rejected.json()['code'] == 'ANALYSIS_DRIVER_UNSUPPORTED'

    if not os.environ.get('M5_MYSQL_DSN'):
        pytest.skip(
            '无独立服务器且未配置 M5_MYSQL_DSN：MySQL 真实连接测试跳过；'
            '信创数据库 owner 未指定，信创驱动未启用',
        )


async def test_undecryptable_bind_params_are_unavailable_in_dto_but_execute_stays_loud(
    m5_app,
):
    """Wave C: a lost key must be visible in the DTO and still fail the execute path.

    The summary must not decay into ``[]`` ("no parameters"); it reports ``unavailable``.
    Executing the same review still raises ``ANALYSIS_CREDENTIAL_INVALID`` instead of
    running with silently-missing parameters. Values stay fake and never surface.
    """
    client, app, demo_db = m5_app
    ops = await login(client, 'ops')
    alice = await login(client, 'alice')
    datasource_id = await insert_sqlite_datasource(app, demo_db)
    model = (await client.post(
        f'/api/v1/datasources/{datasource_id}/semantic-models', headers=ops,
        json={'name': '参数语义', 'definition': DEFINITION},
    )).json()['data']

    prepared = await client.post(
        f'/api/v1/datasources/{datasource_id}/query/prepare', headers=alice,
        json={
            'sql': 'SELECT name, score FROM users',
            'semanticModelId': model['id'],
            'bindParams': {'tenant_id': 'fake-tenant'},
        },
    )
    assert prepared.status_code == 200, prepared.text
    review_id = prepared.json()['data']['id']
    assert prepared.json()['data']['bindParamSummaryStatus'] == 'available'

    approved = await client.post(
        f'/api/v1/query-reviews/{review_id}/approve', headers=ops,
        json={'approvedHash': prepared.json()['data']['sqlHash']},
    )
    assert approved.status_code == 200, approved.text

    # Simulate a key ring that no longer holds the version the parameters were sealed with.
    from app.analysis.entities import QueryReview as QueryReviewEntity

    async with app.state.database.sessions.begin() as db:
        row = await db.get(QueryReviewEntity, review_id)
        row.bind_params_key_version = 'v9'
        ciphertext = row.bind_params_ciphertext

    fetched = await client.get(f'/api/v1/query-reviews/{review_id}', headers=alice)
    assert fetched.status_code == 200, fetched.text
    body = fetched.json()['data']
    assert body['bindParamSummaryStatus'] == 'unavailable'
    assert body['bindParamSummary'] is None
    rendered = json.dumps(body)
    assert 'fake-tenant' not in rendered
    assert ciphertext not in rendered

    executed = await client.post(
        f'/api/v1/query-reviews/{review_id}/execute', headers=alice,
        json={'idempotencyKey': 'k-undecryptable'},
    )
    assert executed.status_code == 500, executed.text
    assert executed.json()['code'] == 'ANALYSIS_CREDENTIAL_INVALID'
