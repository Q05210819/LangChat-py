"""Tenant lifecycle/GDPR schema, org FK cascades and per-tenant observability (Wave 5-A)

Revision ID: 0033_tenant_lifecycle
Revises: 0032_billing_lifecycle
Create Date: 2026-12-05

One migration lands the schema half of Wave 5:

* ``organizations.lifecycle_state`` / ``deactivated_at`` — the authoritative lifecycle gate.
  ``status``/``suspended_at`` keep their Wave 4 billing meaning (SUSPENDED = read but no
  spend) and are never consulted by the lifecycle gate.
* ``aigc_tenant_lifecycle_event`` / ``aigc_tenant_deletion`` — append-only audit and the
  deletion ledger. Neither has an organizations FK so both survive a hard delete.
* ``aigc_tenant_deletion_step`` — resumable per-step purge progress.
* ``aigc_checkpoint_thread`` — app-owned organization <-> LangGraph thread mapping, so
  checkpoint rows can be cleaned even without RLS on the saver tables.
* ``aigc_tenant_metric`` — per-organization aggregates; ``organization_id`` is the
  partition key, never a metric label.

It also makes the 66 remaining organization foreign keys ``ON DELETE CASCADE`` and adds a
leading-``organization_id`` composite index to the 48 tables that lacked one. Downgrade
restores the bare foreign keys and base schema exactly.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0033_tenant_lifecycle"
down_revision: str | Sequence[str] | None = "0032_billing_lifecycle"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Tables created here that hold tenant data. On PostgreSQL they get RLS policies matching
# the 0029/0031/0032 convention. ``aigc_tenant_lifecycle_event`` and
# ``aigc_tenant_deletion`` are intentionally FK-less but still tenant-scoped.
_RLS_TABLES = (
    'aigc_tenant_lifecycle_event',
    'aigc_tenant_deletion',
    'aigc_tenant_deletion_step',
    'aigc_checkpoint_thread',
    'aigc_tenant_metric',
)
_BYPASS = "current_setting('app.tenant_bypass', true) = 'on'"
_ORG = "organization_id = current_setting('app.organization_id', true)"

# 76 existing tenant tables minus the 10 that already cascade. Hardcoded on purpose:
# replay must not depend on the ORM shape at the time of a later deploy.
_ORG_FK_CASCADE_TABLES = (
    'aigc_a2a_peer',
    'aigc_agent',
    'aigc_agent_api_key',
    'aigc_agent_revision',
    'aigc_business_connector',
    'aigc_business_permission_map',
    'aigc_content_check',
    'aigc_content_policy',
    'aigc_conversation',
    'aigc_conversation_summary',
    'aigc_cost_alert',
    'aigc_cost_alert_event',
    'aigc_custom_tool',
    'aigc_data_scope_grant',
    'aigc_datasource',
    'aigc_datasource_scope_rule',
    'aigc_docs',
    'aigc_index_generation',
    'aigc_job',
    'aigc_knowledge',
    'aigc_mcp',
    'aigc_media_task',
    'aigc_memory',
    'aigc_memory_embedding',
    'aigc_memory_setting',
    'aigc_message',
    'aigc_model',
    'aigc_model_call',
    'aigc_model_route',
    'aigc_notification',
    'aigc_openapi_connector',
    'aigc_openapi_operation',
    'aigc_oss',
    'aigc_prompt_template',
    'aigc_prompt_template_revision',
    'aigc_query_execution',
    'aigc_query_review',
    'aigc_quota',
    'aigc_quota_reservation',
    'aigc_run',
    'aigc_run_checkpoint_ref',
    'aigc_run_event',
    'aigc_sandbox_execution',
    'aigc_security_event',
    'aigc_segment',
    'aigc_segment_search',
    'aigc_segment_vector',
    'aigc_semantic_model',
    'aigc_semantic_model_revision',
    'aigc_skill',
    'aigc_skill_version',
    'aigc_workflow',
    'aigc_workflow_revision',
    'aigc_workflow_template',
    'aigc_workflow_template_revision',
    'aigc_workspace',
    'aigc_workspace_file',
    'credentials',
    'departments',
    'menus',
    'role_menus',
    'roles',
    'sessions',
    'user_departments',
    'user_roles',
    'users',
)
assert len(_ORG_FK_CASCADE_TABLES) == 66
assert len(set(_ORG_FK_CASCADE_TABLES)) == 66

# 47 tables with a single-column org index plus ``aigc_media_task`` (no org index at all).
# ``aigc_run_checkpoint_ref`` has no ``id`` column (``run_id`` is its primary key), so its
# composite is ``(organization_id, run_id)``.
_COMPOSITE_INDEX_TABLES = (
    'aigc_a2a_peer',
    'aigc_agent',
    'aigc_agent_api_key',
    'aigc_content_check',
    'aigc_content_policy',
    'aigc_conversation',
    'aigc_conversation_summary',
    'aigc_cost_alert',
    'aigc_custom_tool',
    'aigc_data_scope_grant',
    'aigc_datasource',
    'aigc_docs',
    'aigc_index_generation',
    'aigc_job',
    'aigc_knowledge',
    'aigc_mcp',
    'aigc_media_task',
    'aigc_memory',
    'aigc_memory_embedding',
    'aigc_memory_setting',
    'aigc_message',
    'aigc_model',
    'aigc_model_call',
    'aigc_model_route',
    'aigc_notification',
    'aigc_openapi_connector',
    'aigc_oss',
    'aigc_prompt_template',
    'aigc_query_review',
    'aigc_quota',
    'aigc_run',
    'aigc_run_checkpoint_ref',
    'aigc_run_event',
    'aigc_sandbox_execution',
    'aigc_security_event',
    'aigc_segment',
    'aigc_skill',
    'aigc_workflow',
    'aigc_workflow_template',
    'aigc_workspace',
    'credentials',
    'menus',
    'organization_invitations',
    'organization_profiles',
    'payments',
    'sessions',
    'subscriptions',
    'user_organizations',
)
assert len(_COMPOSITE_INDEX_TABLES) == 48

# SQLite rewrites tables in batch mode; existing FKs are mostly unnamed, so the convention
# gives the organization FK the same stable name the PostgreSQL migrations used.
_FK_NAMING = {'fk': '%(table_name)s_%(column_0_name)s_fkey'}

_SQLITE_BACKFILL = """
INSERT INTO aigc_checkpoint_thread
    (id, organization_id, thread_id, run_id, scope, created_at)
