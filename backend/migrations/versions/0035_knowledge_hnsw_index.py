"""HNSW cosine index on existing pgvector collections (CD-08)

Revision ID: 0035_knowledge_hnsw_index
Revises: 0034_model_call_create_time
Create Date: 2026-12-06

Each knowledge index generation owns a system-named ``vector(N)`` collection
(``aigc_index_generation.collection``). Retrieval orders by ``embedding <=> query`` with no
ANN index, so it degrades to an exact scan over the whole collection. This migration adds an
HNSW ``vector_cosine_ops`` index to every collection that already exists.

The set of collections is data, not schema, so the work is done in a PL/pgSQL block that
walks ``aigc_index_generation``. That keeps the revision runnable both online and in
``--sql`` offline generation, and it skips identifiers that fail validation, dimensions the
HNSW index cannot hold (>2000) and collections whose table is already gone. SQLite has no
pgvector, so the whole revision is a no-op there. Because ``aigc_index_generation`` is
RLS-forced, the block sets ``app.tenant_bypass`` locally so the walk sees every tenant's
generations even when the migration role does not bypass RLS.

New collections created after this revision get the same index lazily from
``VectorStore._ensure_collection`` (guarded by ``LANGNEXA_KNOWLEDGE_VECTOR_HNSW_ENABLED``).
Downgrade drops exactly the indexes this revision could have created.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0035_knowledge_hnsw_index"
down_revision: str | Sequence[str] | None = "0034_model_call_create_time"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UPGRADE = """
DO $$
DECLARE
    rec RECORD;
BEGIN
    -- aigc_index_generation is RLS-forced; a migration role that does not BYPASSRLS would
    -- otherwise see zero rows and silently skip every collection. The setting is local to
    -- this statement's transaction.
    PERFORM set_config('app.tenant_bypass', 'on', true);
    FOR rec IN
        SELECT DISTINCT collection
        FROM aigc_index_generation
        WHERE collection IS NOT NULL AND collection <> ''
          AND dimension > 0 AND dimension <= 2000
    LOOP
        IF to_regclass(quote_ident(rec.collection)) IS NOT NULL THEN
            EXECUTE 'CREATE INDEX IF NOT EXISTS '
                || quote_ident(rec.collection || '_embedding_hnsw')
                || ' ON ' || quote_ident(rec.collection)
                || ' USING hnsw (embedding vector_cosine_ops)';
        END IF;
    END LOOP;
END
$$;
"""

_DOWNGRADE = """
DO $$
DECLARE
    rec RECORD;
BEGIN
    PERFORM set_config('app.tenant_bypass', 'on', true);
    FOR rec IN
        SELECT DISTINCT collection
        FROM aigc_index_generation
        WHERE collection IS NOT NULL AND collection <> ''
    LOOP
        IF to_regclass(quote_ident(rec.collection)) IS NOT NULL THEN
            EXECUTE 'DROP INDEX IF EXISTS '
                || quote_ident(rec.collection || '_embedding_hnsw');
        END IF;
    END LOOP;
END
$$;
"""


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == 'postgresql'


def upgrade() -> None:
    if not _is_postgresql():
        return
    op.execute(_UPGRADE)


def downgrade() -> None:
    if not _is_postgresql():
        return
    op.execute(_DOWNGRADE)
