"""Plans, subscriptions, usage meters and the usage ledger (SaaS Wave 3-A)

Revision ID: 0031_billing_entitlements
Revises: 0030_account_not_null
Create Date: 2026-12-05

Adds the billing catalogue and the two tables the metering egress settles into:

* ``plans`` / ``plan_quotas`` — global catalogue. ``plan_quotas`` is the only source
  enforcement reads; the ``plans.included_*`` columns are display mirrors.
* ``subscriptions`` — exactly one active subscription per organization.
* ``usage_counters`` / ``usage_events`` — aggregated counters and the append-only,
  idempotency-keyed ledger they are reconciled against.

The same upgrade seeds the five built-in plans, their quota rows, and one ACTIVE
subscription per pre-existing organization (``org_default`` maps to LEGACY, every other
organization to FREE). It also backfills ``organizations.plan_id`` — the column itself
already exists (``app.auth.entities.Organization``), so it is only written here.

Downgrade removes the seed and drops the child tables before their parents.
"""
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

import sqlalchemy as sa
from alembic import op

revision: str = "0031_billing_entitlements"
down_revision: str | Sequence[str] | None = "0030_account_not_null"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# These three tables carry ``organization_id`` and are therefore tenant data. Wave 2-A
# froze its RLS table list at revision 0028 and documents that each later revision must
# enable RLS for the tenant tables it introduces — which is this revision's job. The
# catalogue (``plans`` / ``plan_quotas``) is global and deliberately has no policy.
_RLS_TABLES = ('subscriptions', 'usage_counters', 'usage_events')
_BYPASS = "current_setting('app.tenant_bypass', true) = 'on'"
_ORG = "organization_id = current_setting('app.organization_id', true)"

# Byte sizes are computed once; the seed stays readable.
_MIB = 1024 * 1024
_GIB = 1024 * _MIB
_TIB = 1024 * _GIB

_ALL_FEATURES = {
    'signup': True,
    'invitations': True,
    'files': True,
    'knowledge': True,
    'workflows': True,
    'media': True,
    'mcp': True,
    'sandbox': True,
}

# One dict per built-in plan. ``seat_limit`` is ``None`` for LEGACY (no seat row means
# unlimited); every other limit is a positive number enforced from plan_quotas.
_PLAN_SEED = (
    {
        'plan_id': 'plan_free', 'code': 'FREE', 'name': '免费版', 'sort_no': 10,
        'public': True, 'policy': 'HARD_BLOCK',
        'seats': 3, 'tokens': 200_000, 'runs': 200,
        'storage': 512 * _MIB, 'vectors': 20 * _MIB, 'knowledge_bases': 3,
        'rpm': 60, 'run_concurrency': 2, 'job_concurrency': 2,
        'features': {
            'knowledge': True, 'files': True, 'workflows': False,
            'media': False, 'mcp': False, 'sandbox': False,
        },
    },
    {
        'plan_id': 'plan_trial', 'code': 'TRIAL', 'name': '试用版', 'sort_no': 20,
        'public': True, 'policy': 'HARD_BLOCK',
        'seats': 10, 'tokens': 2_000_000, 'runs': 2_000,
        'storage': 5 * _GIB, 'vectors': 200 * _MIB, 'knowledge_bases': 20,
        'rpm': 300, 'run_concurrency': 3, 'job_concurrency': 4,
        'features': dict(_ALL_FEATURES),
    },
    {
        'plan_id': 'plan_pro', 'code': 'PRO', 'name': '专业版', 'sort_no': 30,
        'public': True, 'policy': 'HARD_BLOCK',
        'seats': 20, 'tokens': 5_000_000, 'runs': 5_000,
        'storage': 20 * _GIB, 'vectors': 500 * _MIB, 'knowledge_bases': 100,
        'rpm': 600, 'run_concurrency': 5, 'job_concurrency': 8,
        'features': dict(_ALL_FEATURES),
    },
    {
        'plan_id': 'plan_enterprise', 'code': 'ENTERPRISE', 'name': '企业版', 'sort_no': 40,
        'public': True, 'policy': 'METERED',
        'seats': 100, 'tokens': 50_000_000, 'runs': 50_000,
        'storage': 100 * _GIB, 'vectors': 2 * _GIB, 'knowledge_bases': 1_000,
        'rpm': 3_000, 'run_concurrency': 20, 'job_concurrency': 32,
        'features': dict(_ALL_FEATURES),
    },
    {
        'plan_id': 'plan_legacy', 'code': 'LEGACY', 'name': '历史版', 'sort_no': 0,
        'public': False, 'policy': 'METERED',
        'seats': None, 'tokens': 1_000_000_000, 'runs': 1_000_000,
        'storage': 1 * _TIB, 'vectors': 10 * _GIB, 'knowledge_bases': 10_000,
        'rpm': 0, 'run_concurrency': 5, 'job_concurrency': 8,
        'features': dict(_ALL_FEATURES),
    },
)


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


