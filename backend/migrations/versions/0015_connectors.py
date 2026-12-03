"""OpenAPI connectors, custom tools, A2A peers and versioned skill actions

Revision ID: 0015_connectors
Revises: 0014_workflows_runs
Create Date: 2026-12-03

Adds the M3 extension surface: user-registered OpenAPI connectors with an explicit
per-operation allowlist, HTTP custom tools with credential *references* (never header
values), A2A peers with an allowed-skill list, and a nullable ``actions_json`` snapshot on
``aigc_skill_version``. Old skill versions read as ``[]``; the column stays nullable so the
upgrade does not rewrite existing rows.

No secret material is stored in these tables: ``credential_id`` columns reference the
encrypted ``credentials`` rows managed by ``CredentialService``.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_connectors"
down_revision: str | Sequence[str] | None = "0014_workflows_runs"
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
        "aigc_openapi_connector",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("base_url", sa.String(2000), nullable=False),
        sa.Column("spec_json", sa.Text(), nullable=False),
        sa.Column("spec_hash", sa.String(64), nullable=False),
        sa.Column("credential_id", sa.String(50), nullable=True),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_openapi_connector_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_openapi_connector_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_openapi_connector_owner_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"], ["credentials.id"], ondelete="SET NULL",
            name="aigc_openapi_connector_credential_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_openapi_connector_organization_id",
        "aigc_openapi_connector", ["organization_id"],
    )
    op.create_index(
        "ix_aigc_openapi_connector_owner_id", "aigc_openapi_connector", ["owner_id"],
    )
    op.create_index(
        "ix_aigc_openapi_connector_department_id",
        "aigc_openapi_connector", ["department_id"],
    )

    op.create_table(
        "aigc_openapi_operation",
        sa.Column("connector_id", sa.String(50), nullable=False),
        sa.Column("operation_key", sa.String(500), nullable=False),
        sa.Column("operation_id", sa.String(500), nullable=True),
        sa.Column("http_method", sa.String(10), nullable=False),
        sa.Column("path", sa.String(2000), nullable=False),
        sa.Column("tool_name", sa.String(64), nullable=False),
        sa.Column("schema_hash", sa.String(64), nullable=False),
        sa.Column("input_schema_json", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("side_effect_class", sa.String(10), nullable=False),
        sa.Column("approval_required", sa.Boolean(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_openapi_operation_pkey"),
        sa.UniqueConstraint(
            "connector_id", "operation_key",
            name="aigc_openapi_operation_connector_id_operation_key_key",
        ),
        sa.UniqueConstraint(
            "connector_id", "tool_name",
            name="aigc_openapi_operation_connector_id_tool_name_key",
        ),
        sa.ForeignKeyConstraint(
            ["connector_id"], ["aigc_openapi_connector.id"], ondelete="CASCADE",
            name="aigc_openapi_operation_connector_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_openapi_operation_connector_id",
        "aigc_openapi_operation", ["connector_id"],
    )

    op.create_table(
        "aigc_custom_tool",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("http_method", sa.String(10), nullable=False),
        sa.Column("url_template", sa.String(2000), nullable=False),
        sa.Column("parameters_json", sa.Text(), nullable=False),
        sa.Column("header_credential_refs_json", sa.Text(), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("approval_required", sa.Boolean(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_custom_tool_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_custom_tool_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_custom_tool_owner_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_custom_tool_organization_id", "aigc_custom_tool", ["organization_id"],
    )
    op.create_index("ix_aigc_custom_tool_owner_id", "aigc_custom_tool", ["owner_id"])
    op.create_index(
        "ix_aigc_custom_tool_department_id", "aigc_custom_tool", ["department_id"],
    )

    op.create_table(
        "aigc_a2a_peer",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("owner_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("card_url", sa.String(2000), nullable=False),
        sa.Column("card_hash", sa.String(64), nullable=False),
        sa.Column("protocol_version", sa.String(20), nullable=False),
        sa.Column("interface_url", sa.String(2000), nullable=False),
        sa.Column("credential_id", sa.String(50), nullable=True),
        sa.Column("allowed_skills_json", sa.Text(), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_a2a_peer_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_a2a_peer_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name="aigc_a2a_peer_owner_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"], ["credentials.id"], ondelete="SET NULL",
            name="aigc_a2a_peer_credential_id_fkey",
        ),
    )
    op.create_index("ix_aigc_a2a_peer_organization_id", "aigc_a2a_peer", ["organization_id"])
    op.create_index("ix_aigc_a2a_peer_owner_id", "aigc_a2a_peer", ["owner_id"])
    op.create_index("ix_aigc_a2a_peer_department_id", "aigc_a2a_peer", ["department_id"])

    with op.batch_alter_table("aigc_skill_version") as batch:
        batch.add_column(sa.Column("actions_json", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("aigc_skill_version") as batch:
        batch.drop_column("actions_json")

    op.drop_index("ix_aigc_a2a_peer_department_id", table_name="aigc_a2a_peer")
    op.drop_index("ix_aigc_a2a_peer_owner_id", table_name="aigc_a2a_peer")
    op.drop_index("ix_aigc_a2a_peer_organization_id", table_name="aigc_a2a_peer")
    op.drop_table("aigc_a2a_peer")

    op.drop_index("ix_aigc_custom_tool_department_id", table_name="aigc_custom_tool")
    op.drop_index("ix_aigc_custom_tool_owner_id", table_name="aigc_custom_tool")
    op.drop_index("ix_aigc_custom_tool_organization_id", table_name="aigc_custom_tool")
    op.drop_table("aigc_custom_tool")

    op.drop_index(
        "ix_aigc_openapi_operation_connector_id", table_name="aigc_openapi_operation",
    )
    op.drop_table("aigc_openapi_operation")

    op.drop_index(
        "ix_aigc_openapi_connector_department_id", table_name="aigc_openapi_connector",
    )
    op.drop_index(
        "ix_aigc_openapi_connector_owner_id", table_name="aigc_openapi_connector",
    )
    op.drop_index(
        "ix_aigc_openapi_connector_organization_id", table_name="aigc_openapi_connector",
    )
    op.drop_table("aigc_openapi_connector")
