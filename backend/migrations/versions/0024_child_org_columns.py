"""Child-table organization columns (SaaS Wave 1-F-1)

Revision ID: 0024_child_org_columns
Revises: 0023_sessions_tenant_binding
Create Date: 2026-12-05

Every business child table that only reached its tenant through a parent row gets an
``organization_id`` column (nullable for now, FK ``organizations.id``) plus a composite
index ``(organization_id, <existing filter column>)``. Rows are not touched here:
revision 0025 backfills the values from each table's ownership chain and then makes the
column NOT NULL.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024_child_org_columns"
down_revision: str | Sequence[str] | None = "0023_sessions_tenant_binding"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, index name, indexed columns after organization_id)
CHILD_TABLES = (
    ("aigc_agent_revision", "ix_aigc_agent_revision_organization_id_agent_id", ("agent_id",)),
    ("aigc_datasource_scope_rule",
     "ix_aigc_datasource_scope_rule_organization_id_datasource_id", ("datasource_id",)),
    ("aigc_query_execution",
     "ix_aigc_query_execution_organization_id_query_review_id", ("query_review_id",)),
    ("aigc_semantic_model_revision",
     "ix_aigc_semantic_model_revision_org_semantic_model_id",
     ("semantic_model_id",)),
    ("user_roles", "ix_user_roles_organization_id_user_id", ("user_id",)),
    ("role_menus", "ix_role_menus_organization_id_role_id", ("role_id",)),
    ("user_departments", "ix_user_departments_organization_id_user_id", ("user_id",)),
    ("aigc_openapi_operation",
     "ix_aigc_openapi_operation_organization_id_connector_id", ("connector_id",)),
    ("aigc_cost_alert_event",
     "ix_aigc_cost_alert_event_organization_id_alert_id", ("alert_id",)),
    ("aigc_quota_reservation",
     "ix_aigc_quota_reservation_organization_id_quota_id", ("quota_id",)),
    ("aigc_segment_search",
     "ix_aigc_segment_search_organization_id_document_id", ("document_id",)),
    ("aigc_segment_vector",
     "ix_aigc_segment_vector_organization_id_generation_id", ("generation_id",)),
    ("aigc_prompt_template_revision",
     "ix_aigc_prompt_template_revision_organization_id_template_id", ("template_id",)),
    ("aigc_run_checkpoint_ref", "ix_aigc_run_checkpoint_ref_organization_id", ()),
    ("aigc_skill_version", "ix_aigc_skill_version_organization_id_skill_id", ("skill_id",)),
    ("aigc_workflow_revision",
     "ix_aigc_workflow_revision_organization_id_workflow_id", ("workflow_id",)),
    ("aigc_workflow_template_revision",
     "ix_aigc_workflow_template_revision_organization_id_template_id", ("template_id",)),
    ("aigc_workspace_file",
     "ix_aigc_workspace_file_organization_id_workspace_id", ("workspace_id",)),
)


def upgrade() -> None:
    for table, index_name, columns in CHILD_TABLES:
        with op.batch_alter_table(table) as batch:
            batch.add_column(
                sa.Column("organization_id", sa.String(50), nullable=True),
            )
            batch.create_foreign_key(
                f"{table}_organization_id_fkey", "organizations",
                ["organization_id"], ["id"],
            )
        op.create_index(index_name, table, ["organization_id", *columns])


def downgrade() -> None:
    for table, index_name, _columns in reversed(CHILD_TABLES):
        op.drop_index(index_name, table_name=table)
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(
                f"{table}_organization_id_fkey", type_="foreignkey",
            )
            batch.drop_column("organization_id")