def _quota_rows(plan: dict) -> list[dict]:
    """Build the eight (or seven, for LEGACY) quota rows for one plan."""
    metrics = (
        ('run', plan['runs'], 'MONTH'),
        ('token', plan['tokens'], 'MONTH'),
        ('storage_byte', plan['storage'], 'TOTAL'),
        ('vector_byte', plan['vectors'], 'TOTAL'),
        ('knowledge_base', plan['knowledge_bases'], 'TOTAL'),
        ('seat', plan['seats'], 'TOTAL'),
        ('run_concurrency', plan['run_concurrency'], 'TOTAL'),
        ('job_concurrency', plan['job_concurrency'], 'TOTAL'),
    )
    rows: list[dict] = []
    for metric, limit, window in metrics:
        if limit is None:
            # No row means unlimited; LEGACY expresses unlimited seats this way.
            continue
        rows.append({
            'id': f"pq_{plan['code'].lower()}_{metric}",
            'plan_id': plan['plan_id'],
            'metric': metric,
            'limit_value': int(limit),
            'window_kind': window,
            'overage_policy': plan['policy'],
        })
    return rows


def _seed_plans() -> None:
    now = _now_ms()
    plans = sa.table(
        'plans',
        sa.column('id', sa.String),
        sa.column('code', sa.String),
        sa.column('name', sa.String),
        sa.column('description', sa.String),
        sa.column('price', sa.Numeric),
        sa.column('currency', sa.String),
        sa.column('billing_period', sa.String),
        sa.column('included_seats', sa.Integer),
        sa.column('included_tokens', sa.BigInteger),
        sa.column('included_cost', sa.Numeric),
        sa.column('included_storage_bytes', sa.BigInteger),
        sa.column('included_vector_bytes', sa.BigInteger),
        sa.column('included_knowledge_bases', sa.Integer),
        sa.column('rate_limit_rpm', sa.Integer),
        sa.column('features_json', sa.String),
        sa.column('overage_policy', sa.String),
        sa.column('is_public', sa.Boolean),
        sa.column('sort_no', sa.Integer),
        sa.column('create_time', sa.BigInteger),
        sa.column('update_time', sa.BigInteger),
    )
    rows = [{
        'id': plan['plan_id'],
        'code': plan['code'],
        'name': plan['name'],
        'description': None,
        'price': Decimal('0'),
        'currency': 'CNY',
        'billing_period': 'MONTHLY',
        'included_seats': plan['seats'] or 0,
        'included_tokens': plan['tokens'],
        'included_cost': Decimal('0'),
        'included_storage_bytes': plan['storage'],
        'included_vector_bytes': plan['vectors'],
        'included_knowledge_bases': plan['knowledge_bases'],
        'rate_limit_rpm': plan['rpm'],
        'features_json': json.dumps(plan['features'], ensure_ascii=False),
        'overage_policy': plan['policy'],
        'is_public': plan['public'],
        'sort_no': plan['sort_no'],
        'create_time': now,
        'update_time': now,
    } for plan in _PLAN_SEED]
    op.bulk_insert(plans, rows)

    quotas = sa.table(
        'plan_quotas',
        sa.column('id', sa.String),
        sa.column('plan_id', sa.String),
        sa.column('metric', sa.String),
        sa.column('limit_value', sa.BigInteger),
        sa.column('window_kind', sa.String),
        sa.column('overage_policy', sa.String),
    )
    op.bulk_insert(quotas, [row for plan in _PLAN_SEED for row in _quota_rows(plan)])


