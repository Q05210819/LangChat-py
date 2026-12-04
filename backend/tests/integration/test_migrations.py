"""Run the real Alembic CLI (`uv run alembic`) against throwaway databases.

Subprocesses get a scrubbed environment (no inherited LANGCHAT_* values) and run from a temp
directory so no developer .env is read; only placeholder credentials are used.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import URL

import app.a2a.entities  # noqa: F401  registers the ORM tables compared below
import app.agents.entities  # noqa: F401
import app.analysis.entities  # noqa: F401
import app.auth.entities  # noqa: F401
import app.connectors.entities  # noqa: F401
import app.files.entities  # noqa: F401
import app.governance.entities  # noqa: F401
import app.jobs.entities  # noqa: F401
import app.knowledge.entities  # noqa: F401
import app.mcp.entities  # noqa: F401
import app.media.entities  # noqa: F401
import app.memory.entities  # noqa: F401
import app.models.entities  # noqa: F401
import app.observability.entities  # noqa: F401
import app.prompts.entities  # noqa: F401
import app.runtime.entities  # noqa: F401
import app.sandbox.entities  # noqa: F401
import app.skills.entities  # noqa: F401
import app.workflows.entities  # noqa: F401
import app.workspace.entities  # noqa: F401
from app.db import Base

BACKEND = Path(__file__).resolve().parents[2]
UV = shutil.which('uv')
HEAD = '0022_accounts_membership'
ORM_MODULES = (
    'app.auth.entities', 'app.files.entities', 'app.models.entities',
    'app.knowledge.entities', 'app.jobs.entities', 'app.agents.entities',
    'app.runtime.entities', 'app.observability.entities', 'app.skills.entities',
    'app.mcp.entities', 'app.analysis.entities', 'app.prompts.entities',
    'app.workflows.entities', 'app.connectors.entities', 'app.a2a.entities',
    'app.memory.entities', 'app.governance.entities', 'app.workspace.entities',
    'app.sandbox.entities', 'app.media.entities',
)

pytestmark = pytest.mark.skipif(UV is None, reason='uv is required to run the Alembic CLI')


def alembic(cwd: Path, database_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith('LANGCHAT_')}
    env['LANGCHAT_DATABASE_URL'] = database_url
    result = subprocess.run(
        [UV, 'run', '--project', str(BACKEND), 'alembic', '-c', str(BACKEND / 'alembic.ini'),
         *args],
        cwd=cwd, env=env, capture_output=True, text=True, encoding='utf-8', errors='replace',
        timeout=180,
    )
    assert result.returncode == 0, f'alembic {" ".join(args)} failed:\n{result.stderr}'
    return result


def sqlite_url(path: Path, driver: str = 'sqlite+aiosqlite') -> URL:
    return URL.create(driver, database=path.as_posix())


def schema(path: Path) -> dict:
    engine = create_engine(sqlite_url(path, 'sqlite'))
    try:
        inspector = inspect(engine)
        return {
            table: {
                # Column order is not part of the schema contract: SQLite batch ALTER
                # appends columns, so compare the same (name, type, nullable) triples sorted.
                'columns': sorted((c['name'], str(c['type']), c['nullable'])
                                  for c in inspector.get_columns(table)),
                'primary_key': inspector.get_pk_constraint(table)['constrained_columns'],
                'foreign_keys': sorted(
                    (tuple(fk['constrained_columns']), fk['referred_table'],
                     tuple(fk['referred_columns']), fk['options'].get('ondelete'))
                    for fk in inspector.get_foreign_keys(table)
                ),
                'indexes': sorted((ix['name'], tuple(ix['column_names']), bool(ix['unique']))
                                  for ix in inspector.get_indexes(table)),
                'unique': sorted(tuple(uc['column_names'])
                                 for uc in inspector.get_unique_constraints(table)),
            }
            for table in inspector.get_table_names()
            if table != 'alembic_version'
        }
    finally:
        engine.dispose()


def orm_schema(path: Path) -> dict:
    # Other tests register extra tables on Base; compare only the modules migrated so far.
    tables = [m.local_table for m in Base.registry.mappers if m.class_.__module__ in ORM_MODULES]
    engine = create_engine(sqlite_url(path, 'sqlite'))
    try:
        Base.metadata.create_all(engine, tables=tables)
    finally:
        engine.dispose()
    return schema(path)


def version_rows(path: Path) -> list[tuple[str]]:
    engine = create_engine(sqlite_url(path, 'sqlite'))
    try:
        with engine.connect() as connection:
            return [tuple(row) for row in connection.exec_driver_sql(
                'SELECT version_num FROM alembic_version'
            )]
    finally:
        engine.dispose()


def test_sqlite_upgrade_is_repeatable_matches_orm_and_downgrades(tmp_path):
    # A literal '%' in the path proves the URL bypasses ConfigParser interpolation.
    database = tmp_path / 'pct%41dir' / 'langchat.db'
    database.parent.mkdir()
    url = sqlite_url(database).render_as_string()

    first = alembic(tmp_path, url, 'upgrade', 'head')
    assert f'-> {HEAD}' in first.stderr
    assert database.exists()
    assert version_rows(database) == [(HEAD,)]

    again = alembic(tmp_path, url, 'upgrade', 'head')
    assert 'Running upgrade' not in again.stderr
    assert version_rows(database) == [(HEAD,)]

    migrated = schema(database)
    assert migrated == orm_schema(tmp_path / 'orm.db')
    assert set(migrated) == {'accounts', 'user_organizations', 'account_trial_grants',
                             'organizations', 'users', 'roles', 'menus', 'user_roles',
                             'role_menus', 'sessions', 'credentials', 'aigc_oss',
                             'aigc_model', 'aigc_knowledge', 'aigc_agent',
                             'aigc_agent_revision', 'aigc_conversation', 'aigc_message',
                             'aigc_run', 'aigc_run_event', 'aigc_model_call',
                             'aigc_docs', 'aigc_segment', 'aigc_job',
                             'aigc_index_generation', 'aigc_segment_vector',
                             'aigc_skill', 'aigc_skill_version', 'aigc_mcp',
                             'aigc_datasource', 'aigc_agent_api_key',
                             'departments', 'user_departments', 'aigc_data_scope_grant',
                             'aigc_business_permission_map', 'aigc_prompt_template',
                             'aigc_prompt_template_revision', 'aigc_workflow',
                             'aigc_workflow_revision', 'aigc_workflow_template',
                             'aigc_workflow_template_revision', 'aigc_run_checkpoint_ref',
                             'aigc_openapi_connector', 'aigc_openapi_operation',
                             'aigc_custom_tool', 'aigc_a2a_peer', 'aigc_segment_search',
                             'aigc_memory', 'aigc_memory_embedding',
                             'aigc_conversation_summary', 'aigc_memory_setting',
                             'aigc_model_route', 'aigc_quota',
                             'aigc_quota_reservation', 'aigc_cost_alert',
                             'aigc_cost_alert_event', 'aigc_notification',
                             'aigc_content_policy', 'aigc_content_check',
                             'aigc_security_event', 'aigc_semantic_model',
                             'aigc_semantic_model_revision', 'aigc_query_review',
                             'aigc_query_execution', 'aigc_datasource_scope_rule',
                             'aigc_business_connector',
                             'aigc_workspace', 'aigc_workspace_file',
                             'aigc_sandbox_execution', 'aigc_media_task'}
    alembic(tmp_path, url, 'check')

    alembic(tmp_path, url, 'downgrade', 'base')
    assert schema(database) == {}
    assert version_rows(database) == []

    alembic(tmp_path, url, 'upgrade', 'head')
    assert schema(database) == migrated


def test_0018_upgrade_preserves_existing_rows(tmp_path):
    database = tmp_path / 'existing.db'
    url = sqlite_url(database).render_as_string()

    alembic(tmp_path, url, 'upgrade', '0017_memory')
    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO organizations (id, name) VALUES ('org-1', 'Existing Org')"
            )
    finally:
        engine.dispose()

    alembic(tmp_path, url, 'upgrade', 'head')
    assert version_rows(database) == [(HEAD,)]

    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.connect() as connection:
            rows = [tuple(row) for row in connection.exec_driver_sql(
                'SELECT id, name FROM organizations'
            )]
            tables = set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    assert rows == [('org-1', 'Existing Org')]
    assert {
        'aigc_model_route', 'aigc_quota', 'aigc_quota_reservation', 'aigc_cost_alert',
        'aigc_cost_alert_event', 'aigc_notification', 'aigc_content_policy',
        'aigc_content_check', 'aigc_security_event',
    } <= tables


def test_0022_backfills_accounts_memberships_and_slugs(tmp_path):
    database = tmp_path / 'backfill.db'
    url = sqlite_url(database).render_as_string()

    alembic(tmp_path, url, 'upgrade', '0017_memory')
    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO organizations (id, name) VALUES "
                "('org_default', 'Default Org'), ('org-2', 'Second Org')"
            )
            connection.exec_driver_sql(
                "INSERT INTO users (id, organization_id, username, password_hash, email, "
                "status, create_time, update_time) VALUES "
                "('u-alice', 'org_default', 'alice', 'hash-alice', 'Alice@Example.com', 1, "
                "111, 111), "
                "('u-bob', 'org-2', 'bob', 'hash-bob', NULL, 1, 222, 222)"
            )
    finally:
        engine.dispose()

    alembic(tmp_path, url, 'upgrade', 'head')

    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.connect() as connection:
            accounts = [tuple(row) for row in connection.exec_driver_sql(
                'SELECT id, email, password_hash FROM accounts ORDER BY email'
            )]
            user_links = [tuple(row) for row in connection.exec_driver_sql(
                'SELECT users.id, users.account_id, accounts.email FROM users '
                'JOIN accounts ON accounts.id = users.account_id ORDER BY users.id'
            )]
            memberships = [tuple(row) for row in connection.exec_driver_sql(
                'SELECT account_id, organization_id, user_id, status, is_default '
                'FROM user_organizations ORDER BY user_id'
            )]
            slugs = dict(tuple(row) for row in connection.exec_driver_sql(
                'SELECT id, slug FROM organizations'
            ))
            org_defaults = [tuple(row) for row in connection.exec_driver_sql(
                "SELECT status, data_region, settings_json FROM organizations "
                "WHERE id = 'org_default'"
            )]
    finally:
        engine.dispose()

    # Every user got exactly one account, with lowercased email or a unique placeholder.
    assert len(accounts) == 2
    assert accounts[0][1] == 'alice@example.com'
    assert accounts[0][2] == 'hash-alice'
    assert accounts[1][1] == 'u-bob@org_default.invalid'
    assert accounts[1][2] == 'hash-bob'

    # users.account_id points at those accounts.
    assert [row[0] for row in user_links] == ['u-alice', 'u-bob']
    assert user_links[0][1] and user_links[1][1]
    assert user_links[0][1] != user_links[1][1]
    assert user_links[0][2] == 'alice@example.com'
    assert user_links[1][2] == 'u-bob@org_default.invalid'

    # Active default membership rows, one per user, in the user's own organization.
    assert [(row[1], row[3], row[4]) for row in memberships] == [
        ('org_default', 'ACTIVE', 1), ('org-2', 'ACTIVE', 1),
    ]
    assert [row[0] for row in memberships] == [row[1] for row in user_links]

    # Slugs are unique: the legacy org keeps 'default', the rest derive from their id.
    assert slugs == {'org_default': 'default', 'org-2': 'org-org-2'}

    # NOT NULL organization columns fall back to their server defaults.
    assert org_defaults == [('ACTIVE', 'default', '{}')]


def test_offline_postgresql_sql_uses_orm_names_and_hides_encoded_password(tmp_path):
    placeholder = 'placeholder%25pw%40x'
    url = f'postgresql+psycopg://migration_test:{placeholder}@127.0.0.1:1/langchat_test'

    result = alembic(tmp_path, url, 'upgrade', 'head', '--sql')

    for ddl in (
        'CONSTRAINT users_organization_id_username_key UNIQUE (organization_id, username)',
        'CONSTRAINT sessions_token_hash_key UNIQUE (token_hash)',
        'REFERENCES users (id) ON DELETE CASCADE',
        'CREATE INDEX ix_sessions_expires_at ON sessions (expires_at)',
        'CREATE INDEX ix_aigc_oss_revoked_at ON aigc_oss (revoked_at)',
        'CREATE INDEX ix_aigc_agent_visibility ON aigc_agent (visibility)',
        'REFERENCES aigc_model (id) ON DELETE SET NULL',
        'CONSTRAINT aigc_agent_revision_agent_id_revision_no_key UNIQUE (agent_id, revision_no)',
        'CREATE UNIQUE INDEX uq_aigc_run_active_conversation ON aigc_run (conversation_id) '
        "WHERE status IN ('QUEUED', 'RUNNING')",
        'CONSTRAINT aigc_run_event_run_id_seq_key UNIQUE (run_id, seq)',
        'CREATE INDEX ix_aigc_docs_knowledge_id ON aigc_docs (knowledge_id)',
        'CREATE INDEX ix_aigc_segment_document_id ON aigc_segment (document_id)',
        'REFERENCES aigc_knowledge (id) ON DELETE CASCADE',
        'REFERENCES aigc_docs (id) ON DELETE CASCADE',
        'CREATE INDEX ix_aigc_job_status ON aigc_job (status)',
        'CREATE INDEX ix_aigc_index_generation_document_id '
        'ON aigc_index_generation (document_id)',
        'REFERENCES aigc_index_generation (id) ON DELETE CASCADE',
        'UNIQUE (generation_id, segment_id)',
        'REFERENCES credentials (id) ON DELETE SET NULL',
        'CREATE INDEX ix_aigc_datasource_organization_id '
        'ON aigc_datasource (organization_id)',
        'CONSTRAINT uq_aigc_agent_api_key_key_hash UNIQUE (key_hash)',
        'REFERENCES aigc_agent (id) ON DELETE CASCADE',
        'CREATE INDEX ix_aigc_agent_api_key_agent_id ON aigc_agent_api_key (agent_id)',
        'CREATE INDEX ix_aigc_conversation_api_key_id '
        'ON aigc_conversation (api_key_id)',
        'CREATE INDEX ix_aigc_run_api_key_id ON aigc_run (api_key_id)',
        'CREATE INDEX ix_aigc_model_call_model_id ON aigc_model_call (model_id)',
        'CONSTRAINT aigc_prompt_template_revision_template_id_revision_no_key '
        'UNIQUE (template_id, revision_no)',
        'CREATE INDEX ix_aigc_prompt_template_owner_id ON aigc_prompt_template (owner_id)',
        'CONSTRAINT user_departments_pkey PRIMARY KEY (user_id, department_id)',
        'CONSTRAINT departments_organization_id_code_key UNIQUE (organization_id, code)',
        'CONSTRAINT aigc_workflow_revision_workflow_id_revision_no_key '
        'UNIQUE (workflow_id, revision_no)',
        'CONSTRAINT aigc_workflow_template_revision_template_id_revision_no_key '
        'UNIQUE (template_id, revision_no)',
        'REFERENCES aigc_workflow_revision (id) ON DELETE SET NULL',
        'CREATE INDEX ix_aigc_run_department_id ON aigc_run (department_id)',
        'CREATE TABLE checkpoints',
        'CREATE TABLE checkpoint_blobs',
        'CREATE TABLE checkpoint_writes',
        'CREATE TABLE checkpoint_migrations',
        'CREATE INDEX checkpoints_thread_id_idx ON checkpoints (thread_id)',
        'INSERT INTO checkpoint_migrations (v) VALUES (0), (1), (2), (3), (4), (5), (6), '
        '(7), (8), (9)',
        'CREATE TABLE aigc_openapi_connector',
        'CREATE TABLE aigc_openapi_operation',
        'CREATE TABLE aigc_custom_tool',
        'CREATE TABLE aigc_a2a_peer',
        'CONSTRAINT aigc_openapi_operation_connector_id_operation_key_key '
        'UNIQUE (connector_id, operation_key)',
        'CONSTRAINT aigc_openapi_operation_connector_id_tool_name_key '
        'UNIQUE (connector_id, tool_name)',
        'REFERENCES aigc_openapi_connector (id) ON DELETE CASCADE',
        'REFERENCES credentials (id) ON DELETE SET NULL',
        'CREATE INDEX ix_aigc_openapi_connector_organization_id '
        'ON aigc_openapi_connector (organization_id)',
        'CREATE INDEX ix_aigc_custom_tool_organization_id '
        'ON aigc_custom_tool (organization_id)',
        'CREATE INDEX ix_aigc_a2a_peer_organization_id ON aigc_a2a_peer (organization_id)',
        'ALTER TABLE aigc_skill_version ADD COLUMN actions_json TEXT',
        'ALTER TABLE aigc_knowledge ADD COLUMN retrieval_config_json TEXT',
        'ALTER TABLE aigc_docs ADD COLUMN parser_fingerprint VARCHAR(200)',
        'ALTER TABLE aigc_docs ADD COLUMN last_parsed_fingerprint VARCHAR(200)',
        'CREATE TABLE aigc_segment_search',
        'CONSTRAINT aigc_segment_search_segment_id_key UNIQUE (segment_id)',
        'CREATE INDEX ix_aigc_segment_search_segment_id '
        'ON aigc_segment_search (segment_id)',
        'CREATE INDEX ix_aigc_segment_search_knowledge_id '
        'ON aigc_segment_search (knowledge_id)',
        'CREATE INDEX ix_aigc_segment_search_document_id '
        'ON aigc_segment_search (document_id)',
        'CREATE INDEX ix_aigc_segment_search_tsv ON aigc_segment_search '
        "USING GIN (to_tsvector('simple', search_text))",
        'CREATE TABLE aigc_memory',
        'CREATE TABLE aigc_memory_embedding',
        'CREATE TABLE aigc_conversation_summary',
        'CREATE TABLE aigc_memory_setting',
        'CONSTRAINT uq_aigc_memory_embedding_model UNIQUE (memory_id, model_fingerprint)',
        'CONSTRAINT uq_aigc_conversation_summary_range '
        'UNIQUE (conversation_id, source_seq_start, source_seq_end)',
        'CONSTRAINT uq_aigc_memory_setting_user UNIQUE (user_id)',
        'REFERENCES aigc_message (id) ON DELETE SET NULL',
        'REFERENCES aigc_memory (id) ON DELETE CASCADE',
        'REFERENCES aigc_conversation (id) ON DELETE CASCADE',
        'CREATE INDEX ix_aigc_memory_owner_id ON aigc_memory (owner_id)',
        'CREATE INDEX ix_aigc_memory_status ON aigc_memory (status)',
        'CREATE INDEX ix_aigc_memory_embedding_memory_id '
        'ON aigc_memory_embedding (memory_id)',
        'CREATE INDEX ix_aigc_conversation_summary_conversation_id '
        'ON aigc_conversation_summary (conversation_id)',
        'CREATE INDEX ix_aigc_memory_setting_organization_id '
        'ON aigc_memory_setting (organization_id)',
        'CREATE TABLE aigc_model_route',
        'CREATE TABLE aigc_quota',
        'CREATE TABLE aigc_quota_reservation',
        'CREATE TABLE aigc_cost_alert',
        'CREATE TABLE aigc_cost_alert_event',
        'CREATE TABLE aigc_notification',
        'CREATE TABLE aigc_content_policy',
        'CREATE TABLE aigc_content_check',
        'CREATE TABLE aigc_security_event',
        'CONSTRAINT uq_aigc_quota_reservation_run_quota UNIQUE (run_id, quota_id)',
        'CONSTRAINT uq_aigc_cost_alert_event_idempotency UNIQUE (idempotency_key)',
        'REFERENCES aigc_quota (id) ON DELETE CASCADE',
        'REFERENCES aigc_cost_alert (id) ON DELETE CASCADE',
        'REFERENCES aigc_run (id) ON DELETE SET NULL',
        'CREATE INDEX ix_aigc_model_route_organization_id '
        'ON aigc_model_route (organization_id)',
        'CREATE INDEX ix_aigc_quota_subject_id ON aigc_quota (subject_id)',
        'CREATE INDEX ix_aigc_quota_reservation_quota_id '
        'ON aigc_quota_reservation (quota_id)',
        'CREATE INDEX ix_aigc_notification_recipient_user_id '
        'ON aigc_notification (recipient_user_id)',
        'CREATE INDEX ix_aigc_content_check_status ON aigc_content_check (status)',
        'CREATE INDEX ix_aigc_security_event_run_id ON aigc_security_event (run_id)',
        'CREATE TABLE aigc_semantic_model',
        'CREATE TABLE aigc_semantic_model_revision',
        'CREATE TABLE aigc_query_review',
        'CREATE TABLE aigc_query_execution',
        'CREATE TABLE aigc_datasource_scope_rule',
        'CREATE TABLE aigc_business_connector',
        'CONSTRAINT aigc_semantic_model_organization_id_datasource_id_name_key '
        'UNIQUE (organization_id, datasource_id, name)',
        'CONSTRAINT aigc_semantic_model_revision_semantic_model_id_revision_no_key '
        'UNIQUE (semantic_model_id, revision_no)',
        'CONSTRAINT aigc_query_execution_query_review_id_idempotency_key_key '
        'UNIQUE (query_review_id, idempotency_key)',
        'REFERENCES aigc_datasource (id) ON DELETE CASCADE',
        'REFERENCES aigc_semantic_model (id) ON DELETE CASCADE',
        'REFERENCES aigc_query_review (id) ON DELETE CASCADE',
        'REFERENCES aigc_data_scope_grant (id) ON DELETE SET NULL',
        'CREATE INDEX ix_aigc_semantic_model_status ON aigc_semantic_model (status)',
        'CREATE INDEX ix_aigc_query_review_status ON aigc_query_review (status)',
        'CREATE INDEX ix_aigc_query_execution_idempotency_key '
        'ON aigc_query_execution (idempotency_key)',
        'CREATE TABLE aigc_workspace',
        'CREATE TABLE aigc_workspace_file',
        'CREATE TABLE aigc_sandbox_execution',
        'CONSTRAINT aigc_workspace_conversation_id_name_key UNIQUE (conversation_id, name)',
        'CONSTRAINT aigc_workspace_file_workspace_id_path_key UNIQUE (workspace_id, path)',
        'REFERENCES aigc_workspace (id) ON DELETE CASCADE',
        'REFERENCES aigc_oss (id) ON DELETE SET NULL',
        'CREATE INDEX ix_aigc_workspace_status ON aigc_workspace (status)',
        'CREATE INDEX ix_aigc_workspace_file_workspace_id '
        'ON aigc_workspace_file (workspace_id)',
        'CREATE INDEX ix_aigc_sandbox_execution_status '
        'ON aigc_sandbox_execution (status)',
        'CREATE TABLE aigc_media_task',
        'CREATE INDEX ix_aigc_media_task_owner_status '
        'ON aigc_media_task (owner_id, status)',
        'CREATE INDEX ix_aigc_media_task_job_id ON aigc_media_task (job_id)',
        f"version_num='{HEAD}'",
    ):
        assert ddl in result.stdout
    output = result.stdout + result.stderr
    for fragment in (placeholder, 'placeholder%pw@x', 'placeholder'):
        assert fragment not in output
