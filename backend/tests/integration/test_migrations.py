"""Run the real Alembic CLI (`uv run alembic`) against throwaway databases.

Subprocesses get a scrubbed environment (no inherited LANGNEXA_* values) and run from a temp
directory so no developer .env is read; only placeholder credentials are used.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError

import app.a2a.entities  # noqa: F401  registers the ORM tables compared below
import app.agents.entities  # noqa: F401
import app.analysis.entities  # noqa: F401
import app.auth.entities  # noqa: F401
import app.billing.entities  # noqa: F401
import app.connectors.entities  # noqa: F401
import app.features.entities  # noqa: F401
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
import app.tenancy.entities  # noqa: F401
import app.workflows.entities  # noqa: F401
import app.workspace.entities  # noqa: F401
from app.db import Base

BACKEND = Path(__file__).resolve().parents[2]
UV = shutil.which('uv')
HEAD = '0039_display_brand_rename'
ORM_MODULES = (
    'app.auth.entities', 'app.files.entities', 'app.models.entities',
    'app.knowledge.entities', 'app.jobs.entities', 'app.agents.entities',
    'app.runtime.entities', 'app.observability.entities', 'app.skills.entities',
    'app.mcp.entities', 'app.analysis.entities', 'app.prompts.entities',
    'app.workflows.entities', 'app.connectors.entities', 'app.a2a.entities',
    'app.memory.entities', 'app.governance.entities', 'app.workspace.entities',
    'app.sandbox.entities', 'app.media.entities', 'app.features.entities',
    'app.billing.entities', 'app.tenancy.entities',
)

pytestmark = pytest.mark.skipif(UV is None, reason='uv is required to run the Alembic CLI')


def alembic(cwd: Path, database_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith('LANGNEXA_')}
    env['LANGNEXA_DATABASE_URL'] = database_url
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
    database = tmp_path / 'pct%41dir' / 'langnexa.db'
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
                             'aigc_sandbox_execution', 'aigc_media_task',
                             'email_verification_tokens', 'organization_invitations',
                             'organization_profiles', 'organization_feature_flags',
                             'plans', 'plan_quotas', 'subscriptions',
                             'usage_counters', 'usage_events',
                             'billing_events', 'invoices', 'payments',
                             'billing_scheduler_state',
                             'aigc_tenant_lifecycle_event', 'aigc_tenant_deletion',
                             'aigc_tenant_deletion_step', 'aigc_checkpoint_thread',
                             'aigc_tenant_metric', 'data_subject_request'}
    alembic(tmp_path, url, 'check')

    alembic(tmp_path, url, 'downgrade', 'base')
    assert schema(database) == {}
    assert version_rows(database) == []

    alembic(tmp_path, url, 'upgrade', 'head')
    assert schema(database) == migrated


def test_0036_backfills_payload_key_version_for_pending_payloads_only(tmp_path):
    database = tmp_path / 'content_key_version.db'
    url = sqlite_url(database).render_as_string()

    alembic(tmp_path, url, 'upgrade', '0035_knowledge_hnsw_index')
    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO organizations (id, name) VALUES ('org-1', 'Org')"
            )
            connection.exec_driver_sql(
                "INSERT INTO aigc_content_check (id, organization_id, direction, category, "
                "provider, action, status, content_hash, payload_ciphertext, create_time) "
                "VALUES ('cc-pending', 'org-1', 'INPUT', 'pii', 'local', 'FLAG', "
                "'PENDING_REVIEW', 'hash', 'ciphertext', 0), "
                "('cc-decided', 'org-1', 'INPUT', 'pii', 'local', 'FLAG', 'APPROVED', "
                "'hash', NULL, 0)"
            )
    finally:
        engine.dispose()

    alembic(tmp_path, url, 'upgrade', 'head')
    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.connect() as connection:
            versions = dict(tuple(row) for row in connection.exec_driver_sql(
                'SELECT id, payload_key_version FROM aigc_content_check ORDER BY id'
            ))
    finally:
        engine.dispose()
    # Only a still-encrypted payload needs a version; a decided row has no ciphertext.
    assert versions == {'cc-decided': None, 'cc-pending': 'v1'}

    # Downgrade drops the column; re-upgrade backfills the surviving payload again.
    alembic(tmp_path, url, 'downgrade', '0035_knowledge_hnsw_index')
    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        columns = {c['name'] for c in inspect(engine).get_columns('aigc_content_check')}
    finally:
        engine.dispose()
    assert 'payload_key_version' not in columns

    alembic(tmp_path, url, 'upgrade', 'head')
    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.connect() as connection:
            pending = connection.exec_driver_sql(
                "SELECT payload_key_version FROM aigc_content_check WHERE id = 'cc-pending'"
            ).scalar()
    finally:
        engine.dispose()
    assert pending == 'v1'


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
            # Three organizations, one of which (org-2) will have two users.
            connection.exec_driver_sql(
                "INSERT INTO organizations (id, name) VALUES "
                "('org_default', 'Default Org'), "
                "('org-2', 'Second Org'), "
                "('org-3', 'Third Org')"
            )
            # Users:
            # - u-alice in org_default with email Alice@Example.com
            # - u-bob in org-2 with no email → placeholder
            # - u-carol in org-2 with email identical to alice but different case (aliCe@example.com)
            #   → duplicate email detection, should get placeholder
            # - u-dave in org-3 with normal email dave@example.com
            connection.exec_driver_sql(
                "INSERT INTO users (id, organization_id, username, password_hash, email, "
                "status, create_time, update_time) VALUES "
                "('u-alice', 'org_default', 'alice', 'hash-alice', 'Alice@Example.com', 1, "
                "111, 111), "
                "('u-bob', 'org-2', 'bob', 'hash-bob', NULL, 1, 222, 222), "
                "('u-carol', 'org-2', 'carol', 'hash-carol', 'aliCe@example.com', 1, 333, 333), "
                "('u-dave', 'org-3', 'dave', 'hash-dave', 'dave@example.com', 1, 444, 444)"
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

    # Every user got exactly one account.
    assert len(accounts) == 4
    # alice@example.com (lowercased)
    assert accounts[0][1] == 'alice@example.com'
    assert accounts[0][2] == 'hash-alice'
    # dave@example.com
    assert accounts[1][1] == 'dave@example.com'
    assert accounts[1][2] == 'hash-dave'
    # u-bob@org_default.invalid (no email)
    assert accounts[2][1] == 'u-bob@org_default.invalid'
    assert accounts[2][2] == 'hash-bob'
    # u-carol@org_default.invalid (duplicate email after lowercasing)
    assert accounts[3][1] == 'u-carol@org_default.invalid'
    assert accounts[3][2] == 'hash-carol'

    # users.account_id points at those accounts.
    assert [row[0] for row in user_links] == ['u-alice', 'u-bob', 'u-carol', 'u-dave']
    assert all(row[1] is not None for row in user_links)
    # All account IDs must be distinct
    account_ids = [row[1] for row in user_links]
    assert len(set(account_ids)) == 4
    # Emails match
    assert user_links[0][2] == 'alice@example.com'
    assert user_links[1][2] == 'u-bob@org_default.invalid'
    assert user_links[2][2] == 'u-carol@org_default.invalid'
    assert user_links[3][2] == 'dave@example.com'

    # Active default membership rows, one per user.
    # Verify membership ties the correct account_id to the correct user_id and organization.
    membership_by_user = {row[2]: row for row in memberships}
    assert len(membership_by_user) == 4
    # alice → org_default
    assert membership_by_user['u-alice'][0] == user_links[0][1]
    assert membership_by_user['u-alice'][1] == 'org_default'
    assert membership_by_user['u-alice'][3] == 'ACTIVE'
    assert membership_by_user['u-alice'][4] == 1  # is_default
    # bob → org-2
    assert membership_by_user['u-bob'][0] == user_links[1][1]
    assert membership_by_user['u-bob'][1] == 'org-2'
    assert membership_by_user['u-bob'][3] == 'ACTIVE'
    assert membership_by_user['u-bob'][4] == 1
    # carol → also org-2 (two users in same org)
    assert membership_by_user['u-carol'][0] == user_links[2][1]
    assert membership_by_user['u-carol'][1] == 'org-2'
    assert membership_by_user['u-carol'][3] == 'ACTIVE'
    assert membership_by_user['u-carol'][4] == 1
    # dave → org-3
    assert membership_by_user['u-dave'][0] == user_links[3][1]
    assert membership_by_user['u-dave'][1] == 'org-3'
    assert membership_by_user['u-dave'][3] == 'ACTIVE'
    assert membership_by_user['u-dave'][4] == 1
    # Two different account_ids for the same org-2 (bob and carol)
    assert membership_by_user['u-bob'][0] != membership_by_user['u-carol'][0]

    # Slugs are unique: the legacy org keeps 'default', the rest derive from their id.
    assert slugs == {
        'org_default': 'default',
        'org-2': 'org-org-2',
        'org-3': 'org-org-3',
    }

    # NOT NULL organization columns fall back to their server defaults.
    assert org_defaults == [('ACTIVE', 'default', '{}')]


def test_0024_adds_nullable_org_columns_and_indexes(tmp_path):
    database = tmp_path / 'child-org.db'
    url = sqlite_url(database).render_as_string()

    alembic(tmp_path, url, 'upgrade', '0024_child_org_columns')

    expected = {
        'aigc_agent_revision': ('ix_aigc_agent_revision_organization_id_agent_id', 'agent_id'),
        'aigc_datasource_scope_rule': (
            'ix_aigc_datasource_scope_rule_organization_id_datasource_id', 'datasource_id'),
        'aigc_query_execution': (
            'ix_aigc_query_execution_organization_id_query_review_id', 'query_review_id'),
        'aigc_semantic_model_revision': (
            'ix_aigc_semantic_model_revision_org_semantic_model_id',
            'semantic_model_id'),
        'user_roles': ('ix_user_roles_organization_id_user_id', 'user_id'),
        'role_menus': ('ix_role_menus_organization_id_role_id', 'role_id'),
        'user_departments': ('ix_user_departments_organization_id_user_id', 'user_id'),
        'aigc_openapi_operation': (
            'ix_aigc_openapi_operation_organization_id_connector_id', 'connector_id'),
        'aigc_cost_alert_event': (
            'ix_aigc_cost_alert_event_organization_id_alert_id', 'alert_id'),
        'aigc_quota_reservation': (
            'ix_aigc_quota_reservation_organization_id_quota_id', 'quota_id'),
        'aigc_segment_search': (
            'ix_aigc_segment_search_organization_id_document_id', 'document_id'),
        'aigc_segment_vector': (
            'ix_aigc_segment_vector_organization_id_generation_id', 'generation_id'),
        'aigc_prompt_template_revision': (
            'ix_aigc_prompt_template_revision_organization_id_template_id', 'template_id'),
        'aigc_run_checkpoint_ref': (
            'ix_aigc_run_checkpoint_ref_organization_id', None),
        'aigc_skill_version': (
            'ix_aigc_skill_version_organization_id_skill_id', 'skill_id'),
        'aigc_workflow_revision': (
            'ix_aigc_workflow_revision_organization_id_workflow_id', 'workflow_id'),
        'aigc_workflow_template_revision': (
            'ix_aigc_workflow_template_revision_organization_id_template_id', 'template_id'),
        'aigc_workspace_file': (
            'ix_aigc_workspace_file_organization_id_workspace_id', 'workspace_id'),
    }

    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        inspector = inspect(engine)
        for table, (index_name, filter_column) in expected.items():
            columns = {column['name']: column for column in inspector.get_columns(table)}
            assert columns['organization_id']['nullable'] is True
            foreign = [
                fk for fk in inspector.get_foreign_keys(table)
                if fk['constrained_columns'] == ['organization_id']
            ]
            assert foreign and foreign[0]['referred_table'] == 'organizations'
            indexes = {ix['name']: tuple(ix['column_names'])
                       for ix in inspector.get_indexes(table)}
            wanted = ('organization_id', filter_column) if filter_column else ('organization_id',)
            assert indexes[index_name] == wanted
    finally:
        engine.dispose()

    # The column is intentionally nullable until 0025 has backfilled the values.
    alembic(tmp_path, url, 'downgrade', '0023_sessions_tenant_binding')
    alembic(tmp_path, url, 'upgrade', '0024_child_org_columns')


def test_0025_backfills_child_org_ids_and_enforces_not_null(tmp_path):
    database = tmp_path / 'child-org-backfill.db'
    url = sqlite_url(database).render_as_string()

    alembic(tmp_path, url, 'upgrade', '0024_child_org_columns')
    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO organizations (id, name) VALUES ('org-x', 'Org X')"
            )
            connection.exec_driver_sql(
                "INSERT INTO users (organization_id, username, password_hash, status, "
                "id, create_time, update_time) VALUES "
                "('org-x', 'u1', 'h', 1, 'u1', 0, 0)"
            )
            connection.exec_driver_sql(
                "INSERT INTO roles (organization_id, name, code, builtin, id, "
                "create_time, update_time) VALUES ('org-x', 'Role 1', 'R1', 0, 'r1', 0, 0)"
            )
            connection.exec_driver_sql(
                "INSERT INTO aigc_prompt_template (organization_id, owner_id, name, "
                "visibility, status, id, create_time, update_time) VALUES "
                "('org-x', 'u1', 'PT', 'PRIVATE', 'PUBLISHED', 'pt1', 0, 0)"
            )
            connection.exec_driver_sql(
                "INSERT INTO aigc_workflow (organization_id, owner_id, name, status, "
                "visibility, id, create_time, update_time) VALUES "
                "('org-x', 'u1', 'WF', 'DRAFT', 'PRIVATE', 'wf1', 0, 0)"
            )
            # Child rows created before 0025 carry no organization_id yet.
            connection.exec_driver_sql(
                "INSERT INTO user_roles (user_id, role_id) VALUES ('u1', 'r1')"
            )
            connection.exec_driver_sql(
                "INSERT INTO aigc_prompt_template_revision ("
                "id, template_id, revision_no, schema_version, content, variables_json, "
                "create_time) VALUES ('ptr1', 'pt1', 1, 1, 'hello', '[]', 0)"
            )
            connection.exec_driver_sql(
                "INSERT INTO aigc_workflow_revision ("
                "id, workflow_id, revision_no, schema_version, definition_json, "
                "create_time) VALUES ('wfr1', 'wf1', 1, 1, '{}', 0)"
            )
    finally:
        engine.dispose()

    alembic(tmp_path, url, 'upgrade', 'head')

    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.connect() as connection:
            for table in (
                'user_roles', 'aigc_prompt_template_revision', 'aigc_workflow_revision',
            ):
                values = [row[0] for row in connection.exec_driver_sql(
                    f'SELECT organization_id FROM {table}'
                )]
                assert values == ['org-x'], table
        # NOT NULL is now enforced for every child table.
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "INSERT INTO aigc_prompt_template_revision ("
                    "id, template_id, revision_no, schema_version, content, "
                    "variables_json, create_time, organization_id) VALUES "
                    "('ptr2', 'pt1', 2, 1, 'x', '[]', 0, NULL)"
                )
    finally:
        engine.dispose()

    inspector = inspect(create_engine(sqlite_url(database, 'sqlite')))
    try:
        for table in ('user_roles', 'aigc_agent_revision'):
            columns = {column['name']: column for column in inspector.get_columns(table)}
            assert columns['organization_id']['nullable'] is False
    finally:
        inspector.bind.dispose()

    # Round-trip: downgrade restores the nullable column, re-upgrade re-enforces NOT NULL.
    alembic(tmp_path, url, 'downgrade', '0024_child_org_columns')
    alembic(tmp_path, url, 'upgrade', 'head')


def test_0026_creates_signup_tables_and_unique_slug(tmp_path):
    database = tmp_path / 'signup-invitations.db'
    url = sqlite_url(database).render_as_string()

    alembic(tmp_path, url, 'upgrade', '0025_child_org_backfill')
    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO organizations (id, name, slug) VALUES "
                "('org-a', 'Org A', 'taken'), ('org-b', 'Org B', NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO accounts (id, email, password_hash) VALUES "
                "('acc-a', 'a@example.com', 'h')"
            )
    finally:
        engine.dispose()

    alembic(tmp_path, url, 'upgrade', 'head')

    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        # Slugs are the public tenant handle, so a duplicate must be rejected.
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "INSERT INTO organizations (id, name, slug) VALUES "
                    "('org-c', 'Org C', 'taken')"
                )
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO email_verification_tokens (id, account_id, email, "
                "token_hash, expires_at, create_time, update_time) VALUES "
                "('evt-1', 'acc-a', 'a@example.com', 'hash-1', 9999999999999, 0, 0)"
            )
            connection.exec_driver_sql(
                "INSERT INTO organization_invitations (id, organization_id, email, "
                "role_code, token_hash, expires_at, create_time, update_time) VALUES "
                "('inv-1', 'org-a', 'b@example.com', 'USER', 'hash-2', 9999999999999, 0, 0)"
            )
        # A token hash identifies exactly one live link.
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "INSERT INTO email_verification_tokens (id, account_id, email, "
                    "token_hash, expires_at, create_time, update_time) VALUES "
                    "('evt-2', 'acc-a', 'a@example.com', 'hash-1', 9999999999999, 0, 0)"
                )
    finally:
        engine.dispose()

    # Round-trip: both tables and the unique slug index are recreated cleanly.
    alembic(tmp_path, url, 'downgrade', '0025_child_org_backfill')
    alembic(tmp_path, url, 'upgrade', 'head')


def test_0023_binds_sessions_to_tenant_and_backfills_accounts(tmp_path):
    database = tmp_path / 'sessions.db'
    url = sqlite_url(database).render_as_string()

    alembic(tmp_path, url, 'upgrade', '0022_accounts_membership')
    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO organizations (id, name) VALUES "
                "('org-a', 'Org A'), ('org-b', 'Org B')"
            )
            # u-linked already owns an account; u-orphan has none (e.g. created after 0022).
            connection.exec_driver_sql(
                "INSERT INTO accounts (id, email, password_hash) VALUES "
                "('acc-linked', 'linked@example.com', 'hash-linked')"
            )
            connection.exec_driver_sql(
                "INSERT INTO users (id, organization_id, username, password_hash, email, "
                "status, create_time, update_time, account_id) VALUES "
                "('u-linked', 'org-a', 'linked', 'hash-linked', 'linkED@example.com', 1, "
                "111, 111, 'acc-linked'), "
                "('u-orphan', 'org-b', 'orphan', 'hash-orphan', 'orphan@example.com', 1, "
                "222, 222, NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO sessions (id, token_hash, user_id, expires_at) VALUES "
                "('s-linked', 'tok-1', 'u-linked', 9999999999999), "
                "('s-orphan-1', 'tok-2', 'u-orphan', 9999999999999), "
                "('s-orphan-2', 'tok-3', 'u-orphan', 8888888888888)"
            )
    finally:
        engine.dispose()

    alembic(tmp_path, url, 'upgrade', 'head')

    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.connect() as connection:
            sessions = [tuple(row) for row in connection.exec_driver_sql(
                'SELECT sessions.id, sessions.account_id, sessions.organization_id, '
                'sessions.auth_method, users.account_id, users.organization_id '
                'FROM sessions JOIN users ON users.id = sessions.user_id '
                'ORDER BY sessions.id'
            )]
            orphan = [tuple(row) for row in connection.exec_driver_sql(
                "SELECT users.account_id, accounts.email, user_organizations.organization_id, "
                "user_organizations.status FROM users "
                "JOIN accounts ON accounts.id = users.account_id "
                "JOIN user_organizations ON user_organizations.user_id = users.id "
                "WHERE users.id = 'u-orphan'"
            )]
        # NOT NULL is enforced once the backfill has run.
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "INSERT INTO sessions (id, token_hash, user_id, expires_at, "
                    "account_id, organization_id) VALUES "
                    "('s-null', 'tok-null', 'u-orphan', 1, NULL, 'org-b')"
                )
    finally:
        engine.dispose()

    # The user that already had an account keeps it; the orphan session inherits the
    # account created for its user and the user's organization.
    assert sessions == [
        ('s-linked', 'acc-linked', 'org-a', 'LOCAL', 'acc-linked', 'org-a'),
        ('s-orphan-1', orphan[0][0], 'org-b', 'LOCAL', orphan[0][0], 'org-b'),
        ('s-orphan-2', orphan[0][0], 'org-b', 'LOCAL', orphan[0][0], 'org-b'),
    ]
    # The account-less user got an account and an active membership in its organization.
    assert len(orphan) == 1
    assert orphan[0][1] == 'orphan@example.com'
    assert orphan[0][2] == 'org-b'
    assert orphan[0][3] == 'ACTIVE'


def test_offline_postgresql_sql_uses_orm_names_and_hides_encoded_password(tmp_path):
    placeholder = 'placeholder%25pw%40x'
    url = f'postgresql+psycopg://migration_test:{placeholder}@127.0.0.1:1/langnexa_test'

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
        # 0022 accounts and organization membership DDL
        'CREATE TABLE accounts',
        'CREATE TABLE user_organizations',
        'CREATE TABLE account_trial_grants',
        'CONSTRAINT accounts_pkey PRIMARY KEY (id)',
        'UNIQUE (email)',
        'password_hash TEXT NOT NULL',
        'CONSTRAINT user_organizations_pkey PRIMARY KEY (id)',
        'CONSTRAINT account_trial_grants_pkey PRIMARY KEY (id)',
        'CONSTRAINT user_organizations_account_id_fkey FOREIGN KEY(account_id) '
        'REFERENCES accounts (id) ON DELETE CASCADE',
        'CONSTRAINT user_organizations_organization_id_fkey FOREIGN KEY(organization_id) '
        'REFERENCES organizations (id) ON DELETE CASCADE',
        'CONSTRAINT uq_user_organizations_account_org UNIQUE (account_id, organization_id)',
        'CONSTRAINT uq_account_trial_grants_account_plan UNIQUE (account_id, plan_code)',
        'CREATE INDEX ix_user_organizations_organization_id',
        'CREATE INDEX ix_user_organizations_account_id',
        'ALTER TABLE users ADD COLUMN account_id VARCHAR(50)',
        'ALTER TABLE users ADD CONSTRAINT users_account_id_fkey FOREIGN KEY(account_id) '
        'REFERENCES accounts (id)',
        'ALTER TABLE organizations ADD COLUMN slug VARCHAR(80)',
        "ALTER TABLE organizations ADD COLUMN status VARCHAR(20) DEFAULT 'ACTIVE' NOT NULL",
        'ALTER TABLE organizations ADD COLUMN owner_account_id VARCHAR(50)',
        "ALTER TABLE organizations ADD COLUMN data_region VARCHAR(32) "
        "DEFAULT 'default' NOT NULL",
        "ALTER TABLE organizations ADD COLUMN settings_json TEXT DEFAULT '{}' NOT NULL",
        'ALTER TABLE organizations ADD CONSTRAINT organizations_owner_account_id_fkey',
        # 0026 signup / invitation tables and the unique tenant slug
        'CREATE TABLE email_verification_tokens',
        'CREATE TABLE organization_invitations',
        'CONSTRAINT email_verification_tokens_pkey PRIMARY KEY (id)',
        'CONSTRAINT organization_invitations_pkey PRIMARY KEY (id)',
        'CONSTRAINT email_verification_tokens_account_id_fkey FOREIGN KEY(account_id) '
        'REFERENCES accounts (id) ON DELETE CASCADE',
        'CONSTRAINT organization_invitations_organization_id_fkey '
        'FOREIGN KEY(organization_id) REFERENCES organizations (id) ON DELETE CASCADE',
        'CREATE INDEX ix_email_verification_tokens_account_id '
        'ON email_verification_tokens (account_id)',
        'CREATE INDEX ix_organization_invitations_organization_id '
        'ON organization_invitations (organization_id)',
        'CREATE INDEX ix_organization_invitations_email '
        'ON organization_invitations (email)',
        'CREATE UNIQUE INDEX uq_organizations_slug ON organizations (slug)',
        # 0027 organization profile and feature override tables
        'CREATE TABLE organization_profiles',
        'CREATE TABLE organization_feature_flags',
        'CONSTRAINT uq_organization_profiles_organization_id UNIQUE (organization_id)',
        'CONSTRAINT uq_organization_feature_flags_organization_id_feature_key '
        'UNIQUE (organization_id, feature_key)',
        'CREATE INDEX ix_organization_feature_flags_organization_id '
        'ON organization_feature_flags (organization_id)',
        # 0028 relocates the password hash to the global account
        'ALTER TABLE users DROP COLUMN password_hash',
        # 0029 PostgreSQL row-level security (SQLite is a no-op)
        'ENABLE ROW LEVEL SECURITY',
        'CREATE POLICY "users_tenant_isolation" ON "users"',
        # 0030 tightens the account link
        'ALTER TABLE users ALTER COLUMN account_id SET NOT NULL',
        # 0031 plans, subscriptions and usage meters
        'CREATE TABLE plans',
        'CREATE TABLE plan_quotas',
        'CREATE TABLE subscriptions',
        'CREATE TABLE usage_counters',
        'CREATE TABLE usage_events',
        'CONSTRAINT uq_plans_code UNIQUE (code)',
        'CONSTRAINT uq_plan_quotas_plan_id_metric UNIQUE (plan_id, metric)',
        'CONSTRAINT uq_subscriptions_organization_id UNIQUE (organization_id)',
        'CONSTRAINT uq_subscriptions_external_ref UNIQUE (external_ref)',
        'CONSTRAINT uq_usage_counters_org_metric_window '
        'UNIQUE (organization_id, metric, window_start)',
        'CONSTRAINT uq_usage_events_idempotency_key UNIQUE (idempotency_key)',
        'REFERENCES plans (id) ON DELETE CASCADE',
        'CREATE INDEX ix_subscriptions_organization_id ON subscriptions (organization_id)',
        'CREATE INDEX ix_subscriptions_status ON subscriptions (status)',
        'CREATE INDEX ix_usage_counters_organization_id_metric '
        'ON usage_counters (organization_id, metric)',
        'CREATE INDEX ix_usage_events_organization_id_metric_create_time '
        'ON usage_events (organization_id, metric, create_time)',
        'INSERT INTO plans',
        'INSERT INTO plan_quotas',
        'INSERT INTO subscriptions',
        # 0032 billing events, invoices, payments and the scheduler watermark
        'CREATE TABLE billing_events',
        'CREATE TABLE invoices',
        'CREATE TABLE payments',
        'CREATE TABLE billing_scheduler_state',
        'CONSTRAINT uq_billing_events_external_event_id UNIQUE (external_event_id)',
        'CONSTRAINT uq_invoices_org_period_start '
        'UNIQUE (organization_id, period_start)',
        'CONSTRAINT uq_invoices_external_ref UNIQUE (external_ref)',
        'CONSTRAINT uq_payments_external_ref UNIQUE (external_ref)',
        'CONSTRAINT billing_scheduler_state_pkey PRIMARY KEY (task)',
        'CREATE INDEX ix_billing_events_organization_id_event_type '
        'ON billing_events (organization_id, event_type)',
        'CREATE INDEX ix_billing_events_external_event_id '
        'ON billing_events (external_event_id)',
        'CREATE INDEX ix_invoices_organization_id ON invoices (organization_id)',
        'CREATE INDEX ix_payments_organization_id ON payments (organization_id)',
        'CREATE INDEX ix_payments_invoice_id ON payments (invoice_id)',
        'CREATE POLICY "billing_events_tenant_isolation" ON "billing_events"',
        'CREATE POLICY "invoices_tenant_isolation" ON "invoices"',
        'CREATE POLICY "payments_tenant_isolation" ON "payments"',
        # 0033 tenant lifecycle, GDPR ledgers, checkpoint mapping and metrics
        'CREATE TABLE aigc_tenant_lifecycle_event',
        'CREATE TABLE aigc_tenant_deletion',
        'CREATE TABLE aigc_tenant_deletion_step',
        'CREATE TABLE aigc_checkpoint_thread',
        'CREATE TABLE aigc_tenant_metric',
        'CONSTRAINT aigc_tenant_lifecycle_event_org_idem_key '
        'UNIQUE (organization_id, idempotency_key)',
        'CONSTRAINT aigc_tenant_deletion_idempotency_key_key UNIQUE (idempotency_key)',
        'CONSTRAINT aigc_tenant_deletion_step_deletion_id_step_key_key '
        'UNIQUE (deletion_id, step_key)',
        'CONSTRAINT aigc_tenant_metric_org_metric_window_dim_key '
        'UNIQUE (organization_id, metric, window_kind, window_start, dimension_key)',
        'ALTER TABLE organizations ADD COLUMN lifecycle_state '
        "VARCHAR(20) DEFAULT 'ACTIVE' NOT NULL",
        'ALTER TABLE organizations ADD COLUMN deactivated_at BIGINT',
        'ALTER TABLE aigc_a2a_peer DROP CONSTRAINT aigc_a2a_peer_organization_id_fkey',
        'ALTER TABLE aigc_a2a_peer ADD CONSTRAINT aigc_a2a_peer_organization_id_fkey '
        'FOREIGN KEY(organization_id) REFERENCES organizations (id) ON DELETE CASCADE',
        'ALTER TABLE users ADD CONSTRAINT users_organization_id_fkey '
        'FOREIGN KEY(organization_id) REFERENCES organizations (id) ON DELETE CASCADE',
        'CREATE INDEX ix_aigc_a2a_peer_organization_id_id '
        'ON aigc_a2a_peer (organization_id, id)',
        'CREATE INDEX ix_aigc_media_task_organization_id_id '
        'ON aigc_media_task (organization_id, id)',
        'CREATE INDEX ix_aigc_run_checkpoint_ref_organization_id_run_id '
        'ON aigc_run_checkpoint_ref (organization_id, run_id)',
        'CREATE INDEX ix_aigc_checkpoint_thread_organization_id_created_at '
        'ON aigc_checkpoint_thread (organization_id, created_at)',
        'CREATE INDEX ix_aigc_tenant_metric_organization_id_metric_window_start '
        'ON aigc_tenant_metric (organization_id, metric, window_start)',
        'INSERT INTO aigc_checkpoint_thread',
        'CREATE POLICY "aigc_tenant_lifecycle_event_tenant_isolation" '
        'ON "aigc_tenant_lifecycle_event"',
        'CREATE POLICY "aigc_tenant_deletion_tenant_isolation" '
        'ON "aigc_tenant_deletion"',
        'CREATE POLICY "aigc_tenant_deletion_step_tenant_isolation" '
        'ON "aigc_tenant_deletion_step"',
        'CREATE POLICY "aigc_checkpoint_thread_tenant_isolation" '
        'ON "aigc_checkpoint_thread"',
        'CREATE POLICY "aigc_tenant_metric_tenant_isolation" '
        'ON "aigc_tenant_metric"',
        # 0034 CD-07: timestamp index for the observability overview aggregate
        'CREATE INDEX ix_aigc_model_call_create_time ON aigc_model_call (create_time)',
        # 0035 CD-08: HNSW cosine index for existing pgvector collections
        'USING hnsw (embedding vector_cosine_ops)',
        # 0036 M1: versioned key ring for pending content-review payloads
        'ALTER TABLE aigc_content_check ADD COLUMN payload_key_version VARCHAR(50)',
        'UPDATE aigc_content_check SET payload_key_version =',
        # 0037 M3: one-time DSAR tickets with force RLS
        'CREATE TABLE data_subject_request',
        'CONSTRAINT data_subject_request_organization_id_fkey '
        'FOREIGN KEY(organization_id) REFERENCES organizations (id) ON DELETE CASCADE',
        'CONSTRAINT data_subject_request_account_id_fkey '
        'FOREIGN KEY(account_id) REFERENCES accounts (id) ON DELETE CASCADE',
        'CONSTRAINT data_subject_request_download_token_key UNIQUE (download_token)',
        'CREATE INDEX ix_data_subject_request_organization_id_requested_at '
        'ON data_subject_request (organization_id, requested_at)',
        'CREATE INDEX ix_data_subject_request_account_id_requested_at '
        'ON data_subject_request (account_id, requested_at)',
        'ALTER TABLE "data_subject_request" ENABLE ROW LEVEL SECURITY',
        'ALTER TABLE "data_subject_request" FORCE ROW LEVEL SECURITY',
        'CREATE POLICY "data_subject_request_tenant_isolation" '
        'ON "data_subject_request"',
        f"version_num='{HEAD}'",
    ):
        assert ddl in result.stdout
    # Exactly the 66 bare org FKs are rewritten to cascade; the 10 already-cascading ones
    # (created by their own migrations) and the 2 new tables are not rewritten.
    assert result.stdout.count('DROP CONSTRAINT') == 66
    assert sum(
        line.startswith('CREATE INDEX ix_') and '_organization_id_id ON ' in line
        for line in result.stdout.splitlines()
    ) == 47
    assert result.stdout.count(
        'CREATE INDEX ix_aigc_run_checkpoint_ref_organization_id_run_id ON '
        'aigc_run_checkpoint_ref (organization_id, run_id)'
    ) == 1
    output = result.stdout + result.stderr
    for fragment in (placeholder, 'placeholder%pw@x', 'placeholder'):
        assert fragment not in output


def test_0031_seeds_plans_quotas_and_subscriptions(tmp_path):
    """0031 seeds the catalogue, mirrors each quota into the plan, and backfills orgs.

    The ``plans.included_*`` columns are UI mirrors: enforcement reads ``plan_quotas``.
    This test pins them together, so a seed edit that changes only one side is caught.
    """
    database = tmp_path / 'billing.db'
    url = sqlite_url(database).render_as_string()
    # Stop before 0031 so we can plant organizations, then let 0031 backfill them.
    alembic(tmp_path, url, 'upgrade', '0030_account_not_null')
    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO organizations (id, name) VALUES ('org_default', 'Default')"
            )
            connection.exec_driver_sql(
                "INSERT INTO organizations (id, name) VALUES ('org_acme', 'Acme')"
            )
    finally:
        engine.dispose()
    alembic(tmp_path, url, 'upgrade', 'head')

    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.connect() as connection:
            plans = {
                row[0]: row
                for row in connection.exec_driver_sql(
                    'SELECT code, id, included_seats, included_tokens, '
                    'included_storage_bytes, included_vector_bytes, '
                    'included_knowledge_bases, rate_limit_rpm, features_json '
                    'FROM plans'
                )
            }
            quotas = [tuple(row) for row in connection.exec_driver_sql(
                'SELECT plan_id, metric, limit_value FROM plan_quotas'
            )]
            subscriptions = [tuple(row) for row in connection.exec_driver_sql(
                'SELECT organization_id, plan_id, status FROM subscriptions'
            )]
            org_plan = dict(tuple(row) for row in connection.exec_driver_sql(
                'SELECT id, plan_id FROM organizations'
            ))
    finally:
        engine.dispose()

    assert set(plans) == {'FREE', 'TRIAL', 'PRO', 'ENTERPRISE', 'LEGACY'}
    # FREE narrows the four gated features; every paid tier is the full set.
    free_json = plans['FREE'][8]
    assert '"workflows": false' in free_json and '"knowledge": true' in free_json

    # Only the five metrics backed by a ``plans.included_*`` column are mirrored; ``run``
    # and ``*_concurrency`` quotas have no display column, so they are not compared here.
    mirror = {
        'seat': (2, 'included_seats'),
        'token': (3, 'included_tokens'),
        'storage_byte': (4, 'included_storage_bytes'),
        'vector_byte': (5, 'included_vector_bytes'),
        'knowledge_base': (6, 'included_knowledge_bases'),
    }
    by_plan: dict[str, dict[str, int]] = {}
    for plan_id, metric, limit_value in quotas:
        by_plan.setdefault(plan_id, {})[metric] = limit_value
    # Every plan has eight quota rows except LEGACY, whose seats are unlimited (no row).
    assert len(by_plan['plan_free']) == 8
    assert len(by_plan['plan_legacy']) == 7 and 'seat' not in by_plan['plan_legacy']
    # The UI mirror on each plan equals the machine quota row the enforcer reads.
    for code, (_code, _pid, seats, tokens, storage, vectors, kb, _rpm, _feat) in plans.items():
        quota_row = by_plan['plan_' + code.lower()]
        expected = {
            'included_seats': seats, 'included_tokens': tokens,
            'included_storage_bytes': storage, 'included_vector_bytes': vectors,
            'included_knowledge_bases': kb,
        }
        for metric, (_idx, column) in mirror.items():
            if metric in quota_row:  # LEGACY seat is absent; its mirror stays 0
                assert expected[column] == quota_row[metric], (code, metric)
    assert plans['LEGACY'][2] == 0  # no seat row -> included_seats mirror is 0

    # Every pre-existing organization got a subscription and a backfilled plan_id:
    # the bootstrap tenant is LEGACY, any other tenant FREE.
    assert ('org_default', 'plan_legacy', 'ACTIVE') in subscriptions
    assert ('org_acme', 'plan_free', 'ACTIVE') in subscriptions
    assert org_plan.get('org_default') == 'plan_legacy'
    assert org_plan.get('org_acme') == 'plan_free'


def _migration_0033():
    """Import the revision file (its name is not a Python identifier)."""
    import importlib.util

    path = BACKEND / 'migrations' / 'versions' / '0033_tenant_lifecycle.py'
    spec = importlib.util.spec_from_file_location('migration_0033', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0033_lifecycle_columns_and_checkpoint_backfill(tmp_path):
    """Existing organizations become ACTIVE; the thread mapping backfill is idempotent."""
    database = tmp_path / 'lifecycle.db'
    url = sqlite_url(database).render_as_string()
    # Stop at 0032 so we can plant an organization and runs that predate the migration.
    alembic(tmp_path, url, 'upgrade', '0032_billing_lifecycle')
    engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO organizations (id, name) VALUES ('org_a', 'A')"
            )
            for run_id, thread_id in (
                ('run_a1', 'thread-a'), ('run_a2', 'thread-a'), ('run_b1', 'thread-b'),
            ):
                connection.exec_driver_sql(
                    "INSERT INTO aigc_run "
                    "(id, organization_id, principal_id, status, create_time, "
                    "update_time, checkpoint_thread_id) "
                    "VALUES (?, 'org_a', 'user_a', 'SUCCEEDED', 1, 1, ?)",
                    (run_id, thread_id),
                )
    finally:
        engine.dispose()

    alembic(tmp_path, url, 'upgrade', 'head')

    database_engine = create_engine(sqlite_url(database, 'sqlite'))
    try:
        with database_engine.connect() as connection:
            assert connection.exec_driver_sql(
                'SELECT lifecycle_state FROM organizations WHERE id = \'org_a\''
            ).scalar() == 'ACTIVE'

            backfill = _migration_0033()._SQLITE_BACKFILL
            # Running the backfill again must not duplicate an existing thread mapping.
            for _ in range(2):
                with database_engine.begin() as write:
                    write.exec_driver_sql(backfill)
            rows = connection.exec_driver_sql(
                'SELECT thread_id, run_id, organization_id, scope '
                'FROM aigc_checkpoint_thread ORDER BY thread_id'
            ).fetchall()
            # Two runs shared thread-a; the mapping keeps only the first insert.
            assert [row[0] for row in rows] == ['thread-a', 'thread-b']
            assert rows[0][2] == rows[1][2] == 'org_a'
            assert {row[3] for row in rows} == {'workflow'}
            assert connection.exec_driver_sql(
                'SELECT count(*) FROM aigc_checkpoint_thread'
            ).scalar() == 2
    finally:
        database_engine.dispose()


def test_0033_metadata_org_contract():
    """Every ORM tenant table is NOT NULL, org-indexed and (where FK'd) cascading."""
    # The three ledgers deliberately have no organizations FK so they survive a purge.
    without_org_fk = {
        'aigc_tenant_lifecycle_event', 'aigc_tenant_deletion', 'aigc_tenant_deletion_step',
    }
    # Other tests register extra tables on the shared ``Base`` (e.g. test-only models), so
    # restrict the production contract to the application's own ORM modules. This mirrors
    # ``orm_schema`` above and keeps the assertion over exactly the migrated tables.
    app_tables = [
        mapper.local_table for mapper in Base.registry.mappers
        if mapper.class_.__module__ in ORM_MODULES
    ]
    for table in app_tables:
        column = table.columns.get('organization_id')
        if column is None:
            continue
        assert column.nullable is False, table.name
        leading = any(list(index.columns)[0].name == 'organization_id'
                      for index in table.indexes)
        leading = leading or any(
            constraint.__class__.__name__ == 'UniqueConstraint'
            and list(constraint.columns)[0].name == 'organization_id'
            for constraint in table.constraints
        )
        assert leading, f'{table.name} lacks a leading organization_id index'
        org_fks = [fk for fk in table.foreign_keys
                   if fk.parent.name == 'organization_id']
        if table.name in without_org_fk:
            assert org_fks == [], table.name
        else:
            assert org_fks, table.name
            assert all(fk.ondelete == 'CASCADE' for fk in org_fks), table.name