SELECT lower(hex(randomblob(16))), organization_id, checkpoint_thread_id, id,
       'workflow', create_time
FROM aigc_run
WHERE id IN (
    SELECT min(id) FROM aigc_run
    WHERE checkpoint_thread_id IS NOT NULL AND checkpoint_thread_id <> ''
    GROUP BY checkpoint_thread_id
)
  AND NOT EXISTS (
      SELECT 1 FROM aigc_checkpoint_thread AS existing
      WHERE existing.thread_id = aigc_run.checkpoint_thread_id
  )
"""

_POSTGRES_BACKFILL = """
INSERT INTO aigc_checkpoint_thread
    (id, organization_id, thread_id, run_id, scope, created_at)
SELECT md5(aigc_run.id || clock_timestamp()::text), organization_id,
       checkpoint_thread_id, id, 'workflow', create_time
FROM aigc_run
WHERE id IN (
    SELECT min(id) FROM aigc_run
    WHERE checkpoint_thread_id IS NOT NULL AND checkpoint_thread_id <> ''
    GROUP BY checkpoint_thread_id
)
ON CONFLICT (thread_id) DO NOTHING
"""


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == 'postgresql'


def _enable_tenant_rls() -> None:
    if not _is_postgresql():
        return
    for table in _RLS_TABLES:
        op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
        op.execute(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
        op.execute(
            f'CREATE POLICY "{table}_tenant_isolation" ON "{table}" '
            f'USING ({_BYPASS} OR {_ORG}) '
            f'WITH CHECK ({_BYPASS} OR {_ORG})'
        )


def _drop_tenant_rls() -> None:
    if not _is_postgresql():
        return
    for table in _RLS_TABLES:
        op.execute(f'DROP POLICY IF EXISTS "{table}_tenant_isolation" ON "{table}"')


def _set_org_fk(table: str, *, cascade: bool) -> None:
    """Rewrite the organization FK with or without ON DELETE CASCADE."""
    name = f'{table}_organization_id_fkey'
    ondelete = 'CASCADE' if cascade else None
    if _is_postgresql():
        op.drop_constraint(name, table, type_='foreignkey')
        op.create_foreign_key(
            name, table, 'organizations', ['organization_id'], ['id'],
            ondelete=ondelete,
        )
        return
    with op.batch_alter_table(
        table, recreate='always', naming_convention=_FK_NAMING,
    ) as batch:
        batch.drop_constraint(name, type_='foreignkey')
        batch.create_foreign_key(
            name, 'organizations', ['organization_id'], ['id'],
            ondelete=ondelete,
        )


def _composite_index_name(table: str) -> tuple[str, list[str]]:
    if table == 'aigc_run_checkpoint_ref':
        return (
            'ix_aigc_run_checkpoint_ref_organization_id_run_id',
            ['organization_id', 'run_id'],
        )
    return f'ix_{table}_organization_id_id', ['organization_id', 'id']


def backfill_sql() -> str:
    """The idempotent mapping backfill for the current dialect."""
    return _POSTGRES_BACKFILL if _is_postgresql() else _SQLITE_BACKFILL


def upgrade() -> None:
    # 1. New tables (no RLS yet; the deletion step FK is part of the table).
    op.create_table(
        'aigc_tenant_lifecycle_event',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('action', sa.String(40), nullable=False),
        sa.Column('actor_account_id', sa.String(50), nullable=True),
        sa.Column('request_id', sa.String(64), nullable=True),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('detail_json', sa.Text(), nullable=False,
                  server_default=sa.text("'{}'")),
        sa.Column('idempotency_key', sa.String(120), nullable=True),
        sa.Column('create_time', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='aigc_tenant_lifecycle_event_pkey'),
        sa.UniqueConstraint(
            'organization_id', 'idempotency_key',
            name='aigc_tenant_lifecycle_event_org_idem_key',
        ),
    )
    op.create_index(
        'ix_aigc_tenant_lifecycle_event_organization_id_create_time',
        'aigc_tenant_lifecycle_event', ['organization_id', 'create_time'],
    )
    op.create_index(
        'ix_aigc_tenant_lifecycle_event_org_action_time',
        'aigc_tenant_lifecycle_event', ['organization_id', 'action', 'create_time'],
    )

    op.create_table(
        'aigc_tenant_deletion',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('status', sa.String(20), nullable=False,
                  server_default=sa.text("'REQUESTED'")),
        sa.Column('mode', sa.String(20), nullable=False),
        sa.Column('requested_by_account_id', sa.String(50), nullable=True),
        sa.Column('requested_at', sa.BigInteger(), nullable=False),
        sa.Column('scheduled_for', sa.BigInteger(), nullable=False),
        sa.Column('started_at', sa.BigInteger(), nullable=True),
        sa.Column('completed_at', sa.BigInteger(), nullable=True),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('idempotency_key', sa.String(120), nullable=False),
        sa.PrimaryKeyConstraint('id', name='aigc_tenant_deletion_pkey'),
        sa.UniqueConstraint(
            'idempotency_key', name='aigc_tenant_deletion_idempotency_key_key',
        ),
    )
    op.create_index(
        'ix_aigc_tenant_deletion_organization_id_status',
        'aigc_tenant_deletion', ['organization_id', 'status'],
    )
    op.create_index(
        'ix_aigc_tenant_deletion_status_scheduled_for',
        'aigc_tenant_deletion', ['status', 'scheduled_for'],
    )

    op.create_table(
        'aigc_tenant_deletion_step',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('deletion_id', sa.String(50), nullable=False),
        sa.Column('step_key', sa.String(60), nullable=False),
        sa.Column('status', sa.String(20), nullable=False,
                  server_default=sa.text("'PENDING'")),
        sa.Column('attempt', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('detail_json', sa.Text(), nullable=False,
                  server_default=sa.text("'{}'")),
        sa.Column('started_at', sa.BigInteger(), nullable=True),
        sa.Column('completed_at', sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint('id', name='aigc_tenant_deletion_step_pkey'),
        sa.ForeignKeyConstraint(
            ['deletion_id'], ['aigc_tenant_deletion.id'], ondelete='CASCADE',
            name='aigc_tenant_deletion_step_deletion_id_fkey',
        ),
        sa.UniqueConstraint(
            'deletion_id', 'step_key',
            name='aigc_tenant_deletion_step_deletion_id_step_key_key',
        ),
    )
    op.create_index(
        'ix_aigc_tenant_deletion_step_organization_id_step_key',
        'aigc_tenant_deletion_step', ['organization_id', 'step_key'],
    )
    op.create_index(
        'ix_aigc_tenant_deletion_step_deletion_id_status',
        'aigc_tenant_deletion_step', ['deletion_id', 'status'],
    )

    op.create_table(
        'aigc_checkpoint_thread',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('thread_id', sa.String(64), nullable=False),
        sa.Column('run_id', sa.String(50), nullable=True),
        sa.Column('scope', sa.String(20), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('erased_at', sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint('id', name='aigc_checkpoint_thread_pkey'),
        sa.ForeignKeyConstraint(
            ['organization_id'], ['organizations.id'], ondelete='CASCADE',
            name='aigc_checkpoint_thread_organization_id_fkey',
        ),
        sa.UniqueConstraint(
            'thread_id', name='aigc_checkpoint_thread_thread_id_key',
        ),
    )
    op.create_index(
        'ix_aigc_checkpoint_thread_organization_id_created_at',
        'aigc_checkpoint_thread', ['organization_id', 'created_at'],
    )

    op.create_table(
        'aigc_tenant_metric',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('metric', sa.String(60), nullable=False),
        sa.Column('window_kind', sa.String(10), nullable=False),
        sa.Column('window_start', sa.BigInteger(), nullable=False),
        sa.Column('dimension_key', sa.String(120), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('value', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('update_time', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='aigc_tenant_metric_pkey'),
        sa.ForeignKeyConstraint(
            ['organization_id'], ['organizations.id'], ondelete='CASCADE',
            name='aigc_tenant_metric_organization_id_fkey',
        ),
        sa.UniqueConstraint(
            'organization_id', 'metric', 'window_kind', 'window_start', 'dimension_key',
            name='aigc_tenant_metric_org_metric_window_dim_key',
        ),
    )
    op.create_index(
        'ix_aigc_tenant_metric_organization_id_metric_window_start',
        'aigc_tenant_metric', ['organization_id', 'metric', 'window_start'],
    )

    # 2. Organization lifecycle columns. Server default backfills existing rows on both
    # dialects without a separate UPDATE. Offline PostgreSQL cannot reflect, so batch
    # mode (used for the SQLite table rewrite) is only entered online.
    if _is_postgresql():
        op.add_column('organizations', sa.Column(
            'lifecycle_state', sa.String(20), nullable=False,
            server_default=sa.text("'ACTIVE'"),
        ))
        op.add_column('organizations', sa.Column(
            'deactivated_at', sa.BigInteger(), nullable=True,
        ))
    else:
        with op.batch_alter_table('organizations') as batch:
            batch.add_column(sa.Column(
                'lifecycle_state', sa.String(20), nullable=False,
                server_default=sa.text("'ACTIVE'"),
            ))
            batch.add_column(sa.Column('deactivated_at', sa.BigInteger(), nullable=True))

    # 3. 66 organization FKs become cascading.
    for table in _ORG_FK_CASCADE_TABLES:
        _set_org_fk(table, cascade=True)

    # 4. Composite tenant indexes on the 48 tables that lacked one.
    for table in _COMPOSITE_INDEX_TABLES:
        name, columns = _composite_index_name(table)
        op.create_index(name, table, columns)

    # 5. Backfill the thread mapping from durable runs (idempotent).
    op.execute(backfill_sql())

    # 6. Saver-table RLS is deliberately NOT added: AsyncPostgresSaver opens its own
    # connection and cannot be proven to set ``app.organization_id``. Isolation is
    # enforced by the mapping plus application guards and purge; reported as an open
    # acceptance item rather than hidden behind a policy that never matches.

    # 7. RLS for the five tenant tables introduced here (PostgreSQL only).
    _enable_tenant_rls()


def downgrade() -> None:
    _drop_tenant_rls()

    # Reverse the 48 indexes (checkpoint_ref's name differs).
    for table in reversed(_COMPOSITE_INDEX_TABLES):
        name, _columns = _composite_index_name(table)
        op.drop_index(name, table_name=table)

    for table in reversed(_ORG_FK_CASCADE_TABLES):
        _set_org_fk(table, cascade=False)

    if _is_postgresql():
        op.drop_column('organizations', 'deactivated_at')
        op.drop_column('organizations', 'lifecycle_state')
    else:
        with op.batch_alter_table('organizations') as batch:
            batch.drop_column('deactivated_at')
            batch.drop_column('lifecycle_state')

    for table in (
        'aigc_tenant_deletion_step',
        'aigc_tenant_deletion',
        'aigc_tenant_lifecycle_event',
        'aigc_tenant_metric',
        'aigc_checkpoint_thread',
    ):
        op.drop_table(table)