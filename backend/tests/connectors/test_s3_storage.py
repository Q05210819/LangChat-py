"""S3-compatible storage over a controlled HTTP endpoint.

The SigV4 signer is pinned to AWS's documented known-answer vector; request shapes and
error mapping are verified against ``httpx.MockTransport``. No bucket is contacted.
"""

import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest

from app.api.errors import PlatformError
from app.files.s3 import EMPTY_SHA256, S3Storage, sign_v4
from app.files.storage import LocalStorage
from app.settings import Settings

ACCESS_KEY = 'AKIAIOSFODNN7EXAMPLE'
SECRET_KEY = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
BUCKET = 'langnexa-test'


def storage(async_handler=None, sync_handler=None, **overrides) -> S3Storage:
    values = {
        'endpoint': 'http://minio.test:9000',
        'bucket': BUCKET,
        'region': 'us-east-1',
        'access_key': ACCESS_KEY,
        'secret_key': SECRET_KEY,
        'force_path_style': True,
        'timeout_seconds': 5,
        'clock': lambda: datetime(2026, 12, 1, 8, 30, 0, tzinfo=UTC),
    }
    values.update(overrides)
    if async_handler is not None:
        values['async_client_factory'] = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(async_handler), timeout=5,
        )
    if sync_handler is not None:
        values['sync_client_factory'] = lambda: httpx.Client(
            transport=httpx.MockTransport(sync_handler), timeout=5,
        )
    return S3Storage(**values)


