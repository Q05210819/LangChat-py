"""Media tasks for image, OCR and video generation (M6 WS4)

Revision ID: 0021_media_tasks
Revises: 0020_workspace_sandbox
Create Date: 2026-12-03

Adds ``aigc_media_task`` (empty on upgrade), one durable row per media generation request.
It carries owner/department scope for resource-level authorization, a bounded request
snapshot, a redacted prompt hash, a single terminal status and (on success) a ``result_file_id``
pointing at an ``aigc_oss`` object. Failures never set ``result_file_id``.

Owner-scoped, so ``department_id`` is present (NULL means owner/self scope only).
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021_media_tasks"
down_revision: str | Sequence[str] | None = "0020_workspace_sandbox"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "aigc_media_task",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("run_id", sa.String(50), nullable=True),
        sa.Column("job_id", sa.String(50), nullable=True),
        sa.Column("provider", sa.String(100), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("request_snapshot", sa.Text(), nullable=False),
        sa.Column("redacted_prompt_hash", sa.String(64), nullable=True),
        sa.Column("result_file_id", sa.String(50), nullable=True),
        sa.Column("error_code", sa.String(100), nullable=True),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.Column("finished_at", sa.BigInteger(), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_media_task_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_media_task_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"],
            name="aigc_media_task_owner_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["result_file_id"], ["aigc_oss.id"], ondelete="SET NULL",
            name="aigc_media_task_result_file_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_media_task_owner_status", "aigc_media_task", ["owner_id", "status"],
    )
    op.create_index("ix_aigc_media_task_job_id", "aigc_media_task", ["job_id"])


def downgrade() -> None:
    op.drop_index("ix_aigc_media_task_job_id", table_name="aigc_media_task")
    op.drop_index("ix_aigc_media_task_owner_status", table_name="aigc_media_task")
    op.drop_table("aigc_media_task")
