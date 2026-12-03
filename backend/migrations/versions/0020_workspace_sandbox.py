"""Workspace file tree and sandbox execution records (M6 WS7)

Revision ID: 0020_workspace_sandbox
Revises: 0019_analysis_semantics
Create Date: 2026-12-03

Adds the M6 WS7 storage surface (three new tables, all empty on upgrade):

* ``aigc_workspace`` — a named workspace bound to one conversation. It carries the same
  organization/owner/department scope as its conversation and is unique per conversation+name.
* ``aigc_workspace_file`` — a *logical* path in a workspace that points at an existing
  ``aigc_oss`` object (``oss_id``). The object key / server path is never stored or exposed
  here; the row is a child of the workspace and inherits its authorization scope, so it carries
  no organization/owner/department columns of its own. Unique per (workspace_id, path).
* ``aigc_sandbox_execution`` — one restricted, container-isolated script run against a
  workspace. ``image_profile`` selects an image from a server-side allowlist (callers never
  pass an arbitrary image or command); container logs live in a private ``aigc_oss`` object and
  only ``logs_file_id``/``logs_sha256``/``logs_truncated`` are recorded.

Every owner-scoped table carries ``department_id`` (NULL means owner/self scope only).
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020_workspace_sandbox"
down_revision: str | Sequence[str] | None = "0019_analysis_semantics"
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
        "aigc_workspace",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("conversation_id", sa.String(50), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_workspace_pkey"),
        sa.UniqueConstraint(
            "conversation_id", "name",
            name="aigc_workspace_conversation_id_name_key",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_workspace_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"],
            name="aigc_workspace_owner_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["aigc_conversation.id"], ondelete="CASCADE",
            name="aigc_workspace_conversation_id_fkey",
        ),
    )
    for column in (
        "organization_id", "owner_id", "department_id", "conversation_id", "status",
    ):
        op.create_index(f"ix_aigc_workspace_{column}", "aigc_workspace", [column])

    op.create_table(
        "aigc_workspace_file",
        sa.Column("workspace_id", sa.String(50), nullable=False),
        sa.Column("oss_id", sa.String(50), nullable=False),
        sa.Column("path", sa.String(1024), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("media_type", sa.String(255), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("run_id", sa.String(50), nullable=True),
        sa.Column("created_by", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_workspace_file_pkey"),
        sa.UniqueConstraint(
            "workspace_id", "path",
            name="aigc_workspace_file_workspace_id_path_key",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["aigc_workspace.id"], ondelete="CASCADE",
            name="aigc_workspace_file_workspace_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["oss_id"], ["aigc_oss.id"],
            name="aigc_workspace_file_oss_id_fkey",
        ),
    )
    for column in ("workspace_id", "oss_id", "run_id"):
        op.create_index(
            f"ix_aigc_workspace_file_{column}", "aigc_workspace_file", [column],
        )

    op.create_table(
        "aigc_sandbox_execution",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("workspace_id", sa.String(50), nullable=False),
        sa.Column("run_id", sa.String(50), nullable=True),
        sa.Column("job_id", sa.String(50), nullable=True),
        sa.Column("image_profile", sa.String(200), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("resource_limits_json", sa.Text(), nullable=False),
        sa.Column("exit_code", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(100), nullable=True),
        sa.Column("logs_file_id", sa.String(50), nullable=True),
        sa.Column("logs_sha256", sa.String(64), nullable=True),
        sa.Column("logs_truncated", sa.Boolean(), nullable=False),
        sa.Column("start_time", sa.BigInteger(), nullable=True),
        sa.Column("finish_time", sa.BigInteger(), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_sandbox_execution_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_sandbox_execution_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"],
            name="aigc_sandbox_execution_owner_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["aigc_workspace.id"], ondelete="CASCADE",
            name="aigc_sandbox_execution_workspace_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["logs_file_id"], ["aigc_oss.id"], ondelete="SET NULL",
            name="aigc_sandbox_execution_logs_file_id_fkey",
        ),
    )
    for column in (
        "organization_id", "owner_id", "department_id", "workspace_id", "run_id",
        "job_id", "status",
    ):
        op.create_index(
            f"ix_aigc_sandbox_execution_{column}", "aigc_sandbox_execution", [column],
        )


def downgrade() -> None:
    for column in (
        "organization_id", "owner_id", "department_id", "workspace_id", "run_id",
        "job_id", "status",
    ):
        op.drop_index(
            f"ix_aigc_sandbox_execution_{column}", table_name="aigc_sandbox_execution",
        )
    op.drop_table("aigc_sandbox_execution")

    for column in ("workspace_id", "oss_id", "run_id"):
        op.drop_index(
            f"ix_aigc_workspace_file_{column}", table_name="aigc_workspace_file",
        )
    op.drop_table("aigc_workspace_file")

    for column in (
        "organization_id", "owner_id", "department_id", "conversation_id", "status",
    ):
        op.drop_index(f"ix_aigc_workspace_{column}", table_name="aigc_workspace")
    op.drop_table("aigc_workspace")
