"""Knowledge parser fingerprints, retrieval config and keyword search mirror

Revision ID: 0016_knowledge_retrieval
Revises: 0015_connectors
Create Date: 2026-12-03

Adds the M4 WS5 storage surface:

* ``aigc_knowledge.retrieval_config_json`` — optional VECTOR_ONLY/HYBRID profile,
  topK/rrfK and reranker mode. NULL keeps the phase-1 vector-only behaviour.
* ``aigc_docs.parser_fingerprint`` / ``last_parsed_fingerprint`` — desired vs. applied
  parser+OCR fingerprint so reconciliation can find dirty documents.
* ``aigc_segment_search`` — revision-consistent keyword mirror. PostgreSQL gets a GIN
  index over ``to_tsvector('simple', search_text)``; SQLite integration tests use the
  deterministic lexical adapter in ``app.knowledge.hybrid`` instead (this is *not* a
  PostgreSQL full-text measurement).

Existing rows are untouched: the new columns are nullable and the new table starts empty.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_knowledge_retrieval"
down_revision: str | Sequence[str] | None = "0015_connectors"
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
    with op.batch_alter_table("aigc_knowledge") as batch:
        batch.add_column(sa.Column("retrieval_config_json", sa.Text(), nullable=True))
    with op.batch_alter_table("aigc_docs") as batch:
        batch.add_column(sa.Column("parser_fingerprint", sa.String(200), nullable=True))
        batch.add_column(sa.Column("last_parsed_fingerprint", sa.String(200), nullable=True))

    op.create_table(
        "aigc_segment_search",
        sa.Column("segment_id", sa.String(50), nullable=False),
        sa.Column("knowledge_id", sa.String(50), nullable=False),
        sa.Column("document_id", sa.String(50), nullable=False),
        sa.Column("content_revision", sa.Integer(), nullable=False),
        sa.Column("search_text", sa.Text(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_segment_search_pkey"),
        sa.UniqueConstraint("segment_id", name="aigc_segment_search_segment_id_key"),
        sa.ForeignKeyConstraint(
            ["segment_id"], ["aigc_segment.id"], ondelete="CASCADE",
            name="aigc_segment_search_segment_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_id"], ["aigc_knowledge.id"], ondelete="CASCADE",
            name="aigc_segment_search_knowledge_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"], ["aigc_docs.id"], ondelete="CASCADE",
            name="aigc_segment_search_document_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_segment_search_segment_id", "aigc_segment_search", ["segment_id"],
    )
    op.create_index(
        "ix_aigc_segment_search_knowledge_id", "aigc_segment_search", ["knowledge_id"],
    )
    op.create_index(
        "ix_aigc_segment_search_document_id", "aigc_segment_search", ["document_id"],
    )

    # PostgreSQL full-text index. SQLite has no tsvector; its integration tests exercise
    # the lexical adapter over the same table and never claim a PostgreSQL measurement.
    if op.get_context().dialect.name == "postgresql":
        op.execute(
            "CREATE INDEX ix_aigc_segment_search_tsv ON aigc_segment_search "
            "USING GIN (to_tsvector('simple', search_text))"
        )


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_aigc_segment_search_tsv")
    op.drop_index(
        "ix_aigc_segment_search_document_id", table_name="aigc_segment_search",
    )
    op.drop_index(
        "ix_aigc_segment_search_knowledge_id", table_name="aigc_segment_search",
    )
    op.drop_index(
        "ix_aigc_segment_search_segment_id", table_name="aigc_segment_search",
    )
    op.drop_table("aigc_segment_search")

    with op.batch_alter_table("aigc_docs") as batch:
        batch.drop_column("last_parsed_fingerprint")
        batch.drop_column("parser_fingerprint")
    with op.batch_alter_table("aigc_knowledge") as batch:
        batch.drop_column("retrieval_config_json")