def _seed_subscriptions() -> None:
    """Give every existing organization an ACTIVE subscription and backfill plan_id.

    Expressed as INSERT ... SELECT so the same statement runs online and in offline
    ``--sql`` mode (where a row-by-row SELECT would return nothing).
    """
    now = _now_ms()
    end = now + 30 * 24 * 60 * 60 * 1000
    op.execute(sa.text(
        f"""
        INSERT INTO subscriptions (
            id, organization_id, plan_id, status, current_period_start,
            current_period_end, trial_ends_at, seats, cancel_at_period_end,
            external_ref, provider, create_time, update_time
        )
        SELECT
            'sub_' || substr(o.id, 1, 46),
            o.id,
            CASE WHEN o.id = 'org_default' THEN 'plan_legacy' ELSE 'plan_free' END,
            'ACTIVE',
            {now},
            {end},
            NULL,
            COALESCE((
                SELECT p.included_seats FROM plans p
                WHERE p.id = CASE
                    WHEN o.id = 'org_default' THEN 'plan_legacy' ELSE 'plan_free'
                END
            ), 0),
            false,
            NULL,
            NULL,
            {now},
            {now}
        FROM organizations o
        WHERE NOT EXISTS (
            SELECT 1 FROM subscriptions s WHERE s.organization_id = o.id
        )
        """
    ))
    op.execute(sa.text(
        """
        UPDATE organizations
        SET plan_id = CASE
            WHEN id = 'org_default' THEN 'plan_legacy' ELSE 'plan_free'
        END
        WHERE plan_id IS NULL
        """
    ))


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == 'postgresql'


def _seed_as_platform() -> None:
    """Let the seed write tenant tables that 0029 already placed under FORCE RLS.

    ``organizations`` acquired RLS in 0029 and the three billing tables in this revision,
    so a deployer role that owns the tables but is not a superuser would otherwise be
    denied by ``FORCE ROW LEVEL SECURITY``. The documented platform bypass is set
    transaction-locally, so it lapses when this migration commits.
    """
    if _is_postgresql():
        op.execute("SELECT set_config('app.tenant_bypass', 'on', true)")


def _enable_tenant_rls() -> None:
    """Enable RLS + tenant policy on the tables this revision adds (PostgreSQL only)."""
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


