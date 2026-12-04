"""SSRF-guarded outbound HTTP used by connectors, custom tools and A2A peers.

The guard resolves the hostname *once*, rejects any non-global address and then pins the
connection to the validated IP (the ``Host`` header and TLS SNI keep the original name).
A second DNS answer therefore cannot redirect the socket to a private address. Redirects
are never followed: a 3xx is a hard failure, so an allowlisted URL cannot degrade into an
arbitrary one. Error messages carry neither request headers nor response bodies, so a
credential can never be echoed back to the model.
"""

from __future__ import annotations

import asyncio
import ipaddress
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.api.errors import PlatformError
from app.settings import Settings

Resolver = Callable[[str, int], Awaitable[list[str]]]

HOP_BY_HOP = frozenset({
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te',
    'trailer', 'transfer-encoding', 'upgrade', 'host', 'content-length',
})
# Credential headers a custom tool may reference. Anything else is rejected.
ALLOWED_CREDENTIAL_HEADERS = frozenset({
    'authorization', 'x-api-key', 'api-key', 'x-auth-token', 'x-access-token',
    'x-token', 'x-custom-auth',
})


@dataclass(frozen=True)
class GuardedURL:
    url: str
    scheme: str
    host: str
    port: int
    ip: str
    host_header: str


@dataclass(frozen=True)
class OutboundResponse:
    status_code: int
    text: str
    json: Any | None = None


def _is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return bool(ip.is_global) and not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or ip.is_multicast or ip.is_unspecified
    )


async def default_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=0)
    addresses: list[str] = []
    for info in infos:
        address = info[4][0]
        if address not in addresses:
            addresses.append(address)
    return addresses


def _format_netloc(host: str, port: int, scheme: str) -> str:
    rendered = f'[{host}]' if ':' in host else host
    if (scheme == 'http' and port == 80) or (scheme == 'https' and port == 443):
        return rendered
    return f'{rendered}:{port}'


def _host_header(host: str, port: int, scheme: str) -> str:
    rendered = f'[{host}]' if ':' in host else host
    if (scheme == 'http' and port == 80) or (scheme == 'https' and port == 443):
        return rendered
    return f'{rendered}:{port}'


async def guard_url(url: str, *, resolver: Resolver | None = None) -> GuardedURL:
    parsed = urlsplit((url or '').strip())
    if parsed.scheme not in ('http', 'https'):
        raise PlatformError('CONNECTOR_URL_INVALID', '只允许 http(s) 地址', 400)
    if parsed.username or parsed.password:
        raise PlatformError('CONNECTOR_URL_INVALID', 'URL 不能包含内嵌凭据', 400)
    host = parsed.hostname
    if not host:
        raise PlatformError('CONNECTOR_URL_INVALID', 'URL 缺少主机名', 400)
    scheme = parsed.scheme
    port = parsed.port or (443 if scheme == 'https' else 80)
    if not 1 <= port <= 65535:
        raise PlatformError('CONNECTOR_URL_INVALID', 'URL 端口不合法', 400)

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None

    if literal is not None:
        if not _is_public(str(literal)):
            raise PlatformError('CONNECTOR_SSRF_BLOCKED', '目标地址不允许访问', 403)
        addresses = [str(literal)]
    else:
        lookup = resolver or default_resolver
        try:
            addresses = await lookup(host, port)
        except OSError as exc:
            raise PlatformError('CONNECTOR_DNS_FAILED', '目标域名解析失败', 400) from exc
        addresses = [address for address in dict.fromkeys(addresses) if address]
        if not addresses:
            raise PlatformError('CONNECTOR_DNS_FAILED', '目标域名解析失败', 400)
        if not all(_is_public(address) for address in addresses):
            raise PlatformError('CONNECTOR_SSRF_BLOCKED', '目标地址不允许访问', 403)

    return GuardedURL(
        url=url,
        scheme=scheme,
        host=host,
        port=port,
        ip=addresses[0],
        host_header=_host_header(host, port, scheme),
    )


def _pinned_url(target: GuardedURL) -> str:
    parsed = urlsplit(target.url)
    netloc = _format_netloc(target.ip, target.port, target.scheme)
    return urlunsplit((target.scheme, netloc, parsed.path or '/', parsed.query, ''))


def _ssl_failure(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLError):
            return True
        current = current.__cause__ or current.__context__
    return False


class OutboundClient:
    def __init__(
        self, settings: Settings, *,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        resolver: Resolver | None = None,
    ):
        self.settings = settings
        self.client_factory = client_factory
        self.resolver = resolver

    async def request(
        self, method: str, url: str, *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        timeout_seconds: float | None = None,
        max_bytes: int | None = None,
    ) -> OutboundResponse:
        target = await guard_url(url, resolver=self.resolver)
        timeout = timeout_seconds or self.settings.connector_timeout_seconds
        limit = max_bytes or self.settings.connector_max_response_bytes
        request_headers = {
            key: value for key, value in (headers or {}).items()
            if key.lower() not in HOP_BY_HOP
        }
        request_headers['Host'] = target.host_header
        extensions = {'sni_hostname': target.host} if target.scheme == 'https' else {}
        client = (
            self.client_factory() if self.client_factory is not None
            else httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False)
        )
        owned = self.client_factory is None
        try:
            response = await client.request(
                method.upper(), _pinned_url(target), headers=request_headers,
                params=params, json=json_body, extensions=extensions,
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise PlatformError('CONNECTOR_TIMEOUT', '连接器请求超时', 504) from exc
        except httpx.HTTPError as exc:
            if _ssl_failure(exc):
                raise PlatformError('CONNECTOR_TLS_ERROR', '连接器 TLS 校验失败', 502) from exc
            raise PlatformError('CONNECTOR_UNREACHABLE', '连接器不可达', 502) from exc
        finally:
            if owned:
                await client.aclose()

        if 300 <= response.status_code < 400:
            # Never follow: an allowlisted URL must not degrade into an arbitrary one.
            raise PlatformError('CONNECTOR_REDIRECT_BLOCKED', '连接器重定向已被拒绝', 502)
        if response.status_code in (401, 403):
            raise PlatformError('CONNECTOR_AUTH_FAILED', '连接器认证失败', 502)
        if response.status_code >= 400:
            raise PlatformError(
                'CONNECTOR_HTTP_ERROR',
                f'连接器返回 HTTP {response.status_code}', 502,
            )
        declared = response.headers.get('content-length')
        if declared and declared.isdigit() and int(declared) > limit:
            raise PlatformError('CONNECTOR_RESPONSE_TOO_LARGE', '连接器响应过大', 502)
        raw = response.content
        if len(raw) > limit:
            raise PlatformError('CONNECTOR_RESPONSE_TOO_LARGE', '连接器响应过大', 502)
        text = raw.decode(response.encoding or 'utf-8', errors='replace')
        parsed_json: Any | None = None
        content_type = response.headers.get('content-type', '')
        if 'json' in content_type.lower() or text.strip().startswith(('{', '[')):
            try:
                import json

                parsed_json = json.loads(text)
            except json.JSONDecodeError:
                parsed_json = None
        return OutboundResponse(response.status_code, text, parsed_json)
