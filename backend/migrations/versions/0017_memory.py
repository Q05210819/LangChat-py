"""Long-term memory: memory, embeddings, conversation summaries and per-user settings

Revision ID: 0017_memory
Revises: 0016_knowledge_retrieval
Create Date: 2026-12-03

Adds the M4 WS6 storage surface:

* ``aigc_memory`` — candidate/confirmed memory fragments. ``scope`` is PRIVATE (owner-only)
  or ORG (shared only when the administrator policy is on); ORG rows must carry a
  department. Deletion is a tombstone, so the row survives until the cleanup job purges it.
* ``aigc_memory_embedding`` — a dedicated vector namespace keyed by memory+model. It never
  references ``aigc_segment_vector`` or an index generation.
* ``aigc_conversation_summary`` — rolling summary with the inclusive ``seq`` range it covers;
  uniquely replaceable per conversation+range.
* ``aigc_memory_setting`` — one opt-in row per user. No row means every feature is off.

All four tables start empty, so existing rows are untouched.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017_memory"
down_revision: str | Sequence[str] | None = "0016_knowledge_retrieval"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _audit() -> list[sa.Column]:
    return [
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "aigc_memory",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("scope", sa.String(20), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("source_message_id", sa.String(50), nullable=True),
        sa.Column("confidence", sa.Double(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=True),
        sa.Column("metadata_json", sa.Text(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_memory_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_memory_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_memory_owner_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["source_message_id"], ["aigc_message.id"], ondelete="SET NULL",
            name="aigc_memory_source_message_id_fkey",
        ),
    )
    for column in (
        "organization_id", "owner_id", "department_id", "scope", "kind",
        "source_message_id", "status", "expires_at",
    ):
        op.create_index(f"ix_aigc_memory_{column}", "aigc_memory", [column])

    op.create_table(
        "aigc_memory_embedding",
        sa.Column("memory_id", sa.String(50), nullable=False),
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("namespace", sa.String(80), nullable=False),
        sa.Column("model_fingerprint", sa.String(200), nullable=False),
        sa.Column("dimension", sa.Integer(), nullable=False),
        sa.Column("embedding", sa.Text(), nullable=False),
        sa.Column("index_status", sa.String(20), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_memory_embedding_pkey"),
        sa.UniqueConstraint(
            "memory_id", "model_fingerprint", name="uq_aigc_memory_embedding_model",
        ),
        sa.ForeignKeyConstraint(
            ["memory_id"], ["aigc_memory.id"], ondelete="CASCADE",
            name="aigc_memory_embedding_memory_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_memory_embedding_organization_id_fkey",
        ),
    )
    for column in ("memory_id", "organization_id", "index_status"):
        op.create_index(
            f"ix_aigc_memory_embedding_{column}", "aigc_memory_embedding", [column],
        )

    op.create_table(
        "aigc_conversation_summary",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("conversation_id", sa.String(50), nullable=False),
        sa.Column("source_seq_start", sa.Integer(), nullable=False),
        sa.Column("source_seq_end", sa.Integer(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_conversation_summary_pkey"),
        sa.UniqueConstraint(
            "conversation_id", "source_seq_start", "source_seq_end",
            name="uq_aigc_conversation_summary_range",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_conversation_summary_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["aigc_conversation.id"], ondelete="CASCADE",
            name="aigc_conversation_summary_conversation_id_fkey",
        ),
    )
    for column in ("organization_id", "conversation_id", "status"):
        op.create_index(
            f"ix_aigc_conversation_summary_{column}", "aigc_conversation_summary", [column],
        )

    op.create_table(
        "aigc_memory_setting",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("user_id", sa.String(50), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("extraction_enabled", sa.Boolean(), nullable=False),
        sa.Column("scope", sa.String(20), nullable=False),
        sa.Column("retention_days", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_memory_setting_pkey"),
        sa.UniqueConstraint("user_id", name="uq_aigc_memory_setting_user"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_memory_setting_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="aigc_memory_setting_user_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_memory_setting_organization_id", "aigc_memory_setting",
        ["organization_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_aigc_memory_setting_organization_id", table_name="aigc_memory_setting")
    op.drop_table("aigc_memory_setting")

    for column in ("organization_id", "conversation_id", "status"):
        op.drop_index(
            f"ix_aigc_conversation_summary_{column}", table_name="aigc_conversation_summary",
        )
    op.drop_table("aigc_conversation_summary")

    for column in ("memory_id", "organization_id", "index_status"):
        op.drop_index(
            f"ix_aigc_memory_embedding_{column}", table_name="aigc_memory_embedding",
        )
    op.drop_table("aigc_memory_embedding")

    for column in (
        "organization_id", "owner_id", "department_id", "scope", "kind",
        "source_message_id", "status", "expires_at",
    ):
        op.drop_index(f"ix_aigc_memory_{column}", table_name="aigc_memory")
    op.drop_table("aigc_memory")