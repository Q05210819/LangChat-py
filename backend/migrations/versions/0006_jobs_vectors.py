"""recoverable jobs, index generations and exact vector rows

Revision ID: 0006_jobs_vectors
Revises: 0005_knowledge
Create Date: 2026-12-01

Explicit DDL mirroring app/jobs/entities.py and the generation/vector tables in
app/knowledge/entities.py. PostgreSQL deployments additionally need the ``vector``
extension installed; collections themselves are created lazily per generation, so this
migration stays runnable without superuser rights.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_jobs_vectors"
down_revision: str | Sequence[str] | None = "0005_knowledge"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUDIT_COLUMNS = (
    sa.Column("creator", sa.String(50), nullable=True),
    sa.Column("updater", sa.String(50), nullable=True),
    sa.Column("create_time", sa.BigInteger(), nullable=False),
    sa.Column("update_time", sa.BigInteger(), nullable=False),
)


def upgrade() -> None:
    with op.batch_alter_table("aigc_docs") as batch:
        batch.add_column(sa.Column("active_generation_id", sa.String(50), nullable=True))

    op.create_table(
        "aigc_job",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("kind", sa.String(50), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("attempt_token", sa.String(50), nullable=True),
        sa.Column("worker_id", sa.String(100), nullable=True),
        sa.Column("lease_expires_at", sa.BigInteger(), nullable=True),
        sa.Column("available_at", sa.BigInteger(), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        *AUDIT_COLUMNS,
        sa.PrimaryKeyConstraint("id", name="aigc_job_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_job_organization_id_fkey",
        ),
    )
    op.create_index("ix_aigc_job_organization_id", "aigc_job", ["organization_id"])
    op.create_index("ix_aigc_job_kind", "aigc_job", ["kind"])
    op.create_index("ix_aigc_job_status", "aigc_job", ["status"])
    op.create_index("ix_aigc_job_available_at", "aigc_job", ["available_at"])

    op.create_table(
        "aigc_index_generation",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("knowledge_id", sa.String(50), nullable=False),
        sa.Column("document_id", sa.String(50), nullable=False),
        sa.Column("embedding_model_id", sa.String(50), nullable=False),
        sa.Column("fingerprint", sa.String(200), nullable=False),
        sa.Column("dimension", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("collection", sa.String(80), nullable=False),
        sa.Column("segment_count", sa.Integer(), nullable=False),
        sa.Column("activated_at", sa.BigInteger(), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        *AUDIT_COLUMNS,
        sa.PrimaryKeyConstraint("id", name="aigc_index_generation_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_index_generation_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_id"], ["aigc_knowledge.id"], ondelete="CASCADE",
            name="aigc_index_generation_knowledge_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"], ["aigc_docs.id"], ondelete="CASCADE",
            name="aigc_index_generation_document_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_index_generation_organization_id", "aigc_index_generation",
        ["organization_id"],
    )
    op.create_index(
        "ix_aigc_index_generation_knowledge_id", "aigc_index_generation", ["knowledge_id"],
    )
    op.create_index(
        "ix_aigc_index_generation_document_id", "aigc_index_generation", ["document_id"],
    )
    op.create_index(
        "ix_aigc_index_generation_status", "aigc_index_generation", ["status"],
    )

    op.create_table(
        "aigc_segment_vector",
        sa.Column("generation_id", sa.String(50), nullable=False),
        sa.Column("segment_id", sa.String(50), nullable=False),
        sa.Column("knowledge_id", sa.String(50), nullable=False),
        sa.Column("document_id", sa.String(50), nullable=False),
        sa.Column("content_revision", sa.Integer(), nullable=False),
        sa.Column("dimension", sa.Integer(), nullable=False),
        sa.Column("embedding", sa.Text(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *AUDIT_COLUMNS,
        sa.PrimaryKeyConstraint("id", name="aigc_segment_vector_pkey"),
        sa.UniqueConstraint("generation_id", "segment_id"),
        sa.ForeignKeyConstraint(
            ["generation_id"], ["aigc_index_generation.id"], ondelete="CASCADE",
            name="aigc_segment_vector_generation_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["segment_id"], ["aigc_segment.id"], ondelete="CASCADE",
            name="aigc_segment_vector_segment_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_segment_vector_generation_id", "aigc_segment_vector", ["generation_id"],
    )
    op.create_index(
        "ix_aigc_segment_vector_segment_id", "aigc_segment_vector", ["segment_id"],
    )
    op.create_index(
        "ix_aigc_segment_vector_knowledge_id", "aigc_segment_vector", ["knowledge_id"],
    )
    op.create_index(
        "ix_aigc_segment_vector_document_id", "aigc_segment_vector", ["document_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_aigc_segment_vector_document_id", table_name="aigc_segment_vector")
    op.drop_index("ix_aigc_segment_vector_knowledge_id", table_name="aigc_segment_vector")
    op.drop_index("ix_aigc_segment_vector_segment_id", table_name="aigc_segment_vector")
    op.drop_index("ix_aigc_segment_vector_generation_id", table_name="aigc_segment_vector")
    op.drop_table("aigc_segment_vector")

    op.drop_index("ix_aigc_index_generation_status", table_name="aigc_index_generation")
    op.drop_index("ix_aigc_index_generation_document_id", table_name="aigc_index_generation")
    op.drop_index("ix_aigc_index_generation_knowledge_id", table_name="aigc_index_generation")
    op.drop_index(
        "ix_aigc_index_generation_organization_id", table_name="aigc_index_generation",
    )
    op.drop_table("aigc_index_generation")

    op.drop_index("ix_aigc_job_available_at", table_name="aigc_job")
    op.drop_index("ix_aigc_job_status", table_name="aigc_job")
    op.drop_index("ix_aigc_job_kind", table_name="aigc_job")
    op.drop_index("ix_aigc_job_organization_id", table_name="aigc_job")
    op.drop_table("aigc_job")

    with op.batch_alter_table("aigc_docs") as batch:
        batch.drop_column("active_generation_id")
