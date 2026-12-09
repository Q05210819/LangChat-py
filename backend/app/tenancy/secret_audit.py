"""Audit (and optionally repair) stored configuration for leftover plaintext secrets.

Wave 5 moved every secret out of the configuration columns (MCP headers / ``mcpJson`` env,
connector specs, custom-tool parameter defaults, A2A endpoints). Rows created before that
migration may still contain plaintext. The audit scans those columns and reports, per
table/column, how many rows look unsafe and under which reason code — it **never** prints a
secret value.

Three modes share one implementation:

* ``--report-only`` prints the findings and always exits 0 (safe for a monitoring gate to
  run on a schedule);
* without a flag it exits 2 when any finding remains, so a release gate fails loudly;
* ``--fix`` migrates repairable plaintext into the encrypted ``credentials`` table and
  replaces the original field with a credential reference. It prints only
  ``migrated N / skipped M`` plus reason counts — never a value. A second run is a no-op
  for everything already migrated.

``--fix`` requires a configured master key / key ring. MCP rows go through
``app.mcp.rekey``; connector ``spec_json`` secrets become the connector's ``credential_id``
and are replaced in-place by ``{"$credential": id}``; custom-tool secret defaults become
credentials referenced the same way (there is no runtime resolver for parameter defaults,
so the caller must now supply the value as an argument); A2A URL userinfo is moved into a
``a2a:<peerId>`` credential and the URLs are stored without it. The A2A client sends the
credential as a Bearer token, so an operator must confirm that a migrated basic-auth
userinfo value is still the right shape — the audit never logs it.

An existing credential is never assumed to hold the plaintext being migrated: the fixer
decrypts it first and only reuses it when the value matches. A different value yields
``credential-value-mismatch``; a ciphertext that cannot be decrypted (unknown version or
corrupt) yields ``credential-undecryptable``. Both leave the row untouched and print no
value, so a stale credential can no longer silently win over the operator's plaintext.

``invalid-url`` / ``invalid-image`` / ``unparseable-*`` rows must be corrected by the
owner; the audit only reports their ids and reason, never the offending value.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit, urlunsplit

from sqlalchemy import select

from app.a2a.entities import A2APeer
from app.api.errors import PlatformError
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.principal import Principal
from app.connectors.entities import CustomTool, OpenApiConnector
from app.connectors.openapi import canonical_json, validate_url
from app.connectors.service import (
    _SECRET_NAME_RE,
    _SECRET_VALUE_RE,
    _SPEC_SECRET_FIELDS,
    _schema_has_secret_default,
    _spec_has_secret,
    credential_purpose,
)
from app.db import Database
from app.mcp.entities import McpServer
from app.mcp.rekey import rekey_tenant_secrets
from app.mcp.service import (
    _SECRET_ENV,
    CREDENTIAL_REF_KEY,
    ENVELOPE_KEY,
    HEADER_REFS_KEY,
    _validate_image,
    is_credential_ref,
    parse_headers,
)
from app.settings import Settings
from app.tenancy.context import tenant_bypass

A2A_CREDENTIAL_PURPOSE_PREFIX = 'a2a:'
FIX_ACTOR = 'system:secret-audit-fix'
# Distinct skip reasons for an existing credential that cannot simply be reused. Neither
# means "migrated": the row is left exactly as it was so a human can resolve the conflict.
CREDENTIAL_VALUE_MISMATCH = 'credential-value-mismatch'
CREDENTIAL_UNDECRYPTABLE = 'credential-undecryptable'
FAILED_SKIP_REASONS = frozenset({
    'migration-failed', CREDENTIAL_VALUE_MISMATCH, CREDENTIAL_UNDECRYPTABLE,
})


def a2a_credential_purpose(peer_id: str) -> str:
    return f'{A2A_CREDENTIAL_PURPOSE_PREFIX}{peer_id}'


@dataclass
class AuditReport:
    report_only: bool = True
    findings: list[dict] = field(default_factory=list)

    def add(self, table: str, column: str, reason: str, row_id: str) -> None:
        for finding in self.findings:
            if (
                finding['table'] == table
                and finding['column'] == column
                and finding['reason'] == reason
            ):
                finding['rows'] += 1
                finding['rowIds'].append(row_id)
                return
        self.findings.append({
            'table': table, 'column': column, 'reason': reason,
            'rows': 1, 'rowIds': [row_id],
        })

    @property
    def has_findings(self) -> bool:
        return bool(self.findings)

    def as_dict(self) -> dict:
        ordered = sorted(
            self.findings,
            key=lambda item: (item['table'], item['column'], item['reason']),
        )
        return {
            'reportOnly': self.report_only,
            'findings': ordered,
            'totalRows': sum(item['rows'] for item in ordered),
        }


def _audit_mcp(row: McpServer, report: AuditReport) -> None:
    if row.headers:
        refs = False
        try:
            parsed = json.loads(row.headers)
            refs = isinstance(parsed, dict) and isinstance(
                parsed.get(HEADER_REFS_KEY), dict,
            )
        except json.JSONDecodeError:
            parsed = None
        if refs:
            pass  # reference-based, no plaintext
        elif isinstance(parsed, dict) and ENVELOPE_KEY in parsed:
            report.add('aigc_mcp', 'headers', 'legacy-sealed-envelope', row.id)
        elif parse_headers(row.headers):
            report.add('aigc_mcp', 'headers', 'plaintext-headers', row.id)
        elif row.headers.strip() not in ('', '{}', 'null'):
            report.add('aigc_mcp', 'headers', 'unparseable-headers', row.id)

    if row.mcp_json:
        try:
            config = json.loads(row.mcp_json)
        except json.JSONDecodeError:
            config = None
        if not isinstance(config, dict):
            report.add('aigc_mcp', 'mcp_json', 'unparseable-mcp-json', row.id)
        elif _has_plaintext_env(config):
            report.add('aigc_mcp', 'mcp_json', 'plaintext-env-secret', row.id)

    for column, value, schemes, label in (
        ('sse_url', row.sse_url, ('http', 'https'), 'sseUrl'),
        ('docker_host', row.docker_host, ('tcp', 'ssh'), 'dockerHost'),
    ):
        if value:
            try:
                validate_url(value, schemes=schemes, label=label)
            except PlatformError:
                report.add('aigc_mcp', column, 'invalid-url', row.id)
    if row.docker_image:
        try:
            _validate_image(row.docker_image)
        except PlatformError:
            report.add('aigc_mcp', 'docker_image', 'invalid-image', row.id)


def _has_plaintext_env(node, *, in_env: bool = False) -> bool:
    if isinstance(node, dict):
        for key, value in node.items():
            child_env = in_env or key == 'env'
            if child_env and _SECRET_ENV.search(str(key)) and not is_credential_ref(value):
                return True
            if isinstance(value, (dict, list)) and _has_plaintext_env(value, in_env=child_env):
                return True
        return False
    if isinstance(node, list):
        return any(_has_plaintext_env(item, in_env=in_env) for item in node)
    return False


def _audit_connector(row: OpenApiConnector, report: AuditReport) -> None:
    try:
        spec = json.loads(row.spec_json or '{}')
    except json.JSONDecodeError:
        report.add('aigc_openapi_connector', 'spec_json', 'unparseable-spec', row.id)
        return
    if _spec_has_secret(spec):
        report.add('aigc_openapi_connector', 'spec_json', 'plaintext-spec-secret', row.id)


def _audit_custom_tool(row: CustomTool, report: AuditReport) -> None:
    try:
        schema = json.loads(row.parameters_json or '{}')
    except json.JSONDecodeError:
        report.add('aigc_custom_tool', 'parameters_json', 'unparseable-parameters', row.id)
        return
    if _schema_has_secret_default(schema):
        report.add('aigc_custom_tool', 'parameters_json', 'plaintext-parameter-default', row.id)


def _audit_peer(row: A2APeer, report: AuditReport) -> None:
    for column, value, label in (
        ('card_url', row.card_url, 'cardUrl'),
        ('interface_url', row.interface_url, 'interfaceUrl'),
    ):
        if value:
            try:
                validate_url(value, label=label)
            except PlatformError:
                report.add('aigc_a2a_peer', column, 'invalid-url', row.id)


async def audit_secrets(settings: Settings, database: Database, *, report_only: bool) -> AuditReport:
    """Scan every organization's configuration columns; never reads secret values out."""
    report = AuditReport(report_only=report_only)
    with tenant_bypass('tenancy.secret_audit: scan configuration rows across tenants'):
        async with database.sessions() as db:
            for row in await db.scalars(select(McpServer)):
                _audit_mcp(row, report)
            for row in await db.scalars(select(OpenApiConnector)):
                _audit_connector(row, report)
            for row in await db.scalars(select(CustomTool)):
                _audit_custom_tool(row, report)
            for row in await db.scalars(select(A2APeer)):
                _audit_peer(row, report)
    return report


