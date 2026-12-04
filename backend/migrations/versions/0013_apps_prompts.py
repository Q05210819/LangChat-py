"""App types for Agents and reusable prompt templates

Revision ID: 0013_apps_prompts
Revises: 0012_departments_scopes
Create Date: 2026-12-02

Adds ``aigc_agent.app_type`` (constrained to CHAT/WORKFLOW/AGENTIC, historical rows and
NULLs backfilled to CHAT) and ``workflow_revision_id``, plus the owner-scoped
``aigc_prompt_template`` and its append-only ``aigc_prompt_template_revision``.
Historical Agent revisions are not rewritten: a revision missing ``appType`` is read as
CHAT by the API. M1 only creates CHAT agents; WORKFLOW/AGENTIC creation and publishing are
rejected at the service layer until a published workflow revision exists (M2).
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_apps_prompts"
down_revision: str | Sequence[str] | None = "0012_departments_scopes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("aigc_agent") as batch:
        batch.add_column(sa.Column(
            "app_type", sa.String(20), nullable=False, server_default=sa.text("'CHAT'"),
        ))
        batch.add_column(sa.Column("workflow_revision_id", sa.String(50), nullable=True))
        batch.create_check_constraint(
            "aigc_agent_app_type_check",
            "app_type IN ('CHAT', 'WORKFLOW', 'AGENTIC')",
        )

    op.create_table(
        "aigc_prompt_template",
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
        sa.PrimaryKeyConstraint("id", name="aigc_prompt_template_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_prompt_template_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_prompt_template_owner_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_prompt_template_organization_id",
        "aigc_prompt_template", ["organization_id"],
    )
    op.create_index(
        "ix_aigc_prompt_template_owner_id", "aigc_prompt_template", ["owner_id"],
    )
    op.create_index(
        "ix_aigc_prompt_template_department_id",
        "aigc_prompt_template", ["department_id"],
    )
    op.create_index(
        "ix_aigc_prompt_template_visibility", "aigc_prompt_template", ["visibility"],
    )

    op.create_table(
        "aigc_prompt_template_revision",
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("template_id", sa.String(50), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("variables_json", sa.Text(), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_prompt_template_revision_pkey"),
        sa.UniqueConstraint(
            "template_id", "revision_no",
            name="aigc_prompt_template_revision_template_id_revision_no_key",
        ),
        sa.ForeignKeyConstraint(
            ["template_id"], ["aigc_prompt_template.id"], ondelete="CASCADE",
            name="aigc_prompt_template_revision_template_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_prompt_template_revision_template_id",
        "aigc_prompt_template_revision", ["template_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_aigc_prompt_template_revision_template_id",
        table_name="aigc_prompt_template_revision",
    )
    op.drop_table("aigc_prompt_template_revision")

    op.drop_index(
        "ix_aigc_prompt_template_visibility", table_name="aigc_prompt_template",
    )
    op.drop_index(
        "ix_aigc_prompt_template_department_id", table_name="aigc_prompt_template",
    )
    op.drop_index(
        "ix_aigc_prompt_template_owner_id", table_name="aigc_prompt_template",
    )
    op.drop_index(
        "ix_aigc_prompt_template_organization_id", table_name="aigc_prompt_template",
    )
    op.drop_table("aigc_prompt_template")

    with op.batch_alter_table("aigc_agent") as batch:
        batch.drop_constraint("aigc_agent_app_type_check", type_="check")
        batch.drop_column("workflow_revision_id")
        batch.drop_column("app_type")
