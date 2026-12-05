"""One-shot migration of legacy MCP secrets onto the credential store.

Historically an MCP row could carry header values in one of two plaintext-adjacent forms:

* a raw ``{name: value}`` JSON object (plaintext), or
* a sealed envelope ``{"__mcp_headers_v1__": ciphertext, "v": key_version}``.

New rows never do this: every header value and every secret-looking ``mcpJson`` ``env``
value is stored as an encrypted :class:`Credential` row, and the server row keeps only
credential ids. This command tightens the old rows in place:

* ``sealed`` rows are decrypted (when a master key is configured), their header values are
  re-saved as credentials, and the envelope is replaced by references;
* ``plaintext`` rows are encrypted and converted to references — but only when a master key
  is available;
* rows with no master key, or whose ciphertext cannot be decrypted, are **left untouched**,
  counted as failures, and make the process exit non-zero so the operator reports them.

The command is idempotent: re-running it re-verifies references and reuses credentials by
their stable ``mcp:<serverId>:header:<name>`` / ``mcp:<serverId>:env:<name>`` purpose, so a
second run migrates nothing and reports every row as already-migrated. It never prints a
secret value — only counts and reason codes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, dataclass, field

from sqlalchemy import select

from app.api.errors import PlatformError
from app.auth.credentials import CredentialService
from app.auth.entities import Credential
from app.auth.principal import Principal
from app.db import Database
from app.mcp.entities import McpServer
from app.mcp.service import (
    _SECRET_ENV,
    ENVELOPE_KEY,
    McpService,
    is_credential_ref,
    parse_headers,
)
from app.settings import Settings
from app.tenancy.context import tenant_bypass

REKEY_ACTOR = 'system:mcp-rekey'


@dataclass
class RekeyReport:
    servers: int = 0
    migrated: int = 0
    already: int = 0
    failed: int = 0
    credentials: int = 0
    failures: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def _system_principal(organization_id: str) -> Principal:
    return Principal(
        kind='USER',
        subject_id=REKEY_ACTOR,
        organization_id=organization_id,
        user_id=None,
        permissions=frozenset(),
    )


def _headers_plaintext(svc: McpService, raw: str) -> str:
    """Unwrap a legacy header column to plaintext JSON, or raise a counted failure."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PlatformError(
            'MCP_REKEY_HEADERS_INVALID', 'headers 不是合法 JSON，无法安全迁移', 400,
        ) from exc
    if not isinstance(parsed, dict):
        raise PlatformError(
            'MCP_REKEY_HEADERS_INVALID', 'headers 不是 JSON 对象，无法安全迁移', 400,
        )
    if ENVELOPE_KEY in parsed:
        # Raises ENCRYPTION_KEY_REQUIRED (no key) or ValueError (bad ciphertext); both are
        # caught by the caller and never write.
        return svc._open(raw) or ''
    return raw


def _json_has_ref(node) -> bool:
    """True when any ``{"$credential": id}`` reference already exists in the config."""
    if is_credential_ref(node):
        return True
    if isinstance(node, dict):
        return any(_json_has_ref(value) for value in node.values())
    if isinstance(node, list):
        return any(_json_has_ref(item) for item in node)
    return False


def _json_has_env_secret(node, *, in_env: bool = False) -> bool:
    """True when a secret-looking ``env`` value is still plaintext (needs migration)."""
    if isinstance(node, dict):
        for key, value in node.items():
            child_env = in_env or key == 'env'
            if child_env and _SECRET_ENV.search(str(key)) and not is_credential_ref(value):
                return True
            if isinstance(value, (dict, list)) and _json_has_env_secret(value, in_env=child_env):
                return True
        return False
    if isinstance(node, list):
        return any(_json_has_env_secret(item, in_env=in_env) for item in node)
    return False


