"""Departments, data scopes and department columns for existing owner resources

Revision ID: 0012_departments_scopes
Revises: 0011_observability
Create Date: 2026-12-02

Adds the department tree (``departments``/``user_departments``), per-subject/role data
scope grants and the business permission map. It only touches tables that already exist in
the phase-1 schema (Agent/Knowledge/Conversation/OSS/Datasource/MCP) and never references
future tables (Workspace/Media/Workflow/Connector/Semantic). ``users.dept_id`` stays the
compatibility projection of the primary membership; historical non-null values are mapped
to legacy departments and mirrored into ``user_departments`` before owner resources are
backfilled from the owner's primary department. Unmappable rows keep ``department_id``
NULL, which means owner/self only - never org-wide.
"""
from collections.abc import Sequence
import hashlib
import time

import sqlalchemy as sa
from alembic import op

revision: str = "0012_departments_scopes"
down_revision: str | Sequence[str] | None = "0011_observability"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Existing owner-scoped tables that gain a nullable department_id in this migration.
DEPARTMENT_TABLES = (
    "aigc_agent",
    "aigc_knowledge",
    "aigc_conversation",
    "aigc_oss",
    "aigc_mcp",
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def upgrade() -> None:
    op.create_table(
        "departments",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("code", sa.String(100), nullable=True),
        sa.Column("parent_id", sa.String(50), nullable=True),
        sa.Column("ancestor_path", sa.Text(), nullable=True),
        sa.Column("status", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="departments_pkey"),
        sa.UniqueConstraint(
            "organization_id", "code", name="departments_organization_id_code_key",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="departments_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["parent_id"], ["departments.id"], name="departments_parent_id_fkey",
        ),
    )
    op.create_index("ix_departments_organization_id", "departments", ["organization_id"])
    op.create_index("ix_departments_parent_id", "departments", ["parent_id"])

    op.create_table(
        "user_departments",
        sa.Column("user_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=False),
        sa.Column("is_primary", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "department_id", name="user_departments_pkey"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], ondelete="CASCADE",
            name="user_departments_user_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["department_id"], ["departments.id"], ondelete="CASCADE",
            name="user_departments_department_id_fkey",
        ),
    )
    op.create_index(
        "ix_user_departments_department_id", "user_departments", ["department_id"],
    )

    op.create_table(
        "aigc_data_scope_grant",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("subject_type", sa.String(20), nullable=False),
        sa.Column("subject_id", sa.String(50), nullable=False),
        sa.Column("resource_kind", sa.String(50), nullable=False),
        sa.Column("scope_type", sa.String(20), nullable=False),
        sa.Column("custom_scope_json", sa.Text(), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_data_scope_grant_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_data_scope_grant_organization_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_data_scope_grant_organization_id",
        "aigc_data_scope_grant", ["organization_id"],
    )
    op.create_index(
        "ix_aigc_data_scope_grant_subject_id",
        "aigc_data_scope_grant", ["subject_id"],
    )
    op.create_index(
        "ix_aigc_data_scope_grant_resource_kind",
        "aigc_data_scope_grant", ["resource_kind"],
    )

    op.create_table(
        "aigc_business_permission_map",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("provider_key", sa.String(50), nullable=False),
        sa.Column("local_permission", sa.String(100), nullable=False),
        sa.Column("resource_kind", sa.String(50), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("external_code", sa.String(100), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_business_permission_map_pkey"),
        sa.UniqueConstraint(
            "organization_id", "provider_key", "resource_kind", "action",
            name="aigc_business_permission_map_org_provider_resource_action_key",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_business_permission_map_organization_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_business_permission_map_organization_id",
        "aigc_business_permission_map", ["organization_id"],
    )

    # Historical users.dept_id becomes a legacy department plus a primary membership.
    _migrate_legacy_departments()

    for table in DEPARTMENT_TABLES:
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("department_id", sa.String(50), nullable=True))
        op.create_index(f"ix_{table}_department_id", table, ["department_id"])

    with op.batch_alter_table("aigc_datasource") as batch:
        batch.add_column(sa.Column("owner_id", sa.String(50), nullable=True))
        batch.add_column(sa.Column("department_id", sa.String(50), nullable=True))
        batch.create_foreign_key(
            "aigc_datasource_owner_id_fkey", "users", ["owner_id"], ["id"],
        )
    op.create_index("ix_aigc_datasource_owner_id", "aigc_datasource", ["owner_id"])
    op.create_index(
        "ix_aigc_datasource_department_id", "aigc_datasource", ["department_id"],
    )

    _backfill_owner_departments()


def _migrate_legacy_departments() -> None:
    if getattr(op.get_context(), "as_sql", False):
        return  # offline --sql mode has no rows to read
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT id, organization_id, dept_id FROM users WHERE dept_id IS NOT NULL",
    )).fetchall()
    created: dict[tuple[str, str], str] = {}
    now = _now_ms()
    for user_id, organization_id, dept_id in rows:
        key = (organization_id, dept_id)
        department_id = created.get(key)
        if department_id is None:
            department_id = "legacy_" + hashlib.sha1(
                f"{organization_id}:{dept_id}".encode(),
            ).hexdigest()[:20]
            created[key] = department_id
            bind.execute(sa.text(
                "INSERT INTO departments (id, organization_id, name, code, parent_id, "
                "ancestor_path, status, creator, updater, create_time, update_time) "
                "VALUES (:id, :org, :name, :code, NULL, NULL, 1, NULL, NULL, :t, :t)",
            ), {
                "id": department_id, "org": organization_id, "name": dept_id,
                "code": dept_id, "t": now,
            })
        bind.execute(sa.text(
            "INSERT INTO user_departments (user_id, department_id, is_primary) "
            "VALUES (:user_id, :department_id, :is_primary)",
        ), {"user_id": user_id, "department_id": department_id, "is_primary": True})


def _backfill_owner_departments() -> None:
    if getattr(op.get_context(), "as_sql", False):
        return  # offline --sql mode
    bind = op.get_bind()
    # Datasources lacked an owner: project creator first, then resolve the department.
    bind.execute(sa.text(
        "UPDATE aigc_datasource SET owner_id = creator "
        "WHERE owner_id IS NULL AND creator IS NOT NULL",
    ))
    for table in ("aigc_agent", "aigc_knowledge", "aigc_conversation", "aigc_oss",
                  "aigc_datasource"):
        bind.execute(sa.text(
            f"UPDATE {table} SET department_id = ("
            "  SELECT ud.department_id FROM user_departments ud"
            f"  WHERE ud.user_id = {table}.owner_id AND ud.is_primary = :primary"
            ") WHERE owner_id IS NOT NULL",
        ), {"primary": True})


def downgrade() -> None:
    op.drop_index("ix_aigc_datasource_department_id", table_name="aigc_datasource")
    op.drop_index("ix_aigc_datasource_owner_id", table_name="aigc_datasource")
    with op.batch_alter_table("aigc_datasource") as batch:
        batch.drop_constraint("aigc_datasource_owner_id_fkey", type_="foreignkey")
        batch.drop_column("department_id")
        batch.drop_column("owner_id")

    for table in reversed(DEPARTMENT_TABLES):
        op.drop_index(f"ix_{table}_department_id", table_name=table)
        with op.batch_alter_table(table) as batch:
            batch.drop_column("department_id")

    op.drop_index(
        "ix_aigc_business_permission_map_organization_id",
        table_name="aigc_business_permission_map",
    )
    op.drop_table("aigc_business_permission_map")

    op.drop_index(
        "ix_aigc_data_scope_grant_resource_kind",
        table_name="aigc_data_scope_grant",
    )
    op.drop_index(
        "ix_aigc_data_scope_grant_subject_id",
        table_name="aigc_data_scope_grant",
    )
    op.drop_index(
        "ix_aigc_data_scope_grant_organization_id",
        table_name="aigc_data_scope_grant",
    )
    op.drop_table("aigc_data_scope_grant")

    op.drop_index(
        "ix_user_departments_department_id", table_name="user_departments",
    )
    op.drop_table("user_departments")

    op.drop_index("ix_departments_parent_id", table_name="departments")
    op.drop_index("ix_departments_organization_id", table_name="departments")
    op.drop_table("departments")