def upgrade() -> None:
    op.create_table(
        'plans',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('code', sa.String(40), nullable=False),
        sa.Column('name', sa.String(100), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('price', sa.Numeric(12, 2), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('currency', sa.String(8), nullable=False,
                  server_default=sa.text("'CNY'")),
        sa.Column('billing_period', sa.String(20), nullable=False,
                  server_default=sa.text("'MONTHLY'")),
        sa.Column('included_seats', sa.Integer(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('included_tokens', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('included_cost', sa.Numeric(12, 2), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('included_storage_bytes', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('included_vector_bytes', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('included_knowledge_bases', sa.Integer(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('rate_limit_rpm', sa.Integer(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('features_json', sa.Text(), nullable=False,
                  server_default=sa.text("'{}'")),
        sa.Column('overage_policy', sa.String(20), nullable=False,
                  server_default=sa.text("'HARD_BLOCK'")),
        sa.Column('is_public', sa.Boolean(), nullable=False,
                  server_default=sa.text('true')),
        sa.Column('sort_no', sa.Integer(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('create_time', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('update_time', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.PrimaryKeyConstraint('id', name='plans_pkey'),
        sa.UniqueConstraint('code', name='uq_plans_code'),
    )

    op.create_table(
        'plan_quotas',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('plan_id', sa.String(50), nullable=False),
        sa.Column('metric', sa.String(40), nullable=False),
        sa.Column('limit_value', sa.BigInteger(), nullable=False),
        sa.Column('window_kind', sa.String(20), nullable=False),
        sa.Column('overage_policy', sa.String(20), nullable=False),
        sa.PrimaryKeyConstraint('id', name='plan_quotas_pkey'),
        sa.ForeignKeyConstraint(
            ['plan_id'], ['plans.id'], ondelete='CASCADE',
            name='plan_quotas_plan_id_fkey',
        ),
        sa.UniqueConstraint('plan_id', 'metric', name='uq_plan_quotas_plan_id_metric'),
    )
    op.create_index('ix_plan_quotas_plan_id', 'plan_quotas', ['plan_id'])

    op.create_table(
        'subscriptions',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('plan_id', sa.String(50), nullable=False),
        sa.Column('status', sa.String(20), nullable=False,
                  server_default=sa.text("'TRIALING'")),
        sa.Column('current_period_start', sa.BigInteger(), nullable=False),
        sa.Column('current_period_end', sa.BigInteger(), nullable=False),
        sa.Column('trial_ends_at', sa.BigInteger(), nullable=True),
        sa.Column('seats', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('cancel_at_period_end', sa.Boolean(), nullable=False,
                  server_default=sa.text('false')),
        sa.Column('external_ref', sa.String(200), nullable=True),
        sa.Column('provider', sa.String(40), nullable=True),
        sa.Column('create_time', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('update_time', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.PrimaryKeyConstraint('id', name='subscriptions_pkey'),
        sa.ForeignKeyConstraint(
            ['organization_id'], ['organizations.id'], ondelete='CASCADE',
            name='subscriptions_organization_id_fkey',
        ),
        sa.ForeignKeyConstraint(
            ['plan_id'], ['plans.id'], name='subscriptions_plan_id_fkey',
        ),
        sa.UniqueConstraint(
            'organization_id', name='uq_subscriptions_organization_id',
        ),
        sa.UniqueConstraint('external_ref', name='uq_subscriptions_external_ref'),
    )
    op.create_index(
        'ix_subscriptions_organization_id', 'subscriptions', ['organization_id'],
    )
    op.create_index('ix_subscriptions_status', 'subscriptions', ['status'])

    op.create_table(
        'usage_counters',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('metric', sa.String(40), nullable=False),
        sa.Column('window_start', sa.BigInteger(), nullable=False),
        sa.Column('window_end', sa.BigInteger(), nullable=False),
        sa.Column('used', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('cost_used', sa.Numeric(18, 6), nullable=False,
                  server_default=sa.text('0')),
        sa.PrimaryKeyConstraint('id', name='usage_counters_pkey'),
        sa.ForeignKeyConstraint(
            ['organization_id'], ['organizations.id'], ondelete='CASCADE',
            name='usage_counters_organization_id_fkey',
        ),
        sa.UniqueConstraint(
            'organization_id', 'metric', 'window_start',
            name='uq_usage_counters_org_metric_window',
        ),
    )
    op.create_index(
        'ix_usage_counters_organization_id_metric',
        'usage_counters', ['organization_id', 'metric'],
    )

    op.create_table(
        'usage_events',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('metric', sa.String(40), nullable=False),
        sa.Column('quantity', sa.BigInteger(), nullable=False),
        sa.Column('amount', sa.Numeric(18, 6), nullable=True),
        sa.Column('run_id', sa.String(50), nullable=True),
        sa.Column('resource_type', sa.String(40), nullable=True),
        sa.Column('resource_id', sa.String(200), nullable=True),
        sa.Column('source', sa.String(40), nullable=False),
        sa.Column('idempotency_key', sa.String(200), nullable=False),
        sa.Column('create_time', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.PrimaryKeyConstraint('id', name='usage_events_pkey'),
        sa.ForeignKeyConstraint(
            ['organization_id'], ['organizations.id'], ondelete='CASCADE',
            name='usage_events_organization_id_fkey',
        ),
        sa.UniqueConstraint(
            'idempotency_key', name='uq_usage_events_idempotency_key',
        ),
    )
    op.create_index(
        'ix_usage_events_organization_id_metric_create_time',
        'usage_events', ['organization_id', 'metric', 'create_time'],
    )

    _seed_as_platform()
    _seed_plans()
    _seed_subscriptions()
    _enable_tenant_rls()


def downgrade() -> None:
    # Undo the plan_id backfill before the catalogue that gave it meaning disappears
    # (organizations is already under FORCE RLS from 0029, hence the bypass).
    _seed_as_platform()
    op.execute(sa.text('UPDATE organizations SET plan_id = NULL'))
    op.drop_index(
        'ix_usage_events_organization_id_metric_create_time',
        table_name='usage_events',
    )
    op.drop_index(
        'ix_usage_counters_organization_id_metric', table_name='usage_counters',
    )
    op.drop_index('ix_subscriptions_status', table_name='subscriptions')
    op.drop_index(
        'ix_subscriptions_organization_id', table_name='subscriptions',
    )
    op.drop_index('ix_plan_quotas_plan_id', table_name='plan_quotas')
    op.drop_table('usage_events')
    op.drop_table('usage_counters')
    op.drop_table('subscriptions')
    op.drop_table('plan_quotas')
    op.drop_table('plans')