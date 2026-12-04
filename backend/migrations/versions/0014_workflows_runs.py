"""Workflows, workflow templates and durable run state

Revision ID: 0014_workflows_runs
Revises: 0013_apps_prompts
Create Date: 2026-12-03

Creates the versioned workflow/template tables, extends ``aigc_run`` with the workflow and
checkpoint columns (all nullable so historical chat runs stay valid), adds the
``aigc_run_checkpoint_ref`` projection, and installs the LangGraph Postgres saver DDL.

The saver tables are PostgreSQL-only: the pinned ``langgraph-checkpoint-postgres`` schema
uses JSONB/BYTEA and its ``setup()`` migration is deliberately *not* run at application
startup. Seeding ``checkpoint_migrations`` through the pinned version makes a later
``setup()`` call a no-op instead of mutating a production schema outside Alembic.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014_workflows_runs"
down_revision: str | Sequence[str] | None = "0013_apps_prompts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Pinned to langgraph-checkpoint-postgres==3.2.1. Bump only together with the dependency
# and a matching follow-up migration.
SAVER_MIGRATION_VERSION = 9

_SAVER_TABLES = ("checkpoint_writes", "checkpoint_blobs", "checkpoints", "checkpoint_migrations")


def _is_postgres() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        "aigc_workflow",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("visibility", sa.String(20), nullable=False),
        sa.Column("current_revision_id", sa.String(50), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_workflow_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_workflow_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_workflow_owner_id_fkey",
        ),
    )
    op.create_index("ix_aigc_workflow_organization_id", "aigc_workflow", ["organization_id"])
    op.create_index("ix_aigc_workflow_owner_id", "aigc_workflow", ["owner_id"])
    op.create_index("ix_aigc_workflow_department_id", "aigc_workflow", ["department_id"])
    op.create_index("ix_aigc_workflow_visibility", "aigc_workflow", ["visibility"])

    op.create_table(
        "aigc_workflow_revision",
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("workflow_id", sa.String(50), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("definition_json", sa.Text(), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_workflow_revision_pkey"),
        sa.UniqueConstraint(
            "workflow_id", "revision_no",
            name="aigc_workflow_revision_workflow_id_revision_no_key",
        ),
        sa.ForeignKeyConstraint(
            ["workflow_id"], ["aigc_workflow.id"], ondelete="CASCADE",
            name="aigc_workflow_revision_workflow_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_workflow_revision_workflow_id", "aigc_workflow_revision", ["workflow_id"],
    )

    op.create_table(
        "aigc_workflow_template",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("category", sa.String(100), nullable=True),
        sa.Column("visibility", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("current_revision_id", sa.String(50), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_workflow_template_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_workflow_template_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_workflow_template_owner_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_workflow_template_organization_id", "aigc_workflow_template",
        ["organization_id"],
    )
    op.create_index(
        "ix_aigc_workflow_template_owner_id", "aigc_workflow_template", ["owner_id"],
    )
    op.create_index(
        "ix_aigc_workflow_template_department_id", "aigc_workflow_template",
        ["department_id"],
    )
    op.create_index(
        "ix_aigc_workflow_template_visibility", "aigc_workflow_template", ["visibility"],
    )

    op.create_table(
        "aigc_workflow_template_revision",
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("template_id", sa.String(50), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("definition_json", sa.Text(), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_workflow_template_revision_pkey"),
        sa.UniqueConstraint(
            "template_id", "revision_no",
            name="aigc_workflow_template_revision_template_id_revision_no_key",
        ),
        sa.ForeignKeyConstraint(
            ["template_id"], ["aigc_workflow_template.id"], ondelete="CASCADE",
            name="aigc_workflow_template_revision_template_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_workflow_template_revision_template_id",
        "aigc_workflow_template_revision", ["template_id"],
    )

    with op.batch_alter_table("aigc_run") as batch:
        # A durable workflow run is not necessarily wrapped in an Agent, so the chat-only
        # agent columns must accept NULL. Historical chat rows are unaffected.
        batch.alter_column("agent_id", existing_type=sa.String(50), nullable=True)
        batch.alter_column("agent_revision_id", existing_type=sa.String(50), nullable=True)
        batch.add_column(sa.Column("department_id", sa.String(50), nullable=True))
        batch.add_column(sa.Column("workflow_revision_id", sa.String(50), nullable=True))
        batch.add_column(sa.Column("parent_run_id", sa.String(50), nullable=True))
        batch.add_column(sa.Column("checkpoint_thread_id", sa.String(100), nullable=True))
        batch.add_column(sa.Column("resume_state", sa.Text(), nullable=True))
        batch.create_foreign_key(
            "aigc_run_workflow_revision_id_fkey", "aigc_workflow_revision",
            ["workflow_revision_id"], ["id"], ondelete="SET NULL",
        )
        batch.create_foreign_key(
            "aigc_run_parent_run_id_fkey", "aigc_run",
            ["parent_run_id"], ["id"], ondelete="SET NULL",
        )
        batch.create_index("ix_aigc_run_department_id", ["department_id"])
        batch.create_index("ix_aigc_run_workflow_revision_id", ["workflow_revision_id"])
        batch.create_index("ix_aigc_run_parent_run_id", ["parent_run_id"])

    op.create_table(
        "aigc_run_checkpoint_ref",
        sa.Column("run_id", sa.String(50), nullable=False),
        sa.Column("checkpoint_id", sa.String(100), nullable=False),
        sa.Column("namespace", sa.String(200), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("run_id", name="aigc_run_checkpoint_ref_pkey"),
        sa.ForeignKeyConstraint(
            ["run_id"], ["aigc_run.id"], ondelete="CASCADE",
            name="aigc_run_checkpoint_ref_run_id_fkey",
        ),
    )

    if _is_postgres():
        _create_saver_tables()


def _create_saver_tables() -> None:
    op.create_table(
        "checkpoint_migrations",
        sa.Column("v", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("v", name="checkpoint_migrations_pkey"),
    )
    op.create_table(
        "checkpoints",
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("checkpoint_ns", sa.Text(), nullable=False, server_default=""),
        sa.Column("checkpoint_id", sa.Text(), nullable=False),
        sa.Column("parent_checkpoint_id", sa.Text(), nullable=True),
        sa.Column("type", sa.Text(), nullable=True),
        sa.Column("checkpoint", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.PrimaryKeyConstraint(
            "thread_id", "checkpoint_ns", "checkpoint_id", name="checkpoints_pkey",
        ),
    )
    op.create_table(
        "checkpoint_blobs",
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("checkpoint_ns", sa.Text(), nullable=False, server_default=""),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("blob", sa.LargeBinary(), nullable=True),
        sa.PrimaryKeyConstraint(
            "thread_id", "checkpoint_ns", "channel", "version", name="checkpoint_blobs_pkey",
        ),
    )
    op.create_table(
        "checkpoint_writes",
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("checkpoint_ns", sa.Text(), nullable=False, server_default=""),
        sa.Column("checkpoint_id", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("idx", sa.Integer(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=True),
        sa.Column("blob", sa.LargeBinary(), nullable=False),
        sa.Column("task_path", sa.Text(), nullable=False, server_default=""),
        sa.PrimaryKeyConstraint(
            "thread_id", "checkpoint_ns", "checkpoint_id", "task_id", "idx",
            name="checkpoint_writes_pkey",
        ),
    )
    # Plain (non-CONCURRENTLY) indexes: Alembic runs inside a transaction. The saver's
    # ``setup()`` uses CREATE INDEX CONCURRENTLY IF NOT EXISTS, which becomes a no-op.
    op.create_index("checkpoints_thread_id_idx", "checkpoints", ["thread_id"])
    op.create_index("checkpoint_blobs_thread_id_idx", "checkpoint_blobs", ["thread_id"])
    op.create_index("checkpoint_writes_thread_id_idx", "checkpoint_writes", ["thread_id"])
    op.execute(
        "INSERT INTO checkpoint_migrations (v) VALUES "
        + ", ".join(f"({version})" for version in range(SAVER_MIGRATION_VERSION + 1))
    )


def downgrade() -> None:
    if _is_postgres():
        for table in _SAVER_TABLES:
            op.drop_table(table)

    op.drop_table("aigc_run_checkpoint_ref")

    with op.batch_alter_table("aigc_run") as batch:
        batch.drop_index("ix_aigc_run_parent_run_id")
        batch.drop_index("ix_aigc_run_workflow_revision_id")
        batch.drop_index("ix_aigc_run_department_id")
        batch.drop_constraint("aigc_run_parent_run_id_fkey", type_="foreignkey")
        batch.drop_constraint("aigc_run_workflow_revision_id_fkey", type_="foreignkey")
        batch.drop_column("resume_state")
        batch.drop_column("checkpoint_thread_id")
        batch.drop_column("parent_run_id")
        batch.drop_column("workflow_revision_id")
        batch.drop_column("department_id")

    op.drop_index(
        "ix_aigc_workflow_template_revision_template_id",
        table_name="aigc_workflow_template_revision",
    )
    op.drop_table("aigc_workflow_template_revision")

    op.drop_index(
        "ix_aigc_workflow_template_visibility", table_name="aigc_workflow_template",
    )
    op.drop_index(
        "ix_aigc_workflow_template_department_id", table_name="aigc_workflow_template",
    )
    op.drop_index(
        "ix_aigc_workflow_template_owner_id", table_name="aigc_workflow_template",
    )
    op.drop_index(
        "ix_aigc_workflow_template_organization_id", table_name="aigc_workflow_template",
    )
    op.drop_table("aigc_workflow_template")

    op.drop_index(
        "ix_aigc_workflow_revision_workflow_id", table_name="aigc_workflow_revision",
    )
    op.drop_table("aigc_workflow_revision")

    op.drop_index("ix_aigc_workflow_visibility", table_name="aigc_workflow")
    op.drop_index("ix_aigc_workflow_department_id", table_name="aigc_workflow")
    op.drop_index("ix_aigc_workflow_owner_id", table_name="aigc_workflow")
    op.drop_index("ix_aigc_workflow_organization_id", table_name="aigc_workflow")
    op.drop_table("aigc_workflow")