async def agen(chunks: list[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def test_sigv4_matches_the_aws_documented_known_answer():
    timestamp = datetime(2013, 5, 24, 0, 0, 0, tzinfo=UTC)
    authorization = sign_v4(
        method='GET',
        url='https://examplebucket.s3.amazonaws.com/test.txt',
        headers={
            'host': 'examplebucket.s3.amazonaws.com',
            'range': 'bytes=0-9',
            'x-amz-content-sha256': EMPTY_SHA256,
            'x-amz-date': '20130524T000000Z',
        },
        payload_hash=EMPTY_SHA256,
        access_key=ACCESS_KEY,
        secret_key=SECRET_KEY,
        region='us-east-1',
        timestamp=timestamp,
    )

    assert authorization == (
        'AWS4-HMAC-SHA256 '
        'Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, '
        'SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, '
        'Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41'
    )


async def test_write_streams_a_signed_put_and_returns_size_and_digest():
    seen: dict = {}

    def handler(incoming: httpx.Request) -> httpx.Response:
        seen['method'] = incoming.method
        seen['url'] = str(incoming.url)
        seen['headers'] = incoming.headers
        seen['content'] = incoming.content
        return httpx.Response(200, headers={'etag': '"abc"'})

    target = storage(async_handler=handler)
    size, digest = await target.write(
        'abc_notes.txt', agen([b'hello ', b'world']), 1024,
    )

    assert seen['method'] == 'PUT'
    assert seen['url'] == 'http://minio.test:9000/langnexa-test/abc_notes.txt'
    assert seen['content'] == b'hello world'
    assert size == 11
    assert digest == hashlib.sha256(b'hello world').hexdigest()
    assert seen['headers']['x-amz-content-sha256'] == hashlib.sha256(
        b'hello world',
    ).hexdigest()
    assert seen['headers']['x-amz-date'] == '20261201T083000Z'
    assert seen['headers']['content-length'] == '11'
    assert seen['headers']['authorization'].startswith(
        'AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20261201/us-east-1/s3/aws4_request',
    )
    assert 'x-amz-content-sha256' in seen['headers']['authorization']


async def test_write_rejects_empty_and_oversized_payloads_before_upload():
    calls: list[str] = []

    def handler(incoming: httpx.Request) -> httpx.Response:
        calls.append(incoming.method)
        return httpx.Response(200)

    target = storage(async_handler=handler)
    with pytest.raises(PlatformError) as empty:
        await target.write('empty.txt', agen([]), 1024)
    assert empty.value.code == 'FILE_400'
    assert empty.value.http_status == 400

    with pytest.raises(PlatformError) as oversize:
        await target.write('big.bin', agen([b'a' * 10, b'b' * 10]), 15)
    assert oversize.value.code == 'FILE_413'
    assert oversize.value.http_status == 413
    assert calls == []


@pytest.mark.parametrize(('status', 'code', 'http_status'), [
    (401, 'FILE_STORAGE_AUTH_FAILED', 502),
    (403, 'FILE_STORAGE_AUTH_FAILED', 502),
    (429, 'FILE_STORAGE_RATE_LIMITED', 429),
    (500, 'FILE_STORAGE_ERROR', 502),
])
async def test_write_maps_upstream_status_without_echoing_body(status, code, http_status):
    def handler(incoming: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={'message': SECRET_KEY})

    target = storage(async_handler=handler)
    with pytest.raises(PlatformError) as error:
        await target.write('secret.txt', agen([b'x']), 1024)

    assert error.value.code == code
    assert error.value.http_status == http_status
    assert SECRET_KEY not in error.value.message


async def test_write_maps_timeout_and_unavailable_network():
    def timeout_handler(incoming: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout('slow', request=incoming)

    target = storage(async_handler=timeout_handler)
    with pytest.raises(PlatformError) as error:
        await target.write('x.txt', agen([b'x']), 1024)
    assert error.value.code == 'FILE_STORAGE_TIMEOUT'
    assert error.value.http_status == 504

    def unavailable_handler(incoming: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('refused', request=incoming)

    target = storage(async_handler=unavailable_handler)
    with pytest.raises(PlatformError) as error:
        await target.write('x.txt', agen([b'x']), 1024)
    assert error.value.code == 'FILE_STORAGE_UNAVAILABLE'
    assert error.value.http_status == 502


def test_exists_head_and_iter_chunks_get_are_signed_and_mapped():
    seen: dict = {}

    def handler(incoming: httpx.Request) -> httpx.Response:
        seen[incoming.method] = incoming
        if incoming.method == 'HEAD':
            return httpx.Response(200)
        return httpx.Response(200, content=b'hello world')

    target = storage(sync_handler=handler)
    assert target.exists('abc_notes.txt') is True
    assert b''.join(target.iter_chunks('abc_notes.txt')) == b'hello world'

    head = seen['HEAD']
    assert head.url.path == f'/{BUCKET}/abc_notes.txt'
    assert head.headers['x-amz-content-sha256'] == EMPTY_SHA256
    assert 'authorization' in head.headers
    get = seen['GET']
    assert get.headers['x-amz-content-sha256'] == EMPTY_SHA256
    assert 'authorization' in get.headers


def test_missing_object_is_not_an_error_for_exists_but_is_404_for_reads():
    def handler(incoming: httpx.Request) -> httpx.Response:
        if incoming.method == 'HEAD':
            return httpx.Response(404)
        return httpx.Response(404, content=b'NoSuchKey')

    target = storage(sync_handler=handler)
    assert target.exists('missing.txt') is False
    with pytest.raises(PlatformError) as error:
        list(target.iter_chunks('missing.txt'))
    assert error.value.code == 'COMMON_404'
    assert error.value.http_status == 404


def test_delete_tolerates_missing_objects_and_maps_denied():
    seen: list[str] = []

    def handler(incoming: httpx.Request) -> httpx.Response:
        seen.append(incoming.method)
        return httpx.Response(404)

    storage(sync_handler=handler).delete('missing.txt')
    assert seen == ['DELETE']

    def denied(incoming: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    with pytest.raises(PlatformError) as error:
        storage(sync_handler=denied).delete('secret.txt')
    assert error.value.code == 'FILE_STORAGE_AUTH_FAILED'


async def test_write_uses_prefix_and_virtual_hosted_style_when_requested():
    seen: dict = {}

    def handler(incoming: httpx.Request) -> httpx.Response:
        seen['url'] = str(incoming.url)
        return httpx.Response(200)

    target = storage(
        async_handler=handler,
        endpoint='https://s3.us-east-1.amazonaws.com',
        prefix='tenant/org-1',
        force_path_style=False,
    )
    await target.write('abc_notes.txt', agen([b'x']), 1024)

    assert seen['url'] == (
        'https://langnexa-test.s3.us-east-1.amazonaws.com/tenant/org-1/abc_notes.txt'
    )


def test_storage_factory_keeps_local_default_and_requires_complete_s3_config():
    from app.files.factory import create_storage

    local = create_storage(Settings(
        _env_file=None, database_url='sqlite+aiosqlite:///:memory:',
    ))
    assert isinstance(local, LocalStorage)

    with pytest.raises(PlatformError) as error:
        create_storage(Settings(
            _env_file=None, database_url='sqlite+aiosqlite:///:memory:',
            file_storage='S3', s3_endpoint='http://minio:9000', s3_bucket='',
        ))
    assert error.value.code == 'FILE_STORAGE_NOT_CONFIGURED'

    remote = create_storage(Settings(
        _env_file=None, database_url='sqlite+aiosqlite:///:memory:',
        file_storage='S3', s3_endpoint='http://minio:9000', s3_bucket=BUCKET,
        s3_access_key=ACCESS_KEY, s3_secret_key=SECRET_KEY,
    ))
    assert isinstance(remote, S3Storage)
    assert remote.platform == 'S3'


def test_list_keys_follows_continuation_tokens_and_strips_the_prefix():
    token = 'tok en/+='
    page_one = (
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        '<IsTruncated>true</IsTruncated>'
        f'<NextContinuationToken>{token}</NextContinuationToken>'
        '<Contents><Key>media/a.png</Key><Size>3</Size></Contents>'
        '<Contents><Key>media/dir/</Key><Size>0</Size></Contents>'
        '</ListBucketResult>'
    ).encode()
    page_two = (
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        '<IsTruncated>false</IsTruncated>'
        '<Contents><Key>media/sub/b.bin</Key><Size>7</Size></Contents>'
        '</ListBucketResult>'
    ).encode()
    seen: list[httpx.QueryParams] = []

    def handler(incoming: httpx.Request) -> httpx.Response:
        seen.append(incoming.url.params)
        if incoming.url.params.get('continuation-token'):
            return httpx.Response(200, content=page_two)
        return httpx.Response(200, content=page_one)

    target = storage(sync_handler=handler, prefix='media')

    assert list(target.list_keys()) == [('a.png', 3), ('sub/b.bin', 7)]
    assert len(seen) == 2
    assert seen[0]['list-type'] == '2'
    assert seen[0]['max-keys'] == '1000'
    assert seen[0]['prefix'] == 'media/'
    assert 'continuation-token' not in seen[0]
    assert seen[1]['continuation-token'] == token
    assert seen[1]['prefix'] == 'media/'


def test_list_keys_rejects_an_out_of_range_page_size():
    with pytest.raises(ValueError):
        list(storage().list_keys(page_size=0))