# -- --fix ---------------------------------------------------------------------------


@dataclass
class FixReport:
    """Counts only: no secret, ciphertext, plaintext or URL value is ever recorded."""

    migrated: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, dict[str, int]] = field(default_factory=dict)
    failed: int = 0

    def add_migrated(self, table: str, count: int = 1) -> None:
        self.migrated[table] = self.migrated.get(table, 0) + count

    def add_skipped(self, table: str, reason: str, count: int = 1) -> None:
        reasons = self.skipped.setdefault(table, {})
        reasons[reason] = reasons.get(reason, 0) + count
        if reason in FAILED_SKIP_REASONS or reason.startswith('error:'):
            self.failed += count

    def as_dict(self) -> dict:
        return {
            'migrated': dict(sorted(self.migrated.items())),
            'skipped': {table: dict(sorted(reasons.items()))
                        for table, reasons in sorted(self.skipped.items())},
            'migratedTotal': sum(self.migrated.values()),
            'skippedTotal': sum(sum(reasons.values()) for reasons in self.skipped.values()),
        }


def _fix_principal(organization_id: str) -> Principal:
    """Internal service principal: ``CredentialService.save`` only needs org + actor id."""
    return Principal(
        kind='USER', subject_id=FIX_ACTOR, organization_id=organization_id,
        user_id=None, permissions=frozenset(),
    )


