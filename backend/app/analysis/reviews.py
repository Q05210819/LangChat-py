"""Query review, approval and idempotent execution for WS9.

A prepared query is a frozen snapshot: only the canonical SQL template (named bind
placeholders, never raw values) plus its hash is stored in ``aigc_query_review``; any bind
parameter values are encrypted with the application key and can only be replayed
server-side. A review is executed only after a reviewer approves *the exact stored hash*,
and only by the original requester. Execution re-validates the datasource, the enabled
tables, the semantic revision and the data-scope policy version, so any change between
prepare and execute yields ``QUERY_APPROVAL_STALE`` instead of running a stale query.
Results stream only in the execute response and are never written to the review, the
audit trail or an execution row.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp

from app.analysis.datasources import DatasourceService
from app.analysis.entities import (
    Datasource,
    DatasourceScopeRule,
    QueryExecution,
    QueryReview,
    SemanticModelRevision,
)
from app.analysis.executor import QueryResult, SqlExecutor
from app.analysis.semantic import (
    FieldRef,
    build_field_map,
    compile_predicate,
    validate_semantic_columns,
)
from app.analysis.sql_policy import dialect_for, validate_readonly_sql
from app.analysis.structure import parse_structure
from app.api.errors import PlatformError
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.entities import now_ms
from app.auth.principal import Principal
from app.governance.audit import SecurityEventService

STATUS_PENDING = 'PENDING'
STATUS_APPROVED = 'APPROVED'
STATUS_REJECTED = 'REJECTED'
RISK_LOW = 'LOW'
RISK_HIGH = 'HIGH'
REVIEW_PERMISSION = 'aigc:data-analysis:review'

_BIND_PLACEHOLDER = re.compile(r':([A-Za-z_]\w*)')


def _rename_bind_params(fragment: str, renamed: dict[str, str]) -> str:
    """Rename ``:name`` placeholders in a single pass.

    Replacing one placeholder at a time corrupts overlapping names: renaming ``p1``
    would also turn the already-rewritten ``p10`` into ``p00``. Matching the whole
    identifier and resolving it through ``renamed`` avoids both prefix collisions
    (``p1``/``p10``) and cascading rewrites (``p0 -> p1 -> p2``).
    """
    if not renamed:
        return fragment
    return _BIND_PLACEHOLDER.sub(
        lambda match: f':{renamed.get(match.group(1), match.group(1))}',
        fragment,
    )


def normalize_sql(sql: str) -> str:
    return (sql or '').strip().rstrip(';').strip()


def sql_hash(sql: str) -> str:
    return hashlib.sha256(normalize_sql(sql).encode('utf-8')).hexdigest()


def _parse(sql: str, db_type: str) -> list[exp.Expression]:
    try:
        return [item for item in sqlglot.parse(sql, read=dialect_for(db_type)) if item]
    except sqlglot.errors.ParseError:
        return []


def _table_names(sql: str, db_type: str) -> set[str]:
    names: set[str] = set()
    for statement in _parse(sql, db_type):
        for table in statement.find_all(exp.Table):
            if table.name:
                names.add(table.name.lower())
    return names


def _column_names(sql: str, db_type: str) -> set[str]:
    names: set[str] = set()
    for statement in _parse(sql, db_type):
        for column in statement.find_all(exp.Column):
            if column.name and column.name != '*':
                names.add(column.name.lower())
    return names


def assess_query_risk(
    sql: str, *,
    db_type: str,
    sensitive_columns: frozenset[str] = frozenset(),
    force_review: bool = False,
    semantic_enabled: bool = False,
) -> list[str]:
    """Return the ordered list of risk reasons; empty means the query may auto-run."""
    text = normalize_sql(sql)
    if not text:
        return ['empty']
    statements = _parse(text, db_type)
    if not statements:
        return ['unparsable']
    reasons: list[str] = []
    if len(statements) != 1:
        reasons.append('multi_statement')
    statement = statements[0]
    if force_review:
        reasons.append('policy_required')
    if sensitive_columns and (_column_names(text, db_type) & {
        name.lower() for name in sensitive_columns
    }):
        reasons.append('sensitive_column')
    if semantic_enabled:
        if len(_table_names(text, db_type)) > 1:
            reasons.append('complex_join')
        if not list(statement.find_all(exp.Where)):
            reasons.append('unbounded_scan')
    return reasons


def _scope_signature(rules: list[DatasourceScopeRule]) -> str:
    parts = sorted(
        f'{rule.id}:{rule.update_time}:{rule.enabled}:{rule.table_name}' for rule in rules
    )
    return hashlib.sha256('|'.join(parts).encode('utf-8')).hexdigest()[:16]


async def _enabled_rules(db: AsyncSession, datasource_id: str) -> list[DatasourceScopeRule]:
    rows = await db.scalars(select(DatasourceScopeRule).where(
        DatasourceScopeRule.datasource_id == datasource_id,
        DatasourceScopeRule.enabled.is_(True),
    ))
    return list(rows)


async def policy_version(
    db: AsyncSession, datasource: Datasource, semantic_revision_id: str | None,
) -> str:
    rules = await _enabled_rules(db, datasource.id)
    payload = '|'.join([
        datasource.id,
        datasource.structure_json or '',
        semantic_revision_id or '',
        _scope_signature(rules),
    ])
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class ExecutionResult:
    execution_id: str
    status: str
    result: QueryResult | None
    reused: bool


class QueryReviewService:
    def __init__(self, settings, executor: SqlExecutor | None = None):
        self.settings = settings
        self.executor = executor or SqlExecutor(settings)
        self.credentials = CredentialService(settings)
        self.security = SecurityEventService(settings)

    # ---- DTO helpers -------------------------------------------------------
    def _bind_summary(
        self, row: QueryReview,
    ) -> tuple[str, list[dict[str, str]] | None]:
        """Return ``(status, summary)`` without ever echoing a value.

        A corrupt ciphertext or an unknown key version yields ``unavailable`` with no
        summary, mirroring the loud ``ANALYSIS_CREDENTIAL_INVALID`` raised by the execute
        path. It must not decay into an empty list, which would look like "no parameters".
        """
        if not row.bind_params_ciphertext:
            return 'empty', []
        try:
            raw = self.credentials.decrypt(EncryptedSecret(
                row.bind_params_ciphertext, row.bind_params_key_version or '',
            ))
            params = json.loads(raw)
        except (ValueError, json.JSONDecodeError):
            return 'unavailable', None
        if not isinstance(params, dict):
            return 'unavailable', None
        summary: list[dict[str, str]] = []
        for name, value in params.items():
            if isinstance(value, bool):
                kind = 'BOOLEAN'
            elif isinstance(value, int):
                kind = 'INTEGER'
            elif isinstance(value, float):
                kind = 'NUMBER'
            elif isinstance(value, list):
                kind = 'ARRAY'
            else:
                kind = 'STRING'
            summary.append({'name': name, 'type': kind})
        return 'available', summary

    def dto(self, row: QueryReview) -> dict[str, Any]:
        try:
            reasons = json.loads(row.risk_reasons_json or '[]')
        except json.JSONDecodeError:
            reasons = []
        bind_summary_status, bind_summary = self._bind_summary(row)
        return {
            'id': row.id,
            'datasourceId': row.datasource_id,
            'status': row.status,
            'risk': RISK_HIGH if reasons else RISK_LOW,
            'riskReasons': reasons,
            'sqlTemplate': row.sql_template_with_bind_names,
            'sqlHash': row.sql_hash,
            'approvedHash': row.approved_hash,
            'requesterId': row.requester_id,
            'approverId': row.approver_id,
            'semanticRevisionId': row.semantic_revision_id,
            'decisionNote': row.decision_note,
            'policyVersion': row.policy_version,
            'expiry': row.expiry,
            'bindParamSummary': bind_summary,
            'bindParamSummaryStatus': bind_summary_status,
            'createTime': row.create_time,
            'updateTime': row.update_time,
        }

    async def _audit(
        self, db: AsyncSession, principal: Principal, action: str, decision: str,
        review: QueryReview, *, metadata: dict | None = None,
    ) -> None:
        await self.security.append(
            db,
            organization_id=review.organization_id,
            action=action,
            decision=decision,
            actor=principal.subject_id,
            resource_kind='query_review',
            resource_id=review.id,
            policy_version=review.policy_version,
            metadata=metadata,
        )

    # ---- create / prepare --------------------------------------------------
    async def create_review(
        self, db: AsyncSession, principal: Principal, datasource: Datasource,
        sql: str, *,
        semantic_revision_id: str | None = None,
        bind_params: dict[str, Any] | None = None,
        idempotency_scope: str | None = None,
        risk_reasons: list[str] | None = None,
    ) -> QueryReview:
        if not principal.user_id:
            raise PlatformError('AUTH_403', '仅用户可发起查询审核', 403)
        template = normalize_sql(sql)
        if not template:
            raise PlatformError('COMMON_400', 'SQL 不能为空', 400)
        # A review may only capture a query that is already known to be read-only and
        # scoped to authorised tables/columns; DDL, multi-statement, injection and
        # out-of-scope columns are rejected before anything is persisted.
        tables = parse_structure(datasource.structure_json)
        allowed_tables = frozenset(table.source_name for table in tables)
        schema = datasource.schema_name.strip()
        validate_readonly_sql(
            template, db_type=datasource.db_type, allowed_tables=allowed_tables,
            allowed_schemas=frozenset({schema}) if schema else None,
        )
        validate_semantic_columns(
            template, db_type=datasource.db_type,
            allowed={
                table.source_name: {column.source_name for column in table.columns}
                for table in tables
            },
        )
        reasons = (
            risk_reasons if risk_reasons is not None
            else assess_query_risk(template, db_type=datasource.db_type)
        )
        ciphertext = None
        key_version = None
        if bind_params:
            try:
                encrypted = self.credentials.encrypt(
                    json.dumps(bind_params, ensure_ascii=False, sort_keys=True),
                )
            except ValueError as exc:
                raise PlatformError(
                    'ANALYSIS_CREDENTIAL_UNAVAILABLE', '查询参数加密不可用', 500,
                ) from exc
            ciphertext, key_version = encrypted.ciphertext, encrypted.key_version
        review = QueryReview(
            organization_id=principal.organization_id,
            department_id=None,
            datasource_id=datasource.id,
            requester_id=principal.user_id,
            status=STATUS_PENDING,
            risk_reasons_json=json.dumps(reasons, ensure_ascii=False),
            sql_template_with_bind_names=template,
            sql_hash=sql_hash(template),
            bind_params_ciphertext=ciphertext,
            bind_params_key_version=key_version,
            policy_version=await policy_version(db, datasource, semantic_revision_id),
            semantic_revision_id=semantic_revision_id,
            idempotency_scope=idempotency_scope,
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        db.add(review)
        await db.flush()
        return review

    # ---- load / list -------------------------------------------------------
    async def load(
        self, db: AsyncSession, principal: Principal, review_id: str,
    ) -> QueryReview:
        row = await db.scalar(select(QueryReview).where(
            QueryReview.id == review_id,
            QueryReview.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '查询审核不存在', 404)
        if (
            row.requester_id != (principal.user_id or principal.subject_id)
            and REVIEW_PERMISSION not in principal.permissions
        ):
            # Do not reveal the existence of another user's review.
            raise PlatformError('COMMON_404', '查询审核不存在', 404)
        return row

    async def list(
        self, db: AsyncSession, principal: Principal, *, status: str | None = None,
    ) -> list[QueryReview]:
        query = select(QueryReview).where(
            QueryReview.organization_id == principal.organization_id,
        )
        if REVIEW_PERMISSION not in principal.permissions:
            # A plain requester only ever sees their own reviews.
            query = query.where(
                QueryReview.requester_id == (principal.user_id or principal.subject_id),
            )
        if status:
            query = query.where(QueryReview.status == status)
        rows = await db.scalars(query.order_by(
            QueryReview.create_time.desc(), QueryReview.id,
        ))
        return list(rows)

    # ---- decisions ---------------------------------------------------------
    async def approve(
        self, db: AsyncSession, principal: Principal, review_id: str, *,
        decision_note: str | None, approved_hash: str,
    ) -> QueryReview:
        row = await self.load(db, principal, review_id)
        if row.status != STATUS_PENDING:
            raise PlatformError('QUERY_REVIEW_NOT_PENDING', '仅 PENDING 审核可批准', 409)
        if not approved_hash or approved_hash != row.sql_hash:
            raise PlatformError('QUERY_APPROVAL_STALE', '批准的 SQL 哈希不匹配', 409)
        row.status = STATUS_APPROVED
        row.approver_id = principal.user_id or principal.subject_id
        row.approved_hash = approved_hash
        row.decision_note = decision_note
        row.expiry = now_ms() + int(self.settings.query_review_expiry_seconds * 1000)
        row.updater = principal.subject_id
        await db.flush()
        await self._audit(
            db, principal, 'analysis.query_review.approve', 'ALLOW', row,
            metadata={'sqlHash': row.sql_hash},
        )
        return row

    async def reject(
        self, db: AsyncSession, principal: Principal, review_id: str, *,
        decision_note: str | None,
    ) -> QueryReview:
        row = await self.load(db, principal, review_id)
        if row.status != STATUS_PENDING:
            raise PlatformError('QUERY_REVIEW_NOT_PENDING', '仅 PENDING 审核可拒绝', 409)
        row.status = STATUS_REJECTED
        row.approver_id = principal.user_id or principal.subject_id
        row.decision_note = decision_note
        row.updater = principal.subject_id
        await db.flush()
        await self._audit(
            db, principal, 'analysis.query_review.reject', 'DENY', row,
            metadata={'sqlHash': row.sql_hash},
        )
        return row

    # ---- execution ---------------------------------------------------------
    async def execute(
        self, db: AsyncSession, principal: Principal, review_id: str, *,
        idempotency_key: str,
    ) -> ExecutionResult:
        row = await self.load(db, principal, review_id)
        if row.requester_id != (principal.user_id or principal.subject_id):
            raise PlatformError('AUTH_403', '只有原请求者可执行该审核', 403)
        if row.status != STATUS_APPROVED:
            raise PlatformError('QUERY_REVIEW_NOT_APPROVED', '查询尚未批准', 409)
        if row.expiry is not None and now_ms() > row.expiry:
            raise PlatformError('QUERY_APPROVAL_STALE', '审核已过期，请重新准备', 409)
        if row.approved_hash != row.sql_hash:
            raise PlatformError('QUERY_APPROVAL_STALE', '批准哈希与 SQL 不一致', 409)

        datasource = await db.get(Datasource, row.datasource_id)
        if datasource is None or not datasource.enabled:
            raise PlatformError('QUERY_APPROVAL_STALE', '数据源已变更，请重新准备', 409)

        # Any policy drift (structure / semantic revision / row scope) invalidates approval.
        current_version = await policy_version(db, datasource, row.semantic_revision_id)
        if current_version != (row.policy_version or ''):
            raise PlatformError('QUERY_APPROVAL_STALE', '策略已变更，请重新准备', 409)

        tables = {
            table.source_name.lower(): table
            for table in parse_structure(datasource.structure_json)
        }
        allowed_tables = frozenset(tables)
        sql = row.sql_template_with_bind_names
        try:
            validate_readonly_sql(
                sql, db_type=datasource.db_type, allowed_tables=allowed_tables,
                allowed_schemas=None,
            )
        except PlatformError as exc:
            raise PlatformError('QUERY_APPROVAL_STALE', '当前授权已变化，请重新准备', 409) from exc

        field_map: dict[str, FieldRef] = {}
        if row.semantic_revision_id:
            revision = await db.get(SemanticModelRevision, row.semantic_revision_id)
            if revision is None:
                raise PlatformError('QUERY_APPROVAL_STALE', '语义版本已变更，请重新准备', 409)
            definition = json.loads(revision.definition_json or '{}')
            field_map = build_field_map(definition, list(tables.values()))

        existing = await db.scalar(select(QueryExecution).where(
            QueryExecution.query_review_id == row.id,
            QueryExecution.idempotency_key == idempotency_key,
        ))
        if existing is not None:
            return ExecutionResult(existing.id, existing.status, None, True)

        execution = QueryExecution(
            organization_id=row.organization_id,
            query_review_id=row.id,
            idempotency_key=idempotency_key,
            approved_hash=row.approved_hash or '',
            actor_id=principal.user_id or principal.subject_id,
            status='RUNNING',
            started_at=now_ms(),
            create_time=now_ms(),
        )
        db.add(execution)
        await db.flush()

        params: dict[str, Any] = {}
        if row.bind_params_ciphertext:
            try:
                params = json.loads(self.credentials.decrypt(EncryptedSecret(
                    row.bind_params_ciphertext, row.bind_params_key_version or '',
                )))
            except (ValueError, json.JSONDecodeError) as exc:
                raise PlatformError(
                    'ANALYSIS_CREDENTIAL_INVALID', '查询参数无法解密', 500,
                ) from exc

        final_sql = sql
        rules = await _enabled_rules(db, datasource.id)
        if rules:
            final_sql, scope_params = self._apply_scope_rules(row, field_map, rules, datasource)
            params = {**params, **scope_params}

        spec = await DatasourceService(self.settings).connection_spec(db, datasource)
        try:
            result = await self.executor.execute(
                spec, final_sql, allowed_tables=allowed_tables, params=params or None,
            )
        except PlatformError:
            execution.status = 'FAILED'
            execution.finished_at = now_ms()
            execution.error_code = 'ANALYSIS_QUERY_FAILED'
            await db.flush()
            raise

        execution.status = 'COMPLETED'
        execution.finished_at = now_ms()
        execution.row_count = result.row_count
        await db.flush()
        await self._audit(
            db, principal, 'analysis.query_review.execute', 'ALLOW', row,
            metadata={'sqlHash': row.sql_hash, 'rowCount': result.row_count},
        )
        return ExecutionResult(execution.id, 'COMPLETED', result, False)

    def _apply_scope_rules(
        self, review: QueryReview, field_map: dict[str, FieldRef],
        rules: list[DatasourceScopeRule], datasource: Datasource,
    ) -> tuple[str, dict[str, Any]]:
        fragments: list[str] = []
        params: dict[str, Any] = {}
        counter = 0
        requester = review.requester_id
        for rule in rules:
            try:
                predicate = json.loads(rule.row_filter_json or '{}')
            except json.JSONDecodeError:
                raise PlatformError('ANALYSIS_PREDICATE_INVALID', '行过滤策略无效', 400)
            if not predicate:
                continue
            if not field_map:
                raise PlatformError(
                    'ANALYSIS_PREDICATE_INVALID', '缺少语义字段映射，无法注入行过滤', 400,
                )
            fragment, rule_params = compile_predicate(
                predicate,
                fields=field_map,
                principal=Principal(
                    kind='USER', subject_id=requester,
                    organization_id=review.organization_id, user_id=requester,
                    permissions=frozenset(),
                ),
                db_type=datasource.db_type,
                ref_values={
                    'principal.userId': requester,
                    'principal.orgId': review.organization_id,
                },
                max_depth=self.settings.analysis_max_predicate_depth,
                max_nodes=self.settings.analysis_max_predicate_nodes,
                max_in=self.settings.analysis_max_in_values,
            )
            renamed: dict[str, str] = {}
            for name, value in rule_params.items():
                new_name = f'p{counter}'
                counter += 1
                renamed[name] = new_name
                params[new_name] = value
            fragment = _rename_bind_params(fragment, renamed)
            fragments.append(fragment)
        if not fragments:
            return review.sql_template_with_bind_names, params
        inner = review.sql_template_with_bind_names.strip().rstrip(';')
        combined = ' AND '.join(fragments)
        return f'SELECT * FROM ({inner}) AS lc_scope WHERE {combined}', params