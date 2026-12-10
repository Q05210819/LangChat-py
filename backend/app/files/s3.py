"""S3-compatible object storage without the AWS SDK.

Requests are signed with Signature Version 4 using only the standard library, so the
default install has no cloud dependency. ``LANGNEXA_FILE_STORAGE=S3`` is opt-in; when the
endpoint/bucket/credentials are incomplete the factory fails closed with
``FILE_STORAGE_NOT_CONFIGURED`` instead of silently writing to the local volume.

Uploads are buffered up to ``max_bytes`` because SigV4 signs the payload hash. Downloads
stay streaming. Error messages never include the upstream body or the secret key.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4
from xml.etree import ElementTree

import httpx

from app.api.errors import PlatformError
from app.files.storage import safe_filename

logger = logging.getLogger(__name__)

EMPTY_SHA256 = hashlib.sha256(b'').hexdigest()
_ALGORITHM = 'AWS4-HMAC-SHA256'
_SERVICE = 's3'


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode('utf-8'), hashlib.sha256).digest()


def _canonical_query(query: str) -> str:
    if not query:
        return ''
    pairs = []
    for part in query.split('&'):
        name, _, value = part.partition('=')
        # Values in the URL may already be percent-encoded (continuation tokens); the
        # signature is over the encoded form once, not twice.
        pairs.append((
            quote(unquote(name), safe='-_.~'),
            quote(unquote(value), safe='-_.~'),
        ))
    pairs.sort()
    return '&'.join(f'{name}={value}' for name, value in pairs)


def _query_string(pairs: list[tuple[str, str]]) -> str:
    return '&'.join(
        f'{quote(name, safe="-_.~")}={quote(value, safe="-_.~")}'
        for name, value in pairs
    )


def sign_v4(
    *,
    method: str,
    url: str,
    headers: dict[str, str],
    payload_hash: str,
    access_key: str,
    secret_key: str,
    region: str,
    timestamp: datetime,
) -> str:
    """Return the ``Authorization`` header for one S3 request (SigV4, header-based)."""
    parsed = urlsplit(url)
    canonical_uri = parsed.path or '/'
    canonical_query = _canonical_query(parsed.query)

    normalized = {
        name.lower(): ' '.join(str(value).strip().split())
        for name, value in headers.items()
    }
    signed_names = sorted(normalized)
    canonical_headers = ''.join(
        f'{name}:{normalized[name]}\n' for name in signed_names
    )
    signed_headers = ';'.join(signed_names)

    canonical_request = '\n'.join([
        method.upper(), canonical_uri, canonical_query, canonical_headers,
        signed_headers, payload_hash,
    ])

    date = timestamp.astimezone(UTC).strftime('%Y%m%d')
    amz_date = timestamp.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')
    scope = f'{date}/{region}/{_SERVICE}/aws4_request'
    string_to_sign = '\n'.join([
        _ALGORITHM,
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode('utf-8')).hexdigest(),
    ])

    key = _hmac(f'AWS4{secret_key}'.encode('utf-8'), date)
    key = _hmac(key, region)
    key = _hmac(key, _SERVICE)
    key = _hmac(key, 'aws4_request')
    signature = hmac.new(
        key, string_to_sign.encode('utf-8'), hashlib.sha256,
    ).hexdigest()

    return (
        f'{_ALGORITHM} Credential={access_key}/{scope}, '
        f'SignedHeaders={signed_headers}, Signature={signature}'
    )


class S3Storage:
    """Object storage over an S3-compatible HTTP endpoint (path or virtual-hosted)."""

    platform = 'S3'

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        region: str,
        access_key: str,
        secret_key: str,
        prefix: str = '',
        force_path_style: bool = True,
        timeout_seconds: float = 30,
        clock: Callable[[], datetime] | None = None,
        async_client_factory: Callable[[], httpx.AsyncClient] | None = None,
        sync_client_factory: Callable[[], httpx.Client] | None = None,
    ):
        self.endpoint = endpoint.rstrip('/')
        self.bucket = bucket
        self.region = region
        self.access_key = access_key
        self.secret_key = secret_key
        self.prefix = prefix.strip('/')
        self.force_path_style = force_path_style
        self.timeout_seconds = timeout_seconds
        self.clock = clock or (lambda: datetime.now(UTC))
        self.async_client_factory = async_client_factory or (
            lambda: httpx.AsyncClient(timeout=timeout_seconds)
        )
        self.sync_client_factory = sync_client_factory or (
            lambda: httpx.Client(timeout=timeout_seconds)
        )

    # -- keys ------------------------------------------------------------------------

    def new_object_key(self, filename: str) -> str:
        return f'{uuid4().hex}_{safe_filename(filename)}'

    def _object_path(self, object_key: str) -> str:
        raw = '/'.join(part for part in (self.prefix, object_key.lstrip('/')) if part)
        return '/'.join(quote(segment, safe='') for segment in raw.split('/'))

    def _url(self, object_key: str) -> str:
        path = self._object_path(object_key)
        if self.force_path_style:
            return f'{self.endpoint}/{self.bucket}/{path}'
        parsed = urlsplit(self.endpoint)
        port = f':{parsed.port}' if parsed.port else ''
        return f'{parsed.scheme}://{self.bucket}.{parsed.hostname}{port}/{path}'

    def _list_url(self, query: str) -> str:
        if self.force_path_style:
            base = f'{self.endpoint}/{self.bucket}'
        else:
            parsed = urlsplit(self.endpoint)
            port = f':{parsed.port}' if parsed.port else ''
            base = f'{parsed.scheme}://{self.bucket}.{parsed.hostname}{port}'
        return f'{base}?{query}' if query else base

    # -- signing ---------------------------------------------------------------------

    def _signed_headers(self, method: str, url: str, payload_hash: str) -> dict[str, str]:
        timestamp = self.clock().astimezone(UTC)
        headers = {
            'host': urlsplit(url).netloc,
            'x-amz-content-sha256': payload_hash,
            'x-amz-date': timestamp.strftime('%Y%m%dT%H%M%SZ'),
        }
        headers['authorization'] = sign_v4(
            method=method,
            url=url,
            headers=headers,
            payload_hash=payload_hash,
            access_key=self.access_key,
            secret_key=self.secret_key,
            region=self.region,
            timestamp=timestamp,
        )
        return headers

    # -- error mapping ---------------------------------------------------------------

    @staticmethod
    def _raise_for_status(response: httpx.Response, *, missing_ok: bool = False) -> None:
        status = response.status_code
        if missing_ok and status == 404:
            return
        if status in (401, 403):
            raise PlatformError('FILE_STORAGE_AUTH_FAILED', '对象存储认证失败', 502)
        if status == 429:
            raise PlatformError('FILE_STORAGE_RATE_LIMITED', '对象存储请求被限流', 429)
        if status >= 400:
            # The upstream body can echo request headers; never include it.
            raise PlatformError('FILE_STORAGE_ERROR', '对象存储返回错误', 502)

    @staticmethod
    def _raise_for_network(exc: Exception) -> None:
        if isinstance(exc, httpx.TimeoutException):
            raise PlatformError('FILE_STORAGE_TIMEOUT', '对象存储请求超时', 504) from exc
        if isinstance(exc, httpx.TransportError):
            raise PlatformError('FILE_STORAGE_UNAVAILABLE', '对象存储不可用', 502) from exc
        raise exc

    # -- async write -----------------------------------------------------------------

    async def write(
        self, object_key: str, chunks: AsyncIterator[bytes], max_bytes: int,
    ) -> tuple[int, str]:
        buffer = bytearray()
        digest = hashlib.sha256()
        size = 0
        async for chunk in chunks:
            if not chunk:
                continue
            size += len(chunk)
            if size > max_bytes:
                raise PlatformError(
                    'FILE_413', f'文件不能超过 {max_bytes // (1024 * 1024)} MB', 413,
                )
            buffer.extend(chunk)
            digest.update(chunk)
        if size == 0:
            raise PlatformError('FILE_400', '不能上传空文件', 400)

        payload_hash = digest.hexdigest()
        url = self._url(object_key)
        headers = self._signed_headers('PUT', url, payload_hash)
        try:
            async with self.async_client_factory() as client:
                response = await client.put(
                    url, content=bytes(buffer), headers=headers,
                    timeout=self.timeout_seconds,
                )
        except httpx.HTTPError as exc:
            self._raise_for_network(exc)
            raise
        self._raise_for_status(response)
        return size, payload_hash

    # -- sync reads ------------------------------------------------------------------

    def iter_chunks(self, object_key: str, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        url = self._url(object_key)
        headers = self._signed_headers('GET', url, EMPTY_SHA256)
        try:
            with self.sync_client_factory() as client:
                with client.stream(
                    'GET', url, headers=headers, timeout=self.timeout_seconds,
                ) as response:
                    if response.status_code == 404:
                        raise PlatformError('COMMON_404', '文件不存在', 404)
                    self._raise_for_status(response)
                    yield from response.iter_bytes(chunk_size)
        except httpx.HTTPError as exc:
            self._raise_for_network(exc)
            raise

    def exists(self, object_key: str) -> bool:
        url = self._url(object_key)
        headers = self._signed_headers('HEAD', url, EMPTY_SHA256)
        try:
            with self.sync_client_factory() as client:
                response = client.head(
                    url, headers=headers, timeout=self.timeout_seconds,
                )
        except httpx.HTTPError as exc:
            self._raise_for_network(exc)
            raise
        if response.status_code == 404:
            return False
        self._raise_for_status(response)
        return True

    def list_keys(self, *, page_size: int = 1000) -> Iterator[tuple[str, int]]:
        """Yield ``(key_without_prefix, size)`` for every stored object.

        Used only by the operator backup tool, so it stays a synchronous iterator like
        :meth:`iter_chunks`. Pagination follows ``IsTruncated``/``NextContinuationToken``
        and the returned keys are made relative to the configured S3 prefix; that is the
        form :meth:`iter_chunks` expects back.
        """
        if not 1 <= page_size <= 1000:
            raise ValueError('page_size must be between 1 and 1000')
        server_prefix = f'{self.prefix}/' if self.prefix else ''
        token = ''
        while True:
            params: list[tuple[str, str]] = [
                ('list-type', '2'), ('max-keys', str(page_size)),
            ]
            if server_prefix:
                params.append(('prefix', server_prefix))
            if token:
                params.append(('continuation-token', token))
            url = self._list_url(_query_string(params))
            headers = self._signed_headers('GET', url, EMPTY_SHA256)
            try:
                with self.sync_client_factory() as client:
                    response = client.get(
                        url, headers=headers, timeout=self.timeout_seconds,
                    )
            except httpx.HTTPError as exc:
                self._raise_for_network(exc)
                raise
            self._raise_for_status(response)
            try:
                root = ElementTree.fromstring(response.content)
            except ElementTree.ParseError as exc:
                raise PlatformError(
                    'FILE_STORAGE_ERROR', '对象存储返回了无效的清单', 502,
                ) from exc
            truncated = False
            token = ''
            for element in root.iter():
                name = element.tag.rsplit('}', 1)[-1]
                if name == 'IsTruncated':
                    truncated = (element.text or '').strip().lower() == 'true'
                elif name == 'NextContinuationToken':
                    token = (element.text or '').strip()
                elif name == 'Contents':
                    key = ''
                    size = 0
                    for child in element:
                        child_name = child.tag.rsplit('}', 1)[-1]
                        if child_name == 'Key':
                            key = child.text or ''
                        elif child_name == 'Size':
                            size = int(child.text or '0')
                    if not key or key.endswith('/'):
                        continue
                    if server_prefix and key.startswith(server_prefix):
                        key = key[len(server_prefix):]
                    if key:
                        yield key, size
            if not truncated:
                return
            if not token:
                raise PlatformError(
                    'FILE_STORAGE_ERROR', '对象存储清单分页缺少 continuation token', 502,
                )

    def delete(self, object_key: str) -> None:
        url = self._url(object_key)
        headers = self._signed_headers('DELETE', url, EMPTY_SHA256)
        try:
            with self.sync_client_factory() as client:
                response = client.delete(
                    url, headers=headers, timeout=self.timeout_seconds,
                )
        except httpx.HTTPError as exc:
            self._raise_for_network(exc)
            raise
        # Deleting an already-missing object is idempotent, same as LocalStorage.
        self._raise_for_status(response, missing_ok=True)
