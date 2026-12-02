"""Optional live integrations; skipped with an explicit reason when unconfigured.

These are the only tests in ``tests/connectors`` that touch real external services. They
are marked ``external_service`` and excluded from the default verification run. Set the
environment variables below to run them against real instances; nothing here is a stand-in
for the controlled adapter contracts in the other connector test modules.
"""

import os

import httpx
import pytest

MILVUS_URI = os.environ.get('LANGCHAT_TEST_MILVUS_URI', '').rstrip('/')
MILVUS_TOKEN = os.environ.get('LANGCHAT_TEST_MILVUS_TOKEN', '')
S3_ENDPOINT = os.environ.get('LANGCHAT_TEST_S3_ENDPOINT', '')
S3_BUCKET = os.environ.get('LANGCHAT_TEST_S3_BUCKET', '')
S3_ACCESS_KEY = os.environ.get('LANGCHAT_TEST_S3_ACCESS_KEY', '')
S3_SECRET_KEY = os.environ.get('LANGCHAT_TEST_S3_SECRET_KEY', '')
DOCLING_URL = os.environ.get('LANGCHAT_TEST_DOCLING_URL', '').rstrip('/')
MYSQL_URL = os.environ.get('LANGCHAT_TEST_MYSQL_URL', '')
ORACLE_URL = os.environ.get('LANGCHAT_TEST_ORACLE_URL', '')
SQLSERVER_URL = os.environ.get('LANGCHAT_TEST_SQLSERVER_URL', '')

pytestmark = pytest.mark.external_service


@pytest.mark.skipif(not MILVUS_URI, reason='未设置 LANGCHAT_TEST_MILVUS_URI，真实 Milvus 联调待配置')
async def test_live_milvus_rest_endpoint_answers():
    headers = {'Authorization': f'Bearer {MILVUS_TOKEN}'} if MILVUS_TOKEN else {}
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            f'{MILVUS_URI}/v2/vectordb/collections/list', json={}, headers=headers,
        )
    assert response.status_code == 200
    assert response.json().get('code') == 0


@pytest.mark.skipif(
    not (S3_ENDPOINT and S3_BUCKET and S3_ACCESS_KEY and S3_SECRET_KEY),
    reason='未设置 LANGCHAT_TEST_S3_*，真实 S3/MinIO 联调待配置',
)
async def test_live_s3_round_trip():
    from app.files.s3 import S3Storage

    storage = S3Storage(
        endpoint=S3_ENDPOINT, bucket=S3_BUCKET,
        region=os.environ.get('LANGCHAT_TEST_S3_REGION', 'us-east-1'),
        access_key=S3_ACCESS_KEY, secret_key=S3_SECRET_KEY,
    )
    key = storage.new_object_key('integration.txt')
    try:
        size, _ = await storage.write(key, _chunks(b'live'), max_bytes=1024)
        assert size == 4
        assert storage.exists(key) is True
        assert b''.join(storage.iter_chunks(key)) == b'live'
    finally:
        storage.delete(key)


async def _chunks(data: bytes):
    yield data


@pytest.mark.skipif(not DOCLING_URL, reason='未设置 LANGCHAT_TEST_DOCLING_URL，真实 Docling 联调待配置')
async def test_live_docling_health():
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(f'{DOCLING_URL}/health')
    assert response.status_code == 200


@pytest.mark.skipif(not MYSQL_URL, reason='未设置 LANGCHAT_TEST_MYSQL_URL，真实 MySQL 联调待配置')
async def test_live_mysql_read_only_select():
    asyncmy = pytest.importorskip('asyncmy', reason='未安装 asyncmy，MySQL 驱动联调待配置')
    del asyncmy
    await _select_one(MYSQL_URL)


@pytest.mark.skipif(not ORACLE_URL, reason='未设置 LANGCHAT_TEST_ORACLE_URL，真实 Oracle 联调待配置')
async def test_live_oracle_read_only_select():
    oracledb = pytest.importorskip('oracledb', reason='未安装 oracledb，Oracle 驱动联调待配置')
    del oracledb
    await _select_one(ORACLE_URL)


@pytest.mark.skipif(
    not SQLSERVER_URL, reason='未设置 LANGCHAT_TEST_SQLSERVER_URL，真实 SQL Server 联调待配置',
)
async def test_live_sqlserver_read_only_select():
    aioodbc = pytest.importorskip('aioodbc', reason='未安装 aioodbc，SQL Server 驱动联调待配置')
    del aioodbc
    await _select_one(SQLSERVER_URL)


async def _select_one(url: str) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(url, poolclass=NullPool)
    # Oracle has no FROM-less SELECT; ``dual`` is its one-row dummy table.
    query = 'SELECT 1 FROM dual' if url.startswith('oracle') else 'SELECT 1'
    try:
        async with engine.connect() as connection:
            assert (await connection.execute(text(query))).scalar_one() == 1
    finally:
        await engine.dispose()
