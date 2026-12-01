"""Observability dimensions and billing snapshots for model calls

Revision ID: 0011_observability
Revises: 0010_agent_api_key
Create Date: 2026-12-01

Adds the report dimensions (catalog model id/name, call type, scene) and the prices in
force at call time plus the computed amount. The snapshot stays truthful after a model is
renamed, repriced or deleted. Existing rows are normalized from the temporary
``COMPLETED``/``FAILED`` status spellings to ``SUCCESS``/``ERROR``.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_observability"
down_revision: str | Sequence[str] | None = "0010_agent_api_key"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (
    ("model_id", sa.String(50), True, None),
    ("model_name", sa.String(100), True, None),
    ("call_type", sa.String(20), False, sa.text("'CHAT'")),
    ("scene", sa.String(50), False, sa.text("'AGENT_CHAT'")),
    ("billing_type", sa.String(20), True, None),
    ("input_price", sa.Numeric(10, 6), True, None),
    ("output_price", sa.Numeric(10, 6), True, None),
    ("times_price", sa.Numeric(10, 6), True, None),
    ("amount", sa.Numeric(16, 6), True, None),
)


def upgrade() -> None:
    with op.batch_alter_table("aigc_model_call") as batch:
        for name, type_, nullable, server_default in COLUMNS:
            batch.add_column(sa.Column(
                name, type_, nullable=nullable, server_default=server_default,
            ))
    op.create_index(
        "ix_aigc_model_call_model_id", "aigc_model_call", ["model_id"],
    )
    op.execute(
        "UPDATE aigc_model_call SET status = 'SUCCESS' WHERE status = 'COMPLETED'",
    )
    op.execute(
        "UPDATE aigc_model_call SET status = 'ERROR' WHERE status = 'FAILED'",
    )


def downgrade() -> None:
    op.drop_index("ix_aigc_model_call_model_id", table_name="aigc_model_call")
    with op.batch_alter_table("aigc_model_call") as batch:
        for name, _, _, _ in reversed(COLUMNS):
            batch.drop_column(name)
