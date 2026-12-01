"""Agent API keys and key-scoped conversations

Revision ID: 0010_agent_api_key
Revises: 0009_datasource
Create Date: 2026-12-01

Explicit DDL mirroring app/agents/entities.py::AgentApiKey and the ``api_key_id`` columns
on conversations and runs. The raw key is never stored: ``key_hash`` is the lookup value
and the encrypted original lives in ``credentials``.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_agent_api_key"
down_revision: str | Sequence[str] | None = "0009_datasource"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUDIT_COLUMNS = (
    sa.Column("creator", sa.String(50), nullable=True),
    sa.Column("updater", sa.String(50), nullable=True),
    sa.Column("create_time", sa.BigInteger(), nullable=False),
    sa.Column("update_time", sa.BigInteger(), nullable=False),
)


def upgrade() -> None:
    op.create_table(
        "aigc_agent_api_key",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("agent_id", sa.String(50), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("remark", sa.String(500), nullable=True),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("key_hint", sa.String(64), nullable=False),
        sa.Column("credential_id", sa.String(50), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *AUDIT_COLUMNS,
        sa.PrimaryKeyConstraint("id", name="aigc_agent_api_key_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_agent_api_key_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"], ["aigc_agent.id"],
            name="aigc_agent_api_key_agent_id_fkey", ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"], ["credentials.id"],
            name="aigc_agent_api_key_credential_id_fkey", ondelete="SET NULL",
        ),
        sa.UniqueConstraint("key_hash", name="uq_aigc_agent_api_key_key_hash"),
    )
    op.create_index(
        "ix_aigc_agent_api_key_organization_id", "aigc_agent_api_key", ["organization_id"],
    )
    op.create_index(
        "ix_aigc_agent_api_key_agent_id", "aigc_agent_api_key", ["agent_id"],
    )
    op.create_index(
        "ix_aigc_agent_api_key_credential_id", "aigc_agent_api_key", ["credential_id"],
    )
    op.create_index(
        "ix_aigc_agent_api_key_status", "aigc_agent_api_key", ["status"],
    )

    for table in ("aigc_conversation", "aigc_run"):
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("api_key_id", sa.String(50), nullable=True))
        op.create_index(f"ix_{table}_api_key_id", table, ["api_key_id"])


def downgrade() -> None:
    for table in ("aigc_run", "aigc_conversation"):
        op.drop_index(f"ix_{table}_api_key_id", table_name=table)
        with op.batch_alter_table(table) as batch:
            batch.drop_column("api_key_id")

    op.drop_index("ix_aigc_agent_api_key_status", table_name="aigc_agent_api_key")
    op.drop_index("ix_aigc_agent_api_key_credential_id", table_name="aigc_agent_api_key")
    op.drop_index("ix_aigc_agent_api_key_agent_id", table_name="aigc_agent_api_key")
    op.drop_index(
        "ix_aigc_agent_api_key_organization_id", table_name="aigc_agent_api_key",
    )
    op.drop_table("aigc_agent_api_key")
