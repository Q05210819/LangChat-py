"""Semantic layer, query review/execution, datasource row scopes and business connectors

Revision ID: 0019_analysis_semantics
Revises: 0018_governance
Create Date: 2026-12-03

Adds the M5 WS9 storage surface (six new tables, all empty on upgrade):

* ``aigc_semantic_model`` — a named semantic definition bound to one datasource.
* ``aigc_semantic_model_revision`` — append-only definition revisions with a hash.
* ``aigc_query_review`` — a prepared query snapshot awaiting/with a human decision. Only the
  canonical bind-name template is stored; bind parameter values are encrypted server-side and
  query results are never persisted here.
* ``aigc_query_execution`` — an idempotent execution record for an approved review.
* ``aigc_datasource_scope_rule`` — a typed row predicate / column allowlist mapped to a data
  scope grant. WS9 never re-implements subject/role scope resolution.
* ``aigc_business_connector`` — a read-only SaaS/ERP data source described by an allowlist of
  named read operations plus a semantic mapping.

Every owner-scoped table carries ``department_id`` (NULL means owner/self scope only) and the
child rows (revision, execution) join their parent rather than repeating the department.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019_analysis_semantics"
down_revision: str | Sequence[str] | None = "0018_governance"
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
        "aigc_semantic_model",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("owner_id", sa.String(50), nullable=True),
        sa.Column("datasource_id", sa.String(50), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        # Circular reference to the revision table: kept as a plain column (no FK) so the
        # two tables can be created in either order on every backend.
        sa.Column("current_revision_id", sa.String(50), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_semantic_model_pkey"),
        sa.UniqueConstraint(
            "organization_id", "datasource_id", "name",
            name="aigc_semantic_model_organization_id_datasource_id_name_key",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_semantic_model_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], ondelete="SET NULL",
            name="aigc_semantic_model_owner_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["datasource_id"], ["aigc_datasource.id"], ondelete="CASCADE",
            name="aigc_semantic_model_datasource_id_fkey",
        ),
    )
    for column in ("organization_id", "department_id", "owner_id", "datasource_id", "status"):
        op.create_index(
            f"ix_aigc_semantic_model_{column}", "aigc_semantic_model", [column],
        )

    op.create_table(
        "aigc_semantic_model_revision",
        sa.Column("semantic_model_id", sa.String(50), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.String(20), nullable=False),
        sa.Column("definition_json", sa.Text(), nullable=False),
        sa.Column("definition_hash", sa.String(64), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_semantic_model_revision_pkey"),
        sa.UniqueConstraint(
            "semantic_model_id", "revision_no",
            name="aigc_semantic_model_revision_semantic_model_id_revision_no_key",
        ),
        sa.ForeignKeyConstraint(
            ["semantic_model_id"], ["aigc_semantic_model.id"], ondelete="CASCADE",
            name="aigc_semantic_model_revision_semantic_model_id_fkey",
        ),
    )
    op.create_index(
        "ix_aigc_semantic_model_revision_semantic_model_id",
        "aigc_semantic_model_revision", ["semantic_model_id"],
    )

    op.create_table(
        "aigc_query_review",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("datasource_id", sa.String(50), nullable=False),
        sa.Column("requester_id", sa.String(50), nullable=False),
        sa.Column("approver_id", sa.String(50), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("risk_reasons_json", sa.Text(), nullable=False),
        sa.Column("sql_template_with_bind_names", sa.Text(), nullable=False),
        sa.Column("sql_hash", sa.String(64), nullable=False),
        sa.Column("bind_params_ciphertext", sa.Text(), nullable=True),
        sa.Column("bind_params_key_version", sa.String(50), nullable=True),
        sa.Column("approved_hash", sa.String(64), nullable=True),
        sa.Column("policy_version", sa.String(100), nullable=True),
        sa.Column("semantic_revision_id", sa.String(50), nullable=True),
        sa.Column("idempotency_scope", sa.String(200), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("expiry", sa.BigInteger(), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_query_review_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_query_review_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["datasource_id"], ["aigc_datasource.id"], ondelete="CASCADE",
            name="aigc_query_review_datasource_id_fkey",
        ),
    )
    for column in (
        "organization_id", "department_id", "datasource_id", "status", "requester_id",
    ):
        op.create_index(f"ix_aigc_query_review_{column}", "aigc_query_review", [column])

    op.create_table(
        "aigc_query_execution",
        sa.Column("query_review_id", sa.String(50), nullable=False),
        sa.Column("idempotency_key", sa.String(200), nullable=False),
        sa.Column("approved_hash", sa.String(64), nullable=False),
        sa.Column("actor_id", sa.String(50), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("started_at", sa.BigInteger(), nullable=True),
        sa.Column("finished_at", sa.BigInteger(), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(100), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="aigc_query_execution_pkey"),
        sa.UniqueConstraint(
            "query_review_id", "idempotency_key",
            name="aigc_query_execution_query_review_id_idempotency_key_key",
        ),
        sa.ForeignKeyConstraint(
            ["query_review_id"], ["aigc_query_review.id"], ondelete="CASCADE",
            name="aigc_query_execution_query_review_id_fkey",
        ),
    )
    for column in ("query_review_id", "idempotency_key", "status"):
        op.create_index(
            f"ix_aigc_query_execution_{column}", "aigc_query_execution", [column],
        )

    op.create_table(
        "aigc_datasource_scope_rule",
        sa.Column("scope_grant_id", sa.String(50), nullable=True),
        sa.Column("datasource_id", sa.String(50), nullable=False),
        sa.Column("table_name", sa.String(200), nullable=False),
        sa.Column("allowed_columns_json", sa.Text(), nullable=False),
        sa.Column("row_filter_json", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_datasource_scope_rule_pkey"),
        sa.ForeignKeyConstraint(
            ["scope_grant_id"], ["aigc_data_scope_grant.id"], ondelete="SET NULL",
            name="aigc_datasource_scope_rule_scope_grant_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["datasource_id"], ["aigc_datasource.id"], ondelete="CASCADE",
            name="aigc_datasource_scope_rule_datasource_id_fkey",
        ),
    )
    for column in ("scope_grant_id", "datasource_id", "table_name"):
        op.create_index(
            f"ix_aigc_datasource_scope_rule_{column}", "aigc_datasource_scope_rule", [column],
        )

    op.create_table(
        "aigc_business_connector",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("department_id", sa.String(50), nullable=True),
        sa.Column("owner_id", sa.String(50), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("base_url", sa.String(1000), nullable=False),
        sa.Column("credential_id", sa.String(50), nullable=True),
        sa.Column("allowed_read_operations_json", sa.Text(), nullable=False),
        sa.Column("semantic_mapping_json", sa.Text(), nullable=False),
        sa.Column("page_config_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("id", name="aigc_business_connector_pkey"),
        sa.UniqueConstraint(
            "organization_id", "name",
            name="aigc_business_connector_organization_id_name_key",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_business_connector_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], ondelete="SET NULL",
            name="aigc_business_connector_owner_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"], ["credentials.id"], ondelete="SET NULL",
            name="aigc_business_connector_credential_id_fkey",
        ),
    )
    for column in ("organization_id", "department_id", "owner_id", "status"):
        op.create_index(
            f"ix_aigc_business_connector_{column}", "aigc_business_connector", [column],
        )


def downgrade() -> None:
    for column in ("organization_id", "department_id", "owner_id", "status"):
        op.drop_index(
            f"ix_aigc_business_connector_{column}", table_name="aigc_business_connector",
        )
    op.drop_table("aigc_business_connector")

    for column in ("scope_grant_id", "datasource_id", "table_name"):
        op.drop_index(
            f"ix_aigc_datasource_scope_rule_{column}",
            table_name="aigc_datasource_scope_rule",
        )
    op.drop_table("aigc_datasource_scope_rule")

    for column in ("query_review_id", "idempotency_key", "status"):
        op.drop_index(
            f"ix_aigc_query_execution_{column}", table_name="aigc_query_execution",
        )
    op.drop_table("aigc_query_execution")

    for column in (
        "organization_id", "department_id", "datasource_id", "status", "requester_id",
    ):
        op.drop_index(f"ix_aigc_query_review_{column}", table_name="aigc_query_review")
    op.drop_table("aigc_query_review")

    op.drop_index(
        "ix_aigc_semantic_model_revision_semantic_model_id",
        table_name="aigc_semantic_model_revision",
    )
    op.drop_table("aigc_semantic_model_revision")

    for column in ("organization_id", "department_id", "owner_id", "datasource_id", "status"):
        op.drop_index(
            f"ix_aigc_semantic_model_{column}", table_name="aigc_semantic_model",
        )
    op.drop_table("aigc_semantic_model")
