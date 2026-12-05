"""Backfill child-table organization ids (SaaS Wave 1-F-2)

Revision ID: 0025_child_org_backfill
Revises: 0024_child_org_columns
Create Date: 2026-12-05

Revision 0024 added a nullable ``organization_id`` to every business child table that
only reached its tenant through a parent row. This revision fills those columns from
each table's ownership chain and then makes the column NOT NULL. Every UPDATE filters
``WHERE organization_id IS NULL`` so a re-run is a no-op. Offline ``--sql`` has no rows
to read, so the backfill and the NULL assertion are skipped there.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025_child_org_backfill"
down_revision: str | Sequence[str] | None = "0024_child_org_columns"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (child table, child FK column, parent table) — parent always exposes ``organization_id``
BACKFILL = (
    ("aigc_agent_revision", "agent_id", "aigc_agent"),
    ("aigc_datasource_scope_rule", "datasource_id", "aigc_datasource"),
    ("aigc_query_execution", "query_review_id", "aigc_query_review"),
    ("aigc_semantic_model_revision", "semantic_model_id", "aigc_semantic_model"),
    ("user_roles", "user_id", "users"),
    ("role_menus", "role_id", "roles"),
    ("user_departments", "user_id", "users"),
    ("aigc_openapi_operation", "connector_id", "aigc_openapi_connector"),
    ("aigc_cost_alert_event", "alert_id", "aigc_cost_alert"),
    ("aigc_quota_reservation", "quota_id", "aigc_quota"),
    ("aigc_segment_search", "document_id", "aigc_docs"),
    ("aigc_segment_vector", "generation_id", "aigc_index_generation"),
    ("aigc_prompt_template_revision", "template_id", "aigc_prompt_template"),
    ("aigc_run_checkpoint_ref", "run_id", "aigc_run"),
    ("aigc_skill_version", "skill_id", "aigc_skill"),
    ("aigc_workflow_revision", "workflow_id", "aigc_workflow"),
    ("aigc_workflow_template_revision", "template_id", "aigc_workflow_template"),
    ("aigc_workspace_file", "workspace_id", "aigc_workspace"),
)


def _as_sql() -> bool:
    return bool(getattr(op.get_context(), "as_sql", False))


def upgrade() -> None:
    if not _as_sql():
        _backfill()
        _assert_no_nulls()
    for table, _fk, _parent in BACKFILL:
        with op.batch_alter_table(table) as batch:
            batch.alter_column(
                "organization_id", existing_type=sa.String(50), nullable=False,
            )


def _backfill() -> None:
    bind = op.get_bind()
    for table, fk, parent in BACKFILL:
        bind.execute(sa.text(
            f"UPDATE {table} SET organization_id = ("
            f"SELECT {parent}.organization_id FROM {parent} "
            f"WHERE {parent}.id = {table}.{fk}"
            f") WHERE organization_id IS NULL",
        ))


def _assert_no_nulls() -> None:
    bind = op.get_bind()
    missing = []
    for table, _fk, _parent in BACKFILL:
        count = bind.execute(sa.text(
            f"SELECT COUNT(*) FROM {table} WHERE organization_id IS NULL",
        )).scalar_one()
        if count:
            missing.append(f"{table}={count}")
    if missing:
        raise RuntimeError(
            "0025 backfill left rows without organization_id: " + ", ".join(missing),
        )


def downgrade() -> None:
    for table, _fk, _parent in reversed(BACKFILL):
        with op.batch_alter_table(table) as batch:
            batch.alter_column(
                "organization_id", existing_type=sa.String(50), nullable=True,
            )