async def _rekey_row(svc: McpService, db, row: McpServer) -> bool:
    """Migrate one server row in place. Returns True when anything changed."""
    principal = _system_principal(row.organization_id)
    changed = False

    if row.headers:
        refs = svc._header_refs(row.headers)
        if refs:
            # Already reference-based: verify every id decrypts inside this organization.
            for name, cid in refs.items():
                value = await svc.credentials.read(db, row.organization_id, cid)
                if value is None:
                    raise PlatformError(
                        'MCP_REKEY_REF_UNRESOLVED',
                        f'header {name} 引用的凭据缺失或不属于该组织', 500,
                    )
        else:
            plaintext = _headers_plaintext(svc, row.headers)
            if parse_headers(plaintext):
                await svc._store_headers(db, principal, row, plaintext)
                changed = True
            elif row.headers.strip() not in ('', '{}', 'null'):
                raise PlatformError(
                    'MCP_REKEY_HEADERS_INVALID', 'headers 无有效键值，无法安全迁移', 400,
                )

    if row.mcp_json:
        try:
            parsed_json = json.loads(row.mcp_json)
        except json.JSONDecodeError as exc:
            raise PlatformError(
                'MCP_REKEY_JSON_INVALID', 'mcpJson 不是合法 JSON，无法安全迁移', 400,
            ) from exc
        if not isinstance(parsed_json, dict):
            raise PlatformError(
                'MCP_REKEY_JSON_INVALID', 'mcpJson 不是 JSON 对象，无法安全迁移', 400,
            )
        before = row.mcp_json
        # Rewrite when a secret env value is still plaintext, or when references exist and
        # must be re-verified (idempotent second pass validates them here).
        if _json_has_env_secret(parsed_json) or _json_has_ref(parsed_json):
            await svc._store_mcp_json(db, principal, row, before)
            if row.mcp_json != before:
                changed = True

    return changed


async def rekey_tenant_secrets(settings: Settings, database: Database) -> RekeyReport:
    """Migrate every organization's legacy MCP secrets; never writes plaintext."""
    credentials = CredentialService(settings)
    svc = McpService(credentials=credentials)
    report = RekeyReport()

    with tenant_bypass('mcp.rekey: migrate legacy plaintext/sealed MCP secrets across tenants'):
        async with database.sessions() as db:
            server_ids = list(await db.scalars(select(McpServer.id)))
        report.servers = len(server_ids)

        for server_id in server_ids:
            async with database.sessions() as db:
                try:
                    async with db.begin():
                        row = await db.scalar(
                            select(McpServer).where(McpServer.id == server_id),
                        )
                        if row is None:
                            continue
                        changed = await _rekey_row(svc, db, row)
                    if changed:
                        report.migrated += 1
                    else:
                        report.already += 1
                except (PlatformError, ValueError, RuntimeError) as exc:
                    report.failed += 1
                    report.failures.append({
                        'serverId': server_id,
                        'reason': getattr(exc, 'code', None) or type(exc).__name__,
                    })

        async with database.sessions() as db:
            rows = list(await db.scalars(
                select(Credential.id).where(Credential.purpose.like('mcp:%')),
            ))
            report.credentials = len(rows)

    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m app.mcp.rekey',
        description='将历史 MCP 明文/封存凭据迁移到加密凭据表（幂等，跨全部租户）',
    )
    return parser


async def _main_async(settings: Settings, database: Database) -> int:
    try:
        report = await rekey_tenant_secrets(settings, database)
    finally:
        await database.close()
    print(json.dumps(report.as_dict(), ensure_ascii=False))
    if report.failed:
        print(
            f'ERROR MCP_REKEY_INCOMPLETE: {report.failed} 行未能迁移，需人工介入',
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    _build_parser().parse_args(argv)
    settings = Settings()
    database = Database(settings)
    try:
        return asyncio.run(_main_async(settings, database))
    except PlatformError as exc:
        print(f'ERROR {exc.code}: {exc.message}', file=sys.stderr)
        return 2


if __name__ == '__main__':  # pragma: no cover - CLI entry point
    raise SystemExit(main())


__all__ = ['RekeyReport', 'main', 'rekey_tenant_secrets']
