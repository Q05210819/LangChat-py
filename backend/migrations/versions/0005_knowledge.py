"""knowledge retrieval columns, documents and segments

Revision ID: 0005_knowledge
Revises: 0004_runtime
Create Date: 2026-12-01

Explicit DDL mirroring app/knowledge/entities.py. ``aigc_knowledge`` gains its retrieval
configuration; ``aigc_docs`` and ``aigc_segment`` cascade with their knowledge base and
document so deleting a document immediately removes every recallable segment.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_knowledge"
down_revision: str | Sequence[str] | None = "0004_runtime"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KNOWLEDGE_COLUMNS = (
    "cover_url", "tags", "vector_store_id", "vector_model_id", "max_results", "min_score",
)


def upgrade() -> None:
    with op.batch_alter_table("aigc_knowledge") as batch:
        batch.add_column(sa.Column("cover_url", sa.String(500), nullable=True))
        batch.add_column(sa.Column("tags", sa.Text(), nullable=True))
        batch.add_column(sa.Column("vector_store_id", sa.String(50), nullable=True))
        batch.add_column(sa.Column("vector_model_id", sa.String(50), nullable=True))
        batch.add_column(sa.Column(
            "max_results", sa.Integer(), nullable=False, server_default=sa.text("5"),
        ))
        batch.add_column(sa.Column(
            "min_score", sa.Double(), nullable=False, server_default=sa.text("0.0"),
        ))

    op.create_table(
        "aigc_docs",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("knowledge_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("oss_id", sa.String(50), nullable=True),
        sa.Column("parent_id", sa.String(50), nullable=True),
        sa.Column("name", sa.String(500), nullable=False),
        sa.Column("type", sa.String(50), nullable=False),
        sa.Column("ext", sa.String(20), nullable=True),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("url", sa.String(1000), nullable=True),
        sa.Column("pdf_url", sa.String(1000), nullable=True),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("ingestion_config", sa.Text(), nullable=False),
        sa.Column("embed_status", sa.String(20), nullable=False),
        sa.Column("embed_error", sa.Text(), nullable=True),
        sa.Column("embed_start_time", sa.BigInteger(), nullable=True),
        sa.Column("embed_end_time", sa.BigInteger(), nullable=True),
        sa.Column("indexing_status", sa.Integer(), nullable=False),
        sa.Column("char_count", sa.Integer(), nullable=False),
        sa.Column("segment_count", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_docs_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_docs_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_id"], ["aigc_knowledge.id"], ondelete="CASCADE",
            name="aigc_docs_knowledge_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_docs_owner_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["oss_id"], ["aigc_oss.id"], ondelete="SET NULL",
            name="aigc_docs_oss_id_fkey",
        ),
    )
    op.create_index("ix_aigc_docs_organization_id", "aigc_docs", ["organization_id"])
    op.create_index("ix_aigc_docs_knowledge_id", "aigc_docs", ["knowledge_id"])
    op.create_index("ix_aigc_docs_owner_id", "aigc_docs", ["owner_id"])

    op.create_table(
        "aigc_segment",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("knowledge_id", sa.String(50), nullable=False),
        sa.Column("document_id", sa.String(50), nullable=False),
        sa.Column("name", sa.String(200), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("content_revision", sa.Integer(), nullable=False),
        sa.Column("index_hash", sa.String(64), nullable=True),
        sa.Column("status", sa.Integer(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_segment_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_segment_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_id"], ["aigc_knowledge.id"], ondelete="CASCADE",
            name="aigc_segment_knowledge_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"], ["aigc_docs.id"], ondelete="CASCADE",
            name="aigc_segment_document_id_fkey",
        ),
    )
    op.create_index("ix_aigc_segment_organization_id", "aigc_segment", ["organization_id"])
    op.create_index("ix_aigc_segment_knowledge_id", "aigc_segment", ["knowledge_id"])
    op.create_index("ix_aigc_segment_document_id", "aigc_segment", ["document_id"])


def downgrade() -> None:
    op.drop_index("ix_aigc_segment_document_id", table_name="aigc_segment")
    op.drop_index("ix_aigc_segment_knowledge_id", table_name="aigc_segment")
    op.drop_index("ix_aigc_segment_organization_id", table_name="aigc_segment")
    op.drop_table("aigc_segment")

    op.drop_index("ix_aigc_docs_owner_id", table_name="aigc_docs")
    op.drop_index("ix_aigc_docs_knowledge_id", table_name="aigc_docs")
    op.drop_index("ix_aigc_docs_organization_id", table_name="aigc_docs")
    op.drop_table("aigc_docs")

    with op.batch_alter_table("aigc_knowledge") as batch:
        for column in reversed(KNOWLEDGE_COLUMNS):
            batch.drop_column(column)
