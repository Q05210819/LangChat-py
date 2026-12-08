"""Data-subject request tickets for account export/erase (M3 DSAR)

Revision ID: 0037_data_subject_request
Revises: 0036_content_check_keyver
Create Date: 2026-12-08

One tenant-scoped ticket table backs the account-level DSAR intake. ``download_token``
stores only the SHA-256 hash of a one-time bearer token, so the raw value never persists.
On PostgreSQL the table gets the same FORCE RLS policy as the Wave 5 tenant tables.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0037_data_subject_request"
down_revision: str | Sequence[str] | None = "0036_content_check_keyver"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BYPASS = "current_setting('app.tenant_bypass', true) = 'on'"
_ORG = "organization_id = current_setting('app.organization_id', true)"


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == 'postgresql'


def upgrade() -> None:
    op.create_table(
        'data_subject_request',
        sa.Column('id', sa.String(50), nullable=False),
        sa.Column('organization_id', sa.String(50), nullable=False),
        sa.Column('account_id', sa.String(50), nullable=False),
        sa.Column('type', sa.String(10), nullable=False),
        sa.Column('status', sa.String(20), nullable=False,
                  server_default=sa.text("'pending'")),
        sa.Column('requested_at', sa.BigInteger(), nullable=False),
        sa.Column('completed_at', sa.BigInteger(), nullable=True),
        sa.Column('download_token', sa.String(64), nullable=True),
        sa.Column('expires_at', sa.BigInteger(), nullable=True),
        sa.Column('note', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('id', name='data_subject_request_pkey'),
        sa.ForeignKeyConstraint(
            ['organization_id'], ['organizations.id'], ondelete='CASCADE',
            name='data_subject_request_organization_id_fkey',
        ),
        sa.ForeignKeyConstraint(
            ['account_id'], ['accounts.id'], ondelete='CASCADE',
            name='data_subject_request_account_id_fkey',
        ),
        sa.UniqueConstraint(
            'download_token', name='data_subject_request_download_token_key',
        ),
    )
    op.create_index(
        'ix_data_subject_request_organization_id_requested_at',
        'data_subject_request', ['organization_id', 'requested_at'],
    )
    op.create_index(
        'ix_data_subject_request_account_id_requested_at',
        'data_subject_request', ['account_id', 'requested_at'],
    )

    if _is_postgresql():
        op.execute('ALTER TABLE "data_subject_request" ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE "data_subject_request" FORCE ROW LEVEL SECURITY')
        op.execute(
            'CREATE POLICY "data_subject_request_tenant_isolation" '
            'ON "data_subject_request" '
            f'USING ({_BYPASS} OR {_ORG}) '
            f'WITH CHECK ({_BYPASS} OR {_ORG})'
        )


def downgrade() -> None:
    if _is_postgresql():
        op.execute(
            'DROP POLICY IF EXISTS "data_subject_request_tenant_isolation" '
            'ON "data_subject_request"'
        )
    op.drop_index(
        'ix_data_subject_request_account_id_requested_at',
        table_name='data_subject_request',
    )
    op.drop_index(
        'ix_data_subject_request_organization_id_requested_at',
        table_name='data_subject_request',
    )
    op.drop_table('data_subject_request')