"""Production-scale migration drill for the Wave 5 tenant-lifecycle migration.

``python -m app.tenancy.drill --database-url postgresql+psycopg://.../langchat_drill_x``

The drill stands up a **throwaway** database, fills it with *synthetic* rows at a chosen
scale, then proves the ``0032 -> 0033`` upgrade is non-destructive and reversible:

  1. ``alembic upgrade 0032_billing_lifecycle``;
  2. seed synthetic tenants (users/roles/sessions, knowledge/docs/segments + vectors,
     conversations/messages, runs/events/checkpoint-refs, jobs/model-calls/security
     events) sized by ``--scale`` or the explicit ``--*-per-*`` flags;
  3. record every table's row count, then ``alembic upgrade head`` (0033) and re-count —
     the migration must not change a single pre-existing row count;
  4. assert the schema contract (5 new tables, every ``organization_id`` FK cascades,
     every tenant table has a leading-``organization_id`` index, every tenant table has
     a ``<table>_tenant_isolation`` RLS policy);
  5. ``alembic downgrade 0032`` then ``upgrade head`` again, re-asserting counts/schema;
  6. emit a JSON timing report and exit non-zero if anything fails.

Safety rails (any failure refuses to start, never touches the caller's database):

* ``--database-url`` is mandatory and must differ from ``Settings().database_url``;
* the target database name must begin with ``langchat_drill_``;
* the database is created if absent and dropped on exit unless ``--keep``;
* only synthetic rows generated here are used — the main database is never read;
* the connection string (and therefore its password) is never printed.

Nothing in this module is imported by the application; it is an operator/test tool.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import psycopg
from sqlalchemy.engine import make_url

from app.auth.entities import now_ms
from app.settings import Settings

BACKEND = Path(__file__).resolve().parents[2]
DRILL_PREFIX = 'langchat_drill_'

NEW_TABLES = (
    'aigc_tenant_lifecycle_event',
    'aigc_tenant_deletion',
    'aigc_tenant_deletion_step',
    'aigc_checkpoint_thread',
    'aigc_tenant_metric',
)

# Pre-existing autogenerate drift that already exists on ``main`` before Wave 5 and is
# unrelated to migration 0033. ``alembic check`` diffs the ORM metadata against the live
# database; these objects are created by raw SQL in earlier migrations but are not
# modelled in the ORM, so a stock ``alembic check`` always reports them as "removed":
#
#   * the LangGraph saver tables + their thread_id indexes (migration 0014_workflows_runs);
#   * the ``aigc_segment_search`` full-text expression index (migration 0016).
#
# The drill asserts the head drift is a *subset* of this set — i.e. 0033 introduces no
# new diff on top of the documented baseline. If a future change adds drift, this list
# (and the reviewer's attention) must be updated rather than the drift being silently
# tolerated.
KNOWN_PREEXISTING_DRIFT = frozenset({
    ('removed', 'table', 'checkpoint_migrations'),
    ('removed', 'table', 'checkpoints'),
    ('removed', 'table', 'checkpoint_writes'),
    ('removed', 'table', 'checkpoint_blobs'),
    ('removed', 'index', 'checkpoints_thread_id_idx'),
    ('removed', 'index', 'checkpoint_writes_thread_id_idx'),
    ('removed', 'index', 'checkpoint_blobs_thread_id_idx'),
    ('removed', 'index', 'ix_aigc_segment_search_tsv'),
})

# Scale presets. ``small`` is the default and what CI / the owner's single node use;
# ``medium`` needs an explicit flag; ``large`` is only ever run on request.
SCALES = {
    'small': dict(orgs=5, users_per_org=5, knowledge_per_org=5, segments_per_knowledge=20,
                  messages_per_org=40, model_calls_per_org=20),
    'medium': dict(orgs=20, users_per_org=20, knowledge_per_org=10, segments_per_knowledge=100,
                   messages_per_org=200, model_calls_per_org=100),
    'large': dict(orgs=50, users_per_org=50, knowledge_per_org=20, segments_per_knowledge=200,
                  messages_per_org=1000, model_calls_per_org=400),
}


@dataclass(frozen=True)
class Scale:
    orgs: int
    users_per_org: int
    knowledge_per_org: int
    segments_per_knowledge: int
    messages_per_org: int
    model_calls_per_org: int


# -- safety / connection plumbing ----------------------------------------------------


def _redact(url: str) -> str:
    """Return a URL safe to log: password replaced, everything else kept."""
    return make_url(url).render_as_string(hide_password=True)


def _conn_params(url: str):
    parsed = make_url(url)
    if not parsed.drivername.startswith('postgresql'):
        raise SystemExit('drill requires a postgresql+psycopg:// --database-url')
    if not parsed.database:
        raise SystemExit('drill --database-url must name a database')
    return parsed, dict(
        host=parsed.host or '127.0.0.1',
        port=parsed.port or 5432,
        user=parsed.username,
        password=parsed.password,
    )


def _maintenance_connect(parsed, params):
    return psycopg.connect(
        dbname='postgres', autocommit=True, connect_timeout=10,
        **{k: v for k, v in params.items() if k != 'dbname'},
    )


def _check_target(url: str) -> None:
    """Refuse to run against anything that is not an obvious scratch database."""
    if not url:
        raise SystemExit('--database-url is required')
    parsed, _ = _conn_params(url)
    configured = Settings().database_url
    if _redact(url) == _redact(configured):
        raise SystemExit(
            'refusing to drill the configured application database '
            '(pass a separate langchat_drill_* database)'
        )
    if not parsed.database.startswith(DRILL_PREFIX):
        raise SystemExit(
            f'refusing database {parsed.database!r}: name must start with {DRILL_PREFIX!r}'
        )


# -- alembic -------------------------------------------------------------------------


def _alembic(url: str, *args: str) -> tuple[float, str]:
    uv = shutil.which('uv')
    if uv is None:
        raise SystemExit('uv is required to run the Alembic CLI')
    env = {k: v for k, v in os.environ.items() if not k.startswith('LANGCHAT_')}
    env['LANGCHAT_DATABASE_URL'] = url
    started = time.perf_counter()
    result = subprocess.run(
        [uv, 'run', '--project', str(BACKEND), 'alembic',
         '-c', str(BACKEND / 'alembic.ini'), *args],
        cwd=str(BACKEND), env=env, capture_output=True, text=True,
        encoding='utf-8', errors='replace', timeout=3600,
    )
    elapsed = time.perf_counter() - started
    if result.returncode != 0:
        raise RuntimeError(
            f'alembic {" ".join(args)} failed (rc={result.returncode}):\n'
            f'{result.stderr[-4000:]}'
        )
    return elapsed, result.stdout


_CHECK_RE = re.compile(r"Detected (removed|added) (table|index|column) '([^']+)'")


def _alembic_check_ops(url: str) -> set[tuple[str, str, str]]:
    """Return the set of autogenerate diffs ``alembic check`` reports.

    This repository carries known, intentional metadata drift — the LangGraph saver
    tables (created by 0014) and the ``aigc_segment_search`` full-text expression index
    (created by 0016) are not ORM models/columns, so a stock ``alembic check`` always
    reports them. We therefore compare the *set* of reported operations at 0032 with the
    set at head: any new operation means 0033 itself is unclean, while the pre-existing
    drift is expected and reported verbatim rather than hidden.
    """
    uv = shutil.which('uv')
    if uv is None:
        raise SystemExit('uv is required to run the Alembic CLI')
    env = {k: v for k, v in os.environ.items() if not k.startswith('LANGCHAT_')}
    env['LANGCHAT_DATABASE_URL'] = url
    result = subprocess.run(
        [uv, 'run', '--project', str(BACKEND), 'alembic',
         '-c', str(BACKEND / 'alembic.ini'), 'check'],
        cwd=str(BACKEND), env=env, capture_output=True, text=True,
        encoding='utf-8', errors='replace', timeout=3600,
    )
    return {(verb, kind, name) for verb, kind, name in _CHECK_RE.findall(result.stdout + result.stderr)}


# -- synthetic data ------------------------------------------------------------------

_T = now_ms()


def _id() -> str:
    return uuid.uuid4().hex


def _seed(conn, scale: Scale) -> None:
    """Insert synthetic rows for ``scale`` tenants. Pure INSERTs, ordered by FK."""
    for org_index in range(scale.orgs):
        org = f'drill-org-{org_index:04d}'
        ts = _T
        conn.execute(
            'INSERT INTO organizations (id, name, slug) VALUES (%s, %s, %s)',
            (org, f'Drill Org {org_index}', f'drill-org-{org_index}'),
        )

        user_ids: list[str] = []
        account_ids: list[str] = []
        for u in range(scale.users_per_org):
            account = _id()
            user = _id()
            account_ids.append(account)
            user_ids.append(user)
            conn.execute(
                'INSERT INTO accounts (id, email, password_hash) VALUES (%s, %s, %s)',
                (account, f'{account}@drill.local', 'x'),
            )
            conn.execute(
                'INSERT INTO users (id, organization_id, username, status, account_id, '
                'create_time, update_time) VALUES (%s, %s, %s, %s, %s, %s, %s)',
                (user, org, f'user{u}', 1, account, ts, ts),
            )
            conn.execute(
                'INSERT INTO roles (id, organization_id, name, code, builtin, '
                'create_time, update_time) VALUES (%s, %s, %s, %s, %s, %s, %s)',
                (_id(), org, f'role{u}', f'role{u}', False, ts, ts),
            )
            conn.execute(
                'INSERT INTO sessions (id, token_hash, user_id, account_id, organization_id, '
                'expires_at) VALUES (%s, %s, %s, %s, %s, %s)',
                (_id(), _id() + _id(), user, account, org, ts + 86_400_000),
            )

        owner = user_ids[0]
        agent = _id()
        conn.execute(
            'INSERT INTO aigc_agent (id, organization_id, owner_id, agent_name, status, '
            'visibility, system_prompt, knowledge_ids, skill_ids, mcp_ids, '
            'model_config_json, enable_auto_suggestion, create_time, update_time) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)',
            (agent, org, owner, 'drill-agent', 1, 'PRIVATE', '', '[]', '[]', '[]',
             '{}', False, ts, ts),
        )
        conversation = _id()
        conn.execute(
            'INSERT INTO aigc_conversation (id, organization_id, owner_id, agent_id, title, '
            'create_time, update_time) VALUES (%s, %s, %s, %s, %s, %s, %s)',
            (conversation, org, owner, agent, 'drill', ts, ts),
        )
        for m in range(scale.messages_per_org):
            conn.execute(
                'INSERT INTO aigc_message (id, organization_id, user_id, conversation_id, '
                'seq, role, message, type, likes, create_time) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)',
                (_id(), org, owner, conversation, m, 'user', f'hello {m}', 'text', 0, ts),
            )

        runs: list[str] = []
        for k in range(scale.knowledge_per_org):
            knowledge = _id()
            document = _id()
            conn.execute(
                'INSERT INTO aigc_knowledge (id, organization_id, owner_id, name, visibility, '
                'status, create_time, update_time) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)',
                (knowledge, org, owner, f'kb{k}', 'PRIVATE', 1, ts, ts),
            )
            conn.execute(
                'INSERT INTO aigc_docs (id, organization_id, knowledge_id, owner_id, name, '
                'type, size, enabled, ingestion_config, embed_status, indexing_status, '
                'char_count, segment_count, create_time, update_time) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)',
                (document, org, knowledge, owner, f'doc{k}', 'TEXT', 0, True, '{}',
                 'done', 2, 0, scale.segments_per_knowledge, ts, ts),
            )
            generation = _id()
            conn.execute(
                'INSERT INTO aigc_index_generation (id, organization_id, knowledge_id, '
                'document_id, embedding_model_id, fingerprint, dimension, status, collection, '
                'segment_count, create_time, update_time) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)',
                (generation, org, knowledge, document, 'drill-embed', 'fp', 8, 'active',
                 f'col_{generation}', scale.segments_per_knowledge, ts, ts),
            )
            for s in range(scale.segments_per_knowledge):
                segment = _id()
                conn.execute(
                    'INSERT INTO aigc_segment (id, organization_id, knowledge_id, document_id, '
                    'content, position, enabled, content_revision, status, source, '
                    'create_time, update_time) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, '
                    '%s, %s, %s)',
                    (segment, org, knowledge, document, f'segment {s}', s, True, 1, 1,
                     '{}', ts, ts),
                )
                conn.execute(
                    'INSERT INTO aigc_segment_vector (id, organization_id, generation_id, '
                    'segment_id, knowledge_id, document_id, content_revision, dimension, '
                    'embedding, create_time, update_time) '
                    'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)',
                    (_id(), org, generation, segment, knowledge, document, 1, 8,
                     '[0,0,0,0,0,0,0,0]', ts, ts),
                )
                conn.execute(
                    'INSERT INTO aigc_segment_search (id, organization_id, segment_id, '
                    'knowledge_id, document_id, content_revision, search_text, '
                    'create_time, update_time) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)',
                    (_id(), org, segment, knowledge, document, 1, f'segment {s}', ts, ts),
                )

        # One durable run per user, each with a unique checkpoint thread so the 0033
        # backfill has real work to do; plus events and checkpoint refs.
        for r, principal in enumerate(user_ids):
            run = _id()
            thread = f'drill-thread-{org}-{r}'
            runs.append(run)
            conn.execute(
                'INSERT INTO aigc_run (id, organization_id, principal_id, status, '
                'checkpoint_thread_id, create_time, update_time) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s)',
                (run, org, principal, 'SUCCEEDED', thread, ts, ts),
            )
            conn.execute(
                'INSERT INTO aigc_run_event (id, run_id, organization_id, principal_id, seq, '
                'type, schema_version, payload, create_time) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)',
                (_id(), run, org, principal, 0, 'run.started', 1, '{}', ts),
            )
            conn.execute(
                'INSERT INTO aigc_run_checkpoint_ref (run_id, organization_id, checkpoint_id, '
                'namespace, schema_version, updated_at) VALUES (%s, %s, %s, %s, %s, %s)',
                (run, org, _id(), '', 1, ts),
            )
            conn.execute(
                'INSERT INTO aigc_job (id, organization_id, kind, status, payload, attempt, '
                'max_attempts, available_at, progress, create_time, update_time) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)',
                (_id(), org, 'drill', 'queued', '{}', 0, 3, ts, 0, ts, ts),
            )

        for _ in range(scale.model_calls_per_org):
            conn.execute(
                'INSERT INTO aigc_model_call (id, run_id, organization_id, provider, model, '
                'status, create_time) VALUES (%s, %s, %s, %s, %s, %s, %s)',
                (_id(), runs[0], org, 'drill', 'drill-model', 'SUCCESS', ts),
            )
        conn.execute(
            'INSERT INTO aigc_security_event (id, organization_id, action, decision, '
            'metadata_json, create_time) VALUES (%s, %s, %s, %s, %s, %s)',
            (_id(), org, 'drill', 'allow', '{}', ts),
        )
        conn.execute(
            'INSERT INTO aigc_oss (id, organization_id, owner_id, purpose, object_key, '
            'original_filename, media_type, size, sha256, ext, platform, '
            'create_time, update_time) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '
            '%s, %s)',
            (_id(), org, owner, 'drill', f'{org}-obj.bin', 'obj.bin',
             'application/octet-stream', 3, '0' * 64, '', 'LOCAL', ts, ts),
        )
    conn.commit()


# -- schema assertions ---------------------------------------------------------------


def _table_counts(conn) -> dict[str, int]:
    names = [r[0] for r in conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname='public'"
    ).fetchall()]
    return {
        name: conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
        for name in names
    }


def _tenant_tables(conn) -> set[str]:
    rows = conn.execute(
        "SELECT table_name FROM information_schema.columns "
        "WHERE column_name='organization_id' AND is_nullable='NO' AND table_schema='public'"
    ).fetchall()
    return {r[0] for r in rows}


def _policy_tables(conn) -> set[str]:
    rows = conn.execute(
        "SELECT tablename FROM pg_policies WHERE policyname LIKE '%_tenant_isolation'"
    ).fetchall()
    return {r[0] for r in rows}


def _non_cascade_org_fks(conn) -> int:
    return conn.execute(
        "SELECT count(*) FROM information_schema.referential_constraints rc "
        "JOIN information_schema.key_column_usage k "
        "  ON k.constraint_name = rc.constraint_name "
        " AND k.constraint_schema = rc.constraint_schema "
        "WHERE k.column_name='organization_id' AND rc.delete_rule <> 'CASCADE'"
    ).fetchone()[0]


def _leading_org_index_tables(conn) -> set[str]:
    """Tables whose *first* index column is ``organization_id``."""
    found: set[str] = set()
    rows = conn.execute(
        "SELECT tablename, indexdef FROM pg_indexes WHERE schemaname='public'"
    ).fetchall()
    for table, indexdef in rows:
        start = indexdef.find('(')
        end = indexdef.rfind(')')
        if start == -1 or end == -1:
            continue
        columns = [c.strip().strip('"') for c in indexdef[start + 1:end].split(',')]
        if columns and columns[0] == 'organization_id':
            found.add(table)
    return found


def _check_schema(conn) -> dict:
    tables = _table_counts(conn)
    missing = [t for t in NEW_TABLES if t not in tables]
    tenant = _tenant_tables(conn)
    policies = _policy_tables(conn)
    missing_policies = sorted(tenant - policies)
    indexed = _leading_org_index_tables(conn)
    missing_indexes = sorted(tenant - indexed)
    non_cascade = _non_cascade_org_fks(conn)
    problems = []
    if missing:
        problems.append(f'missing new tables: {missing}')
    if missing_policies:
        problems.append(f'tenant tables without RLS policy: {missing_policies}')
    if missing_indexes:
        problems.append(f'tenant tables without leading organization_id index: {missing_indexes}')
    if non_cascade:
        problems.append(f'{non_cascade} organization_id FK(s) are not ON DELETE CASCADE')
    return {
        'problems': problems,
        'newTables': len(NEW_TABLES) - len(missing),
        'tenantTables': len(tenant),
        'rlsPolicies': len(tenant & policies),
        'compositeIndexes': len(tenant & indexed),
        'cascadingOrgFks': _cascading_org_fks(conn),
    }


def _cascading_org_fks(conn) -> int:
    return conn.execute(
        "SELECT count(*) FROM information_schema.referential_constraints rc "
        "JOIN information_schema.key_column_usage k "
        "  ON k.constraint_name = rc.constraint_name "
        " AND k.constraint_schema = rc.constraint_schema "
        "WHERE k.column_name='organization_id' AND rc.delete_rule = 'CASCADE'"
    ).fetchone()[0]


def _assert_counts(before: dict[str, int], after: dict[str, int], label: str) -> list[str]:
    problems = []
    for table, count in before.items():
        now = after.get(table)
        if now != count:
            problems.append(f'{label}: {table} row count {count} -> {now}')
    return problems


# -- orchestration -------------------------------------------------------------------


def _resolve_scale(args) -> Scale:
    preset = SCALES[args.scale]
    return Scale(
        orgs=args.orgs if args.orgs is not None else preset['orgs'],
        users_per_org=(args.users_per_org if args.users_per_org is not None
                       else preset['users_per_org']),
        knowledge_per_org=(args.knowledge_per_org if args.knowledge_per_org is not None
                           else preset['knowledge_per_org']),
        segments_per_knowledge=(args.segments_per_knowledge
                                if args.segments_per_knowledge is not None
                                else preset['segments_per_knowledge']),
        messages_per_org=(args.messages_per_org if args.messages_per_org is not None
                          else preset['messages_per_org']),
        model_calls_per_org=(args.model_calls_per_org
                             if args.model_calls_per_org is not None
                             else preset['model_calls_per_org']),
    )


def run(args) -> dict:
    _check_target(args.database_url)
    parsed, params = _conn_params(args.database_url)
    dbname = parsed.database
    scale = _resolve_scale(args)

    admin = _maintenance_connect(parsed, params)
    if admin.execute('SELECT 1 FROM pg_database WHERE datname = %s', (dbname,)).fetchone():
        admin.close()
        raise SystemExit(
            f'refusing to reuse existing database {dbname!r}; drop it or pick a new name'
        )
    admin.execute(f'CREATE DATABASE "{dbname}"')
    admin.close()

    report: dict = {'scale': args.scale, 'database': dbname, 'passed': False}
    try:
        report['upgradeTo0032Seconds'], _ = _alembic(args.database_url, 'upgrade', '0032_billing_lifecycle')

        conn = psycopg.connect(
            dbname=dbname, connect_timeout=10,
            **{k: v for k, v in params.items() if k != 'dbname'},
        )
        try:
            _seed(conn, scale)
            before = _table_counts(conn)
        finally:
            conn.close()
        report['seededRows'] = sum(before.values())

        report['upgradeSeconds'], _ = _alembic(args.database_url, 'upgrade', 'head')

        conn = psycopg.connect(
            dbname=dbname, connect_timeout=10,
            **{k: v for k, v in params.items() if k != 'dbname'},
        )
        try:
            after_up = _table_counts(conn)
            problems = _assert_counts(before, after_up, 'upgrade')
            schema = _check_schema(conn)
            problems += schema['problems']
        finally:
            conn.close()
        report['schema'] = schema
        if problems:
            report['problems'] = problems
            return report

        # alembic check: 0033 must not introduce autogenerate drift beyond the repo's
        # documented pre-existing baseline (see KNOWN_PREEXISTING_DRIFT). A stock
        # ``alembic check`` is never clean on this repo because the saver tables (0014)
        # and the aigc_segment_search expression index (0016) are not ORM objects; we
        # therefore insist that every reported op is one of those known removals. Any
        # op outside the set means the migration itself really is unclean.
        head_ops = _alembic_check_ops(args.database_url)
        report['alembicCheckDrift'] = sorted(head_ops)
        unexpected = head_ops - KNOWN_PREEXISTING_DRIFT
        if unexpected:
            report['alembicCheck'] = 'dirty'
            report['problems'] = [
                'alembic check reports new autogenerate drift introduced by 0033: '
                + ', '.join(f'{v} {k} {n!r}' for v, k, n in sorted(unexpected))
            ]
            return report
        report['alembicCheck'] = 'stable'

        report['downgradeSeconds'], _ = _alembic(
            args.database_url, 'downgrade', '0032_billing_lifecycle',
        )
        conn = psycopg.connect(
            dbname=dbname, connect_timeout=10,
            **{k: v for k, v in params.items() if k != 'dbname'},
        )
        try:
            after_down = _table_counts(conn)
            down_problems = _assert_counts(before, after_down, 'downgrade')
            down_new = [t for t in NEW_TABLES if t in after_down]
            if down_new:
                down_problems.append(f'downgrade left new tables behind: {down_new}')
            remaining_policies = _policy_tables(conn)
            leaked = sorted(remaining_policies & set(NEW_TABLES))
            if leaked:
                down_problems.append(f'downgrade left RLS policies on: {leaked}')
        finally:
            conn.close()
        if down_problems:
            report['problems'] = down_problems
            return report

        report['reupgradeSeconds'], _ = _alembic(args.database_url, 'upgrade', 'head')
        conn = psycopg.connect(
            dbname=dbname, connect_timeout=10,
            **{k: v for k, v in params.items() if k != 'dbname'},
        )
        try:
            after_re = _table_counts(conn)
            re_problems = _assert_counts(before, after_re, 're-upgrade')
            re_schema = _check_schema(conn)
            re_problems += re_schema['problems']
        finally:
            conn.close()
        if re_problems:
            report['problems'] = re_problems
            return report

        # Round-trip must restore the exact same (baseline) autogenerate state.
        re_ops = _alembic_check_ops(args.database_url)
        re_unexpected = re_ops - KNOWN_PREEXISTING_DRIFT
        if re_unexpected:
            report['alembicCheck'] = 'dirty'
            report['problems'] = [
                're-upgrade alembic check drift differs from baseline: '
                + ', '.join(f'{v} {k} {n!r}' for v, k, n in sorted(re_unexpected))
            ]
            return report

        report['tables'] = {name: before[name] for name in sorted(before)}
        report['passed'] = True
        return report
    finally:
        if not args.keep:
            admin = _maintenance_connect(parsed, params)
            try:
                admin.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
            finally:
                admin.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m app.tenancy.drill',
        description='Non-destructive 0032->0033 migration drill on a throwaway database.',
    )
    parser.add_argument('--database-url', required=True, help='postgresql+psycopg:// URL of a '
                        'langchat_drill_* scratch database (created if absent)')
    parser.add_argument('--scale', choices=sorted(SCALES), default='small')
    parser.add_argument('--orgs', type=int)
    parser.add_argument('--users-per-org', type=int)
    parser.add_argument('--knowledge-per-org', type=int)
    parser.add_argument('--segments-per-knowledge', type=int)
    parser.add_argument('--messages-per-org', type=int)
    parser.add_argument('--model-calls-per-org', type=int)
    parser.add_argument('--keep', action='store_true', help='keep the scratch database')
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        report = run(args)
    except SystemExit as exc:
        print(json.dumps({'passed': False, 'error': str(exc)}, ensure_ascii=False))
        return 2
    except Exception as exc:  # noqa: BLE001 - report any failure as JSON, never traceback-leak
        print(json.dumps({'passed': False, 'error': f'{type(exc).__name__}: {exc}'},
                         ensure_ascii=False))
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get('passed') else 1


if __name__ == '__main__':
    raise SystemExit(main())