@dataclass(frozen=True)
class _StoredCredential:
    """An existing credential found for a row; ``value`` is ``None`` when undecryptable."""

    credential_id: str
    value: str | None


async def _stored_credential(
    db, service: CredentialService, organization_id: str,
    credential_id: str | None, purpose: str,
) -> _StoredCredential | None:
    """Find the credential a row already references, or one with its stable purpose.

    The plaintext is decrypted only for an in-memory comparison; callers never log it. A
    ciphertext that cannot be decrypted is reported as ``value=None`` instead of being
    treated as absent, so the fixer can refuse rather than silently store a second value.
    """
    if credential_id:
        try:
            value = await service.read(db, organization_id, credential_id)
        except ValueError:
            return _StoredCredential(credential_id, None)
        if value is not None:
            return _StoredCredential(credential_id, value)
    existing = await service.by_purpose(db, organization_id, purpose)
    if existing is None:
        return None
    try:
        value = service.decrypt(
            EncryptedSecret(existing.ciphertext, existing.key_version),
        )
    except ValueError:
        return _StoredCredential(existing.id, None)
    return _StoredCredential(existing.id, value)


async def _adopt_credential(
    db, service: CredentialService, organization_id: str, *,
    credential_id: str | None, purpose: str, value: str,
) -> tuple[str | None, str | None]:
    """Reuse an existing credential only when it decrypts to the same value.

    Returns ``(credential_id, None)`` on success, or ``(None, reason)`` when the row must
    be left untouched: the stored value differs or cannot be decrypted. The plaintext is
    never returned to the caller as text/log output.
    """
    stored = await _stored_credential(db, service, organization_id, credential_id, purpose)
    if stored is not None:
        if stored.value is None:
            return None, CREDENTIAL_UNDECRYPTABLE
        if stored.value != value:
            return None, CREDENTIAL_VALUE_MISMATCH
        return stored.credential_id, None
    credential = await service.save(
        db, _fix_principal(organization_id), purpose=purpose, value=value,
    )
    return credential.id, None


async def _fix_mcp(settings: Settings, database: Database, report: FixReport) -> None:
    mcp = await rekey_tenant_secrets(settings, database)
    if mcp.migrated:
        report.add_migrated('aigc_mcp', mcp.migrated)
    if mcp.already:
        report.add_skipped('aigc_mcp', 'already-migrated', mcp.already)
    if mcp.failed:
        report.add_skipped('aigc_mcp', 'migration-failed', mcp.failed)


def _spec_secret_values(spec: dict) -> list[str]:
    components = spec.get('components')
    schemes = components.get('securitySchemes') if isinstance(components, dict) else None
    if not isinstance(schemes, dict):
        return []
    values: list[str] = []
    for scheme in schemes.values():
        if not isinstance(scheme, dict):
            continue
        for name in _SPEC_SECRET_FIELDS:
            value = scheme.get(name)
            if isinstance(value, str) and value.strip():
                values.append(value)
    return values


