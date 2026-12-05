"""PostgreSQL row-level security for every tenant table (SaaS Wave 2-A)

Revision ID: 0029_tenant_rls
Revises: 0028_account_password_relocation
Create Date: 2026-12-05

Defense in depth behind the ORM filter: on PostgreSQL, every table that carried an
``organization_id`` column when this revision was written gets RLS + a policy keyed on
transaction-local settings. The list below is deliberately frozen: later revisions that
add tenant tables must enable RLS for them in their own migration. Deriving the list from
the live ORM metadata would make an old revision emit DDL for tables that do not exist
yet when the chain is replayed from scratch.

- ``app.organization_id`` is set per request/transaction by ``app.db``.
- ``app.tenant_bypass`` = ``'on'`` is the controlled platform bypass (auth bootstrap,
  seed, background reconcilers). It is set only inside ``tenant_bypass()`` calls that
  are recorded in ``app/tenancy/BYPASS_INVENTORY.md``.
- With neither setting the policy denies everything (default deny), including UPDATE
  and DELETE, which then affect zero rows.

``FORCE ROW LEVEL SECURITY`` makes the policy apply to the table owner too; only a
superuser (or a role granted BYPASSRLS) bypasses it. SQLite and other dialects are a
no-op so the same migration chain runs in tests.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0029_tenant_rls"
down_revision: str | Sequence[str] | None = "0028_account_password_relocation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BYPASS = "current_setting('app.tenant_bypass', true) = 'on'"
_ORG = "organization_id = current_setting('app.organization_id', true)"

# Frozen at revision 0028: the exact set of tenant tables in the schema at this point in
# the chain (captured by introspecting a database migrated to 0028). Do not regenerate
# from ``Base.metadata``; see the module docstring.
_TENANT_TABLES = (
    "aigc_a2a_peer",
    "aigc_agent",
    "aigc_agent_api_key",
    "aigc_agent_revision",
    "aigc_business_connector",
    "aigc_business_permission_map",
    "aigc_content_check",
    "aigc_content_policy",
    "aigc_conversation",
    "aigc_conversation_summary",
    "aigc_cost_alert",
    "aigc_cost_alert_event",
    "aigc_custom_tool",
    "aigc_data_scope_grant",
    "aigc_datasource",
    "aigc_datasource_scope_rule",
    "aigc_docs",
    "aigc_index_generation",
    "aigc_job",
    "aigc_knowledge",
    "aigc_mcp",
    "aigc_media_task",
    "aigc_memory",
    "aigc_memory_embedding",
    "aigc_memory_setting",
    "aigc_message",
    "aigc_model",
    "aigc_model_call",
    "aigc_model_route",
    "aigc_notification",
    "aigc_openapi_connector",
    "aigc_openapi_operation",
    "aigc_oss",
    "aigc_prompt_template",
    "aigc_prompt_template_revision",
    "aigc_query_execution",
    "aigc_query_review",
    "aigc_quota",
    "aigc_quota_reservation",
    "aigc_run",
    "aigc_run_checkpoint_ref",
    "aigc_run_event",
    "aigc_sandbox_execution",
    "aigc_security_event",
    "aigc_segment",
    "aigc_segment_search",
    "aigc_segment_vector",
    "aigc_semantic_model",
    "aigc_semantic_model_revision",
    "aigc_skill",
    "aigc_skill_version",
    "aigc_workflow",
    "aigc_workflow_revision",
    "aigc_workflow_template",
    "aigc_workflow_template_revision",
    "aigc_workspace",
    "aigc_workspace_file",
    "credentials",
    "departments",
    "menus",
    "organization_feature_flags",
    "organization_invitations",
    "organization_profiles",
    "role_menus",
    "roles",
    "sessions",
    "user_departments",
    "user_organizations",
    "user_roles",
    "users",
)


def _tenant_tables() -> list[str]:
    return list(_TENANT_TABLES)


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    if not _is_postgresql():
        return
    for table in _tenant_tables():
        op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
        op.execute(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
        op.execute(
            f'CREATE POLICY "{table}_tenant_isolation" ON "{table}" '
            f"USING ({_BYPASS} OR {_ORG}) "
            f"WITH CHECK ({_BYPASS} OR {_ORG})"
        )


def downgrade() -> None:
    if not _is_postgresql():
        return
    for table in reversed(_tenant_tables()):
        op.execute(
            f'DROP POLICY IF EXISTS "{table}_tenant_isolation" ON "{table}"'
        )
        op.execute(f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY')