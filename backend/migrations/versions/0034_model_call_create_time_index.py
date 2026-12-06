"""Index ``aigc_model_call(create_time)`` for observability range queries (CD-07)

Revision ID: 0034_model_call_create_time
Revises: 0033_tenant_lifecycle
Create Date: 2026-12-06

The observability overview (``app/observability/service.py``) filters model calls by
``create_time >= :first`` and orders by ``create_time DESC, id DESC``. The only index on the
table was the ``(organization_id, id)`` composite added in 0033, whose leading column is not
the filtered one. This migration adds a plain B-tree on ``create_time`` so the range filter
and the sort can use an index.

The overview loads every row in the window into Python (no LIMIT) and aggregates there, so on
PostgreSQL's parallel seq scan the index is not guaranteed to beat a sequential scan for wide,
full-window fetches; it chiefly serves ordered/narrow-slice access and the sort tie-break.

Additive only: downgrade drops exactly the index this revision created.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0034_model_call_create_time"
down_revision: str | Sequence[str] | None = "0033_tenant_lifecycle"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_aigc_model_call_create_time"


def upgrade() -> None:
    op.create_index(_INDEX, "aigc_model_call", ["create_time"])


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="aigc_model_call")