async def _fix_connector(
    db, service: CredentialService, row: OpenApiConnector,
) -> str:
    try:
        spec = json.loads(row.spec_json or '{}')
    except json.JSONDecodeError:
        return 'unparseable-spec'
    if not isinstance(spec, dict):
        return 'unparseable-spec'
    values = _spec_secret_values(spec)
    if not values:
        return 'no-plaintext-secret'
    distinct = list(dict.fromkeys(values))
    if len(distinct) > 1:
        # One connector row has a single credential slot; refusing is safer than dropping
        # one of several distinct secrets.
        return 'multiple-distinct-secrets'
    credential_id, reason = await _adopt_credential(
        db, service, row.organization_id,
        credential_id=row.credential_id,
        purpose=credential_purpose(row.id),
        value=distinct[0],
    )
    if reason is not None:
        return reason
    row.credential_id = credential_id
    components = spec.get('components')
    schemes = components.get('securitySchemes') if isinstance(components, dict) else None
    for scheme in (schemes or {}).values():
        if not isinstance(scheme, dict):
            continue
        for name in _SPEC_SECRET_FIELDS:
            value = scheme.get(name)
            if isinstance(value, str) and value.strip():
                scheme[name] = {CREDENTIAL_REF_KEY: credential_id}
    row.spec_json = canonical_json(spec)
    return 'migrated'


def _iter_secret_defaults(node, property_name: str | None = None):
    """Yield schema nodes whose ``default`` is a plaintext secret (same rules as audit)."""
    if isinstance(node, dict):
        default = node.get('default')
        if default not in (None, '', {}, []) and not is_credential_ref(default):
            text = default if isinstance(default, str) else json.dumps(
                default, ensure_ascii=False,
            )
            if _SECRET_VALUE_RE.search(text) or (
                property_name is not None and _SECRET_NAME_RE.search(property_name)
            ):
                yield node
        properties = node.get('properties')
        if isinstance(properties, dict):
            for name, child in properties.items():
                yield from _iter_secret_defaults(child, str(name))
        for key in ('items', 'additionalProperties', 'allOf', 'anyOf', 'oneOf', 'not'):
            yield from _iter_secret_defaults(node.get(key), property_name)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_secret_defaults(item, property_name)


async def _fix_custom_tool(
    db, service: CredentialService, row: CustomTool,
) -> str:
    try:
        schema = json.loads(row.parameters_json or '{}')
    except json.JSONDecodeError:
        return 'unparseable-parameters'
    if not _schema_has_secret_default(schema):
        return 'no-plaintext-secret'
    nodes = list(_iter_secret_defaults(schema))
    if not nodes:
        return 'no-plaintext-secret'
    values = [
        node['default'] if isinstance(node['default'], str)
        else canonical_json(node['default'])
        for node in nodes
    ]
    distinct = list(dict.fromkeys(values))
    if len(distinct) > 1:
        return 'multiple-distinct-secrets'
    purpose = credential_purpose(row.id)
    credential_id, reason = await _adopt_credential(
        db, service, row.organization_id,
        credential_id=None, purpose=purpose, value=distinct[0],
    )
    if reason is not None:
        return reason
    for node in nodes:
        node['default'] = {CREDENTIAL_REF_KEY: credential_id}
    row.parameters_json = canonical_json(schema)
    return 'migrated'


def _split_userinfo(url: str) -> tuple[str | None, str]:
    """Return the decoded ``user:password`` (if any) and the URL with it removed."""
    parts = urlsplit(url)
    if '@' not in parts.netloc:
        return None, url
    userinfo, _, host = parts.netloc.rpartition('@')
    if not userinfo or not host:
        return None, url
    cleaned = urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
    return unquote(userinfo), cleaned


