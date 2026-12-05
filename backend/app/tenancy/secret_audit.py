"""Read-only audit of stored configuration for leftover plaintext secrets.

Wave 5 moved every secret out of the configuration columns (MCP headers / ``mcpJson`` env,
connector specs, custom-tool parameter defaults, A2A endpoints). Rows created before that
migration may still contain plaintext. This command scans those columns and reports, per
table/column, how many rows look unsafe and under which reason code — it **never** prints a
secret value and **never** rewrites a row.

Two modes share one implementation:

* ``--report-only`` prints the findings and always exits 0 (safe for a monitoring gate to
  run on a schedule);
* without the flag it exits 2 when any finding remains, so a release gate fails loudly.

A finding of ``legacy-sealed-envelope`` / ``plaintext-headers`` / ``plaintext-env-secret`` is
repairable with ``python -m app.mcp.rekey`` (given a master key). ``invalid-url`` /
``invalid-image`` / ``unparseable-*`` rows must be corrected by the owner; the audit only
reports their ids and reason, never the offending value.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, field

from sqlalchemy import select

from app.a2a.entities import A2APeer
from app.api.errors import PlatformError
from app.connectors.entities import CustomTool, OpenApiConnector
from app.connectors.openapi import validate_url
from app.connectors.service import _schema_has_secret_default, _spec_has_secret
from app.db import Database
from app.mcp.entities import McpServer
from app.mcp.service import (
    _SECRET_ENV,
    ENVELOPE_KEY,
    HEADER_REFS_KEY,
    _validate_image,
    is_credential_ref,
    parse_headers,
)
from app.settings import Settings
from app.tenancy.context import tenant_bypass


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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m app.tenancy.secret_audit',
        description='扫描历史配置列中的明文密钥（只读，不输出任何密文/明文值）',
    )
    parser.add_argument(
        '--report-only', action='store_true',
        help='只输出报告，即使发现问题也以 0 退出（用于监控）',
    )
    return parser


async def _main_async(args: argparse.Namespace, settings: Settings, database: Database) -> int:
    try:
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


if __name__ == '__main__':  # pragma: no cover - CLI entry point
    raise SystemExit(main())


__all__ = ['AuditReport', 'audit_secrets', 'main']
