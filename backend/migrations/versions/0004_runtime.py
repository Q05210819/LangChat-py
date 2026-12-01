"""conversations, messages, runs, run events and model calls

Revision ID: 0004_runtime
Revises: 0003_models_agents
Create Date: 2026-12-01

Explicit DDL mirroring app/runtime/entities.py and app/observability/entities.py.
The partial unique index ``uq_aigc_run_active_conversation`` is the cross-process
conversation lock: at most one QUEUED/RUNNING run per conversation.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_runtime"
down_revision: str | Sequence[str] | None = "0003_models_agents"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTIVE = "status IN ('QUEUED', 'RUNNING')"


def upgrade() -> None:
    op.create_table(
        "aigc_conversation",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("agent_id", sa.String(50), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("share_id", sa.String(50), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_conversation_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_conversation_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_conversation_owner_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"], ["aigc_agent.id"], ondelete="CASCADE",
            name="aigc_conversation_agent_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_conversation_organization_id", "aigc_conversation", ["organization_id"],
    )
    op.create_index("ix_aigc_conversation_owner_id", "aigc_conversation", ["owner_id"])
    op.create_index("ix_aigc_conversation_agent_id", "aigc_conversation", ["agent_id"])
    op.create_index("ix_aigc_conversation_share_id", "aigc_conversation", ["share_id"])

    op.create_table(
        "aigc_message",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("conversation_id", sa.String(50), nullable=True),
        sa.Column("agent_id", sa.String(50), nullable=True),
        sa.Column("user_id", sa.String(50), nullable=False),
        sa.Column("chat_id", sa.String(50), nullable=True),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("model", sa.String(200), nullable=True),
        sa.Column("input_token", sa.Integer(), nullable=True),
        sa.Column("output_token", sa.Integer(), nullable=True),
        sa.Column("duration", sa.BigInteger(), nullable=True),
        sa.Column("finish_reason", sa.String(50), nullable=True),
        sa.Column("likes", sa.Integer(), nullable=False),
        sa.Column("trace_info", sa.Text(), nullable=True),
        sa.Column("attachments", sa.Text(), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_message_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_message_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["aigc_conversation.id"], ondelete="CASCADE",
            name="aigc_message_conversation_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"], ["aigc_agent.id"], ondelete="CASCADE",
            name="aigc_message_agent_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="aigc_message_user_id_fkey",
        ),
    )
    op.create_index("ix_aigc_message_organization_id", "aigc_message", ["organization_id"])
    op.create_index("ix_aigc_message_conversation_id", "aigc_message", ["conversation_id"])
    op.create_index("ix_aigc_message_agent_id", "aigc_message", ["agent_id"])
    op.create_index("ix_aigc_message_user_id", "aigc_message", ["user_id"])
    op.create_index("ix_aigc_message_chat_id", "aigc_message", ["chat_id"])

    op.create_table(
        "aigc_run",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("principal_id", sa.String(50), nullable=False),
        sa.Column("agent_id", sa.String(50), nullable=False),
        sa.Column("agent_revision_id", sa.String(50), nullable=False),
        sa.Column("conversation_id", sa.String(50), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("model", sa.String(200), nullable=True),
        sa.Column("error_code", sa.String(100), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("deadline_at", sa.BigInteger(), nullable=True),
        sa.Column("started_at", sa.BigInteger(), nullable=True),
        sa.Column("finished_at", sa.BigInteger(), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_run_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name="aigc_run_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["principal_id"], ["users.id"], name="aigc_run_principal_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"], ["aigc_agent.id"], ondelete="CASCADE",
            name="aigc_run_agent_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["agent_revision_id"], ["aigc_agent_revision.id"], ondelete="CASCADE",
            name="aigc_run_agent_revision_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["aigc_conversation.id"], ondelete="CASCADE",
            name="aigc_run_conversation_id_fkey",
        ),
    )
    op.create_index("ix_aigc_run_organization_id", "aigc_run", ["organization_id"])
    op.create_index("ix_aigc_run_principal_id", "aigc_run", ["principal_id"])
    op.create_index("ix_aigc_run_agent_id", "aigc_run", ["agent_id"])
    op.create_index("ix_aigc_run_agent_revision_id", "aigc_run", ["agent_revision_id"])
    op.create_index("ix_aigc_run_conversation_id", "aigc_run", ["conversation_id"])
    op.create_index("ix_aigc_run_status", "aigc_run", ["status"])
    op.create_index(
        "uq_aigc_run_active_conversation", "aigc_run", ["conversation_id"],
        unique=True, sqlite_where=sa.text(ACTIVE), postgresql_where=sa.text(ACTIVE),
    )

    op.create_table(
        "aigc_run_event",
        sa.Column("run_id", sa.String(50), nullable=False),
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("principal_id", sa.String(50), nullable=False),
        sa.Column("agent_id", sa.String(50), nullable=True),
        sa.Column("conversation_id", sa.String(50), nullable=True),
        sa.Column("chat_id", sa.String(50), nullable=True),
        sa.Column("message_id", sa.String(50), nullable=True),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(50), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_run_event_pkey"),
        sa.UniqueConstraint(
            "run_id", "seq", name="aigc_run_event_run_id_seq_key",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["aigc_run.id"], ondelete="CASCADE",
            name="aigc_run_event_run_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_run_event_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["principal_id"], ["users.id"], name="aigc_run_event_principal_id_fkey",
        ),
    )
    op.create_index("ix_aigc_run_event_run_id", "aigc_run_event", ["run_id"])
    op.create_index(
        "ix_aigc_run_event_organization_id", "aigc_run_event", ["organization_id"],
    )
    op.create_index("ix_aigc_run_event_principal_id", "aigc_run_event", ["principal_id"])
    op.create_index("ix_aigc_run_event_agent_id", "aigc_run_event", ["agent_id"])
    op.create_index(
        "ix_aigc_run_event_conversation_id", "aigc_run_event", ["conversation_id"],
    )
    op.create_index("ix_aigc_run_event_chat_id", "aigc_run_event", ["chat_id"])

    op.create_table(
        "aigc_model_call",
        sa.Column("run_id", sa.String(50), nullable=False),
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("provider", sa.String(50), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("error_code", sa.String(100), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_model_call_pkey"),
        sa.ForeignKeyConstraint(
            ["run_id"], ["aigc_run.id"], ondelete="CASCADE",
            name="aigc_model_call_run_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_model_call_organization_id_fkey",
        ),
    )
    op.create_index("ix_aigc_model_call_run_id", "aigc_model_call", ["run_id"])
    op.create_index(
        "ix_aigc_model_call_organization_id", "aigc_model_call", ["organization_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_aigc_model_call_organization_id", table_name="aigc_model_call")
    op.drop_index("ix_aigc_model_call_run_id", table_name="aigc_model_call")
    op.drop_table("aigc_model_call")

    op.drop_index("ix_aigc_run_event_chat_id", table_name="aigc_run_event")
    op.drop_index("ix_aigc_run_event_conversation_id", table_name="aigc_run_event")
    op.drop_index("ix_aigc_run_event_agent_id", table_name="aigc_run_event")
    op.drop_index("ix_aigc_run_event_principal_id", table_name="aigc_run_event")
    op.drop_index("ix_aigc_run_event_organization_id", table_name="aigc_run_event")
    op.drop_index("ix_aigc_run_event_run_id", table_name="aigc_run_event")
    op.drop_table("aigc_run_event")

    op.drop_index("uq_aigc_run_active_conversation", table_name="aigc_run")
    op.drop_index("ix_aigc_run_status", table_name="aigc_run")
    op.drop_index("ix_aigc_run_conversation_id", table_name="aigc_run")
    op.drop_index("ix_aigc_run_agent_revision_id", table_name="aigc_run")
    op.drop_index("ix_aigc_run_agent_id", table_name="aigc_run")
    op.drop_index("ix_aigc_run_principal_id", table_name="aigc_run")
    op.drop_index("ix_aigc_run_organization_id", table_name="aigc_run")
    op.drop_table("aigc_run")

    op.drop_index("ix_aigc_message_chat_id", table_name="aigc_message")
    op.drop_index("ix_aigc_message_user_id", table_name="aigc_message")
    op.drop_index("ix_aigc_message_agent_id", table_name="aigc_message")
    op.drop_index("ix_aigc_message_conversation_id", table_name="aigc_message")
    op.drop_index("ix_aigc_message_organization_id", table_name="aigc_message")
    op.drop_table("aigc_message")

    op.drop_index("ix_aigc_conversation_share_id", table_name="aigc_conversation")
    op.drop_index("ix_aigc_conversation_agent_id", table_name="aigc_conversation")
    op.drop_index("ix_aigc_conversation_owner_id", table_name="aigc_conversation")
    op.drop_index("ix_aigc_conversation_organization_id", table_name="aigc_conversation")
    op.drop_table("aigc_conversation")