async def _fix_peer(db, service: CredentialService, row: A2APeer) -> str:
    secrets: list[str] = []
    cleaned: dict[str, str] = {}
    for column, label in (('card_url', 'cardUrl'), ('interface_url', 'interfaceUrl')):
        value = getattr(row, column)
        if not value:
            continue
        userinfo, cleaned_url = _split_userinfo(value)
        if userinfo is None:
            continue
        try:
            validate_url(cleaned_url, label=label)
        except PlatformError:
            return 'invalid-url'
        secrets.append(userinfo)
        cleaned[column] = cleaned_url
    if not secrets:
        return 'no-embedded-credential'
    distinct = list(dict.fromkeys(secrets))
    if len(distinct) > 1:
        return 'multiple-distinct-secrets'
    credential_id, reason = await _adopt_credential(
        db, service, row.organization_id,
        credential_id=row.credential_id,
        purpose=a2a_credential_purpose(row.id),
        value=distinct[0],
    )
    if reason is not None:
        return reason
    row.credential_id = credential_id
    for column, cleaned_url in cleaned.items():
        setattr(row, column, cleaned_url)
    return 'migrated'


async def _fix_rows(
    database: Database,
    model,
    table: str,
    fixer,
    service: CredentialService,
    report: FixReport,
) -> None:
    async with database.sessions() as db:
        row_ids = list(await db.scalars(select(model.id)))
    for row_id in row_ids:
        outcome = 'migration-failed'
        async with database.sessions() as db:
            try:
                async with db.begin():
                    row = await db.scalar(select(model).where(model.id == row_id))
                    if row is None:
                        continue
                    outcome = await fixer(db, service, row)
            except (PlatformError, ValueError, RuntimeError) as exc:
                # Reason code only: exception messages can contain driver detail.
                outcome = f'error:{getattr(exc, "code", None) or type(exc).__name__}'
        if outcome == 'migrated':
            report.add_migrated(table)
        else:
            report.add_skipped(table, outcome)


async def fix_secrets(settings: Settings, database: Database) -> FixReport:
    """Migrate repairable plaintext configuration into ``credentials``; counts only."""
    service = CredentialService(settings)
    if not service.ciphers:
        raise ValueError('未配置加密主密钥/密钥环，无法迁移明文凭据')
    report = FixReport()
    with tenant_bypass('tenancy.secret_audit --fix: migrate plaintext secrets across tenants'):
        await _fix_mcp(settings, database, report)
        await _fix_rows(
            database, OpenApiConnector, 'aigc_openapi_connector',
            _fix_connector, service, report,
        )
        await _fix_rows(
            database, CustomTool, 'aigc_custom_tool',
            _fix_custom_tool, service, report,
        )
        await _fix_rows(
            database, A2APeer, 'aigc_a2a_peer', _fix_peer, service, report,
        )
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m app.tenancy.secret_audit',
        description='扫描/迁移历史配置列中的明文密钥（不输出任何密文/明文值）',
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        '--report-only', action='store_true',
        help='只输出报告，即使发现问题也以 0 退出（用于监控）',
    )
    modes.add_argument(
        '--fix', action='store_true',
        help='把可修复的明文迁移进加密凭据表（幂等，只输出迁移/跳过计数）',
    )
    return parser


async def _main_async(args: argparse.Namespace, settings: Settings, database: Database) -> int:
    try:
        if getattr(args, 'fix', False):
            fix_report = await fix_secrets(settings, database)
            print(json.dumps(fix_report.as_dict(), ensure_ascii=False, indent=2))
            if fix_report.failed:
                print(
                    'ERROR SECRET_FIX_INCOMPLETE: '
                    f'{fix_report.failed} 行迁移失败，需人工检查后重跑',
                    file=sys.stderr,
                )
                return 1
            return 0
        report = await audit_secrets(
            settings, database, report_only=args.report_only,
        )
    finally:
        await database.close()
    print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    if args.report_only or not report.has_findings:
        return 0
    print(
        f'ERROR SECRET_AUDIT_FINDINGS: {len(report.findings)} 类历史明文密钥需处理',
        file=sys.stderr,
    )
    return 2


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    settings = Settings()
    database = Database(settings)
    try:
        return asyncio.run(_main_async(args, settings, database))
    except PlatformError as exc:
        print(f'ERROR {exc.code}: {exc.message}', file=sys.stderr)
        return 2
    except ValueError as exc:
        # Key-ring/config errors name versions only, never key material.
        print(f'ERROR SECRET_AUDIT_CONFIG: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':  # pragma: no cover - CLI entry point
    raise SystemExit(main())


__all__ = [
    'A2A_CREDENTIAL_PURPOSE_PREFIX',
    'AuditReport',
    'FixReport',
    'a2a_credential_purpose',
    'audit_secrets',
    'fix_secrets',
    'main',
]
