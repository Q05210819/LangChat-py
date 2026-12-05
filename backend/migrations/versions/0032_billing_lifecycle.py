"""Billing events, invoices, payments and the lifecycle scheduler watermark (Wave 4-A)

Revision ID: 0032_billing_lifecycle
Revises: 0031_billing_entitlements
Create Date: 2026-12-05

Adds the durable records Wave 4 needs for the subscription lifecycle:

* ``billing_events`` — inbound webhook deliveries and local lifecycle transitions.
  ``external_event_id`` is UNIQUE, so the write-then-act webhook path applies a replayed
  delivery at most once and repeated scheduler ticks are no-ops.
* ``invoices`` / ``payments`` — the local mirror of provider billing documents. One
  invoice per ``(organization, period_start)``; payments point at an invoice and carry
  the provider's reference so a replayed ``invoice.paid`` cannot double-book.
* ``billing_scheduler_state`` — one row per periodic task. The scheduler advances
  ``last_run_ms`` with a conditional UPDATE, which elects exactly one runner when
  several processes share the database.

Subscription ``status`` is a plain string, so the new ``SUSPENDED`` value needs no DDL.
The three tenant tables receive RLS policies on PostgreSQL, matching 0031.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0032_billing_lifecycle"
down_revision: str | Sequence[str] | None = "0031_billing_entitlements"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Tenant tables introduced here; the platform watermark is global and has no policy.
_RLS_TABLES = ('billing_events', 'invoices', 'payments')
_BYPASS = "current_setting('app.tenant_bypass', true) = 'on'"
_ORG = "organization_id = current_setting('app.organization_id', true)"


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


def upgrade() -> None:
    op.create_table(
        'billing_events',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('provider', sa.String(40), nullable=False),
        sa.Column('event_type', sa.String(60), nullable=False),
        sa.Column('external_event_id', sa.String(200), nullable=False),
        sa.Column('payload_json', sa.Text(), nullable=False,
                  server_default=sa.text("'{}'")),
        sa.Column('processed_at', sa.BigInteger(), nullable=True),
        sa.Column('create_time', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.PrimaryKeyConstraint('id', name='billing_events_pkey'),
        sa.ForeignKeyConstraint(
            ['organization_id'], ['organizations.id'], ondelete='CASCADE',
            name='billing_events_organization_id_fkey',
        ),
        sa.UniqueConstraint(
            'external_event_id', name='uq_billing_events_external_event_id',
        ),
    )
    op.create_index(
        'ix_billing_events_organization_id_event_type',
        'billing_events', ['organization_id', 'event_type'],
    )
    op.create_index(
        'ix_billing_events_external_event_id',
        'billing_events', ['external_event_id'],
    )

    op.create_table(
        'invoices',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('period_start', sa.BigInteger(), nullable=False),
        sa.Column('period_end', sa.BigInteger(), nullable=False),
        sa.Column('amount', sa.Numeric(12, 2), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('currency', sa.String(8), nullable=False,
                  server_default=sa.text("'CNY'")),
        sa.Column('status', sa.String(20), nullable=False,
                  server_default=sa.text("'OPEN'")),
        sa.Column('provider', sa.String(40), nullable=True),
        sa.Column('external_ref', sa.String(200), nullable=True),
        sa.Column('create_time', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('update_time', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.PrimaryKeyConstraint('id', name='invoices_pkey'),
        sa.ForeignKeyConstraint(
            ['organization_id'], ['organizations.id'], ondelete='CASCADE',
            name='invoices_organization_id_fkey',
        ),
        sa.UniqueConstraint(
            'organization_id', 'period_start', name='uq_invoices_org_period_start',
        ),
        sa.UniqueConstraint('external_ref', name='uq_invoices_external_ref'),
    )
    op.create_index('ix_invoices_organization_id', 'invoices', ['organization_id'])

    op.create_table(
        'payments',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('invoice_id', sa.String(50), nullable=True),
        sa.Column('amount', sa.Numeric(12, 2), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('currency', sa.String(8), nullable=False,
                  server_default=sa.text("'CNY'")),
        sa.Column('status', sa.String(20), nullable=False,
                  server_default=sa.text("'SUCCEEDED'")),
        sa.Column('provider', sa.String(40), nullable=True),
        sa.Column('external_ref', sa.String(200), nullable=True),
        sa.Column('paid_at', sa.BigInteger(), nullable=True),
        sa.Column('create_time', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.PrimaryKeyConstraint('id', name='payments_pkey'),
        sa.ForeignKeyConstraint(
            ['organization_id'], ['organizations.id'], ondelete='CASCADE',
            name='payments_organization_id_fkey',
        ),
        sa.ForeignKeyConstraint(
            ['invoice_id'], ['invoices.id'], ondelete='CASCADE',
            name='payments_invoice_id_fkey',
        ),
        sa.UniqueConstraint('external_ref', name='uq_payments_external_ref'),
    )
    op.create_index('ix_payments_organization_id', 'payments', ['organization_id'])
    op.create_index('ix_payments_invoice_id', 'payments', ['invoice_id'])

    op.create_table(
        'billing_scheduler_state',
        sa.Column('task', sa.String(50), nullable=False),
        sa.Column('last_run_ms', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('update_time', sa.BigInteger(), nullable=False,
                  server_default=sa.text('0')),
        sa.PrimaryKeyConstraint('task', name='billing_scheduler_state_pkey'),
    )

    _enable_tenant_rls()


def downgrade() -> None:
    op.drop_index('ix_payments_invoice_id', table_name='payments')
    op.drop_index('ix_payments_organization_id', table_name='payments')
    op.drop_table('payments')
    op.drop_index('ix_invoices_organization_id', table_name='invoices')
    op.drop_table('invoices')
    op.drop_index(
        'ix_billing_events_external_event_id', table_name='billing_events',
    )
    op.drop_index(
        'ix_billing_events_organization_id_event_type', table_name='billing_events',
    )
    op.drop_table('billing_events')
    op.drop_table('billing_scheduler_state')