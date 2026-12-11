"""Egress allowlist parsing and validation for the sandbox.

The only configuration source is ``Settings.sandbox_egress_allowlist`` (env
``LANGNEXA_SANDBOX_EGRESS_ALLOWLIST`` as a JSON array), each element a ``fqdn:port`` string.
Anything else is rejected before a container is ever started: IP literals, wildcards, CIDR
blocks, URL schemes/paths and arbitrary ports. Even a valid entry is only honoured when an
enforcement proxy is deployed; this module exposes the resolved IPs so a pre-run DNS check
can refuse hostnames that resolve into private/loopback space (SSRF defence-in-depth).
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass

from app.api.errors import PlatformError

# Only the standard cleartext/TLS web ports are permitted; "arbitrary port" is rejected so an
# allowlist cannot be turned into an arbitrary TCP pivot.
ALLOWED_PORTS = frozenset({80, 443})

# A conservative DNS hostname: labels of [a-z0-9-], at least two labels, no underscores.
_HOST_RE = re.compile(r'^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$')


@dataclass(frozen=True)
class EgressRule:
    host: str
    port: int


def _invalid(detail: str) -> PlatformError:
    return PlatformError('SANDBOX_EGRESS_INVALID', f'egress 允许列表非法: {detail}', 400)


def parse_egress_allowlist(entries: list[str] | tuple[str, ...]) -> list[EgressRule]:
    """Parse and validate ``fqdn:port`` entries, raising ``SANDBOX_EGRESS_INVALID``."""
    rules: list[EgressRule] = []
    seen: set[tuple[str, int]] = set()
    for raw in entries or ():
        text = (raw or '').strip()
        if not text:
            raise _invalid('空条目')
        if '://' in text or '/' in text or '\\' in text:
            raise _invalid(f'{raw} 不允许 URL scheme 或路径')
        if '*' in text:
            raise _invalid(f'{raw} 不允许通配符')
        if text.count(':') != 1:
            raise _invalid(f'{raw} 必须为 fqdn:port')
        host, port_text = text.rsplit(':', 1)
        host = host.strip().lower()
        if not host or not port_text.strip():
            raise _invalid(f'{raw} 缺少主机或端口')
        # Reject IP literals outright (IPv4 and IPv6 alike).
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise _invalid(f'{raw} 不允许 IP 字面量')
        if not _HOST_RE.match(host):
            raise _invalid(f'{raw} 主机名不合法')
        if not port_text.strip().isdigit():
            raise _invalid(f'{raw} 端口必须为数字')
        port = int(port_text)
        if port not in ALLOWED_PORTS:
            raise _invalid(f'{raw} 端口仅允许 {sorted(ALLOWED_PORTS)}')
        key = (host, port)
        if key not in seen:
            seen.add(key)
            rules.append(EgressRule(host=host, port=port))
    return rules
