"""model catalog, knowledge scope and agent revisions

Revision ID: 0003_models_agents
Revises: 0002_files
Create Date: 2026-12-01

Explicit DDL mirroring app/models/entities.py, app/knowledge/entities.py and
app/agents/entities.py. Model credentials live in the existing ``credentials`` table.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_models_agents"
down_revision: str | Sequence[str] | None = "0002_files"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "aigc_model",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("provider", sa.String(50), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("max_token", sa.Integer(), nullable=True),
        sa.Column("temperature", sa.Double(), nullable=True),
        sa.Column("top_p", sa.Double(), nullable=True),
        sa.Column("timeout", sa.Integer(), nullable=True),
        sa.Column("base_url", sa.String(500), nullable=True),
        sa.Column("endpoint", sa.String(500), nullable=True),
        sa.Column("config_json", sa.Text(), nullable=False),
        sa.Column("credential_id", sa.String(50), nullable=True),
        sa.Column("billing_type", sa.String(20), nullable=False),
        sa.Column("input_price", sa.Numeric(10, 6), nullable=False),
        sa.Column("output_price", sa.Numeric(10, 6), nullable=False),
        sa.Column("times_price", sa.Numeric(10, 6), nullable=False),
        sa.Column("context_window", sa.Integer(), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_model_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_model_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"], ["credentials.id"], ondelete="SET NULL",
            name="aigc_model_credential_id_fkey",
        ),
    )
    op.create_index("ix_aigc_model_organization_id", "aigc_model", ["organization_id"])

    op.create_table(
        "aigc_knowledge",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("visibility", sa.String(20), nullable=False),
        sa.Column("status", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_knowledge_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_knowledge_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_knowledge_owner_id_fkey",
        ),
    )
    op.create_index("ix_aigc_knowledge_organization_id", "aigc_knowledge", ["organization_id"])
    op.create_index("ix_aigc_knowledge_owner_id", "aigc_knowledge", ["owner_id"])

    op.create_table(
        "aigc_agent",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("agent_name", sa.String(255), nullable=False),
        sa.Column("description", sa.String(500), nullable=True),
        sa.Column("avatar", sa.String(500), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("visibility", sa.String(20), nullable=False),
        sa.Column("system_prompt", sa.Text(), nullable=False),
        sa.Column("reasoning_model_id", sa.String(50), nullable=True),
        sa.Column("knowledge_ids", sa.Text(), nullable=False),
        sa.Column("skill_ids", sa.Text(), nullable=False),
        sa.Column("mcp_ids", sa.Text(), nullable=False),
        sa.Column("model_config_json", sa.Text(), nullable=False),
        sa.Column("welcome_message", sa.Text(), nullable=True),
        sa.Column("default_suggestions", sa.Text(), nullable=True),
        sa.Column("enable_auto_suggestion", sa.Boolean(), nullable=False),
        sa.Column("tags", sa.Text(), nullable=True),
        sa.Column("meta_json", sa.Text(), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_agent_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name="aigc_agent_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_agent_owner_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["reasoning_model_id"], ["aigc_model.id"], ondelete="SET NULL",
            name="aigc_agent_reasoning_model_id_fkey",
        ),
    )
    op.create_index("ix_aigc_agent_organization_id", "aigc_agent", ["organization_id"])
    op.create_index("ix_aigc_agent_owner_id", "aigc_agent", ["owner_id"])
    op.create_index("ix_aigc_agent_visibility", "aigc_agent", ["visibility"])

    op.create_table(
        "aigc_agent_revision",
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("agent_id", sa.String(50), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("definition", sa.Text(), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_agent_revision_pkey"),
        sa.UniqueConstraint(
            "agent_id", "revision_no", name="aigc_agent_revision_agent_id_revision_no_key",
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"], ["aigc_agent.id"], ondelete="CASCADE",
            name="aigc_agent_revision_agent_id_fkey",
        ),
    )
    op.create_index("ix_aigc_agent_revision_agent_id", "aigc_agent_revision", ["agent_id"])


def downgrade() -> None:
    op.drop_index("ix_aigc_agent_revision_agent_id", table_name="aigc_agent_revision")
    op.drop_table("aigc_agent_revision")
    op.drop_index("ix_aigc_agent_visibility", table_name="aigc_agent")
    op.drop_index("ix_aigc_agent_owner_id", table_name="aigc_agent")
    op.drop_index("ix_aigc_agent_organization_id", table_name="aigc_agent")
    op.drop_table("aigc_agent")
    op.drop_index("ix_aigc_knowledge_owner_id", table_name="aigc_knowledge")
    op.drop_index("ix_aigc_knowledge_organization_id", table_name="aigc_knowledge")
    op.drop_table("aigc_knowledge")
    op.drop_index("ix_aigc_model_organization_id", table_name="aigc_model")
    op.drop_table("aigc_model")
