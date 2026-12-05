"""PostgreSQL row-level security for every tenant table (SaaS Wave 2-A)

Revision ID: 0029_tenant_rls
Revises: 0028_account_password_relocation
Create Date: 2026-12-05

Defense in depth behind the ORM filter: on PostgreSQL, every table with an
``organization_id`` column gets RLS + a policy keyed on transaction-local settings.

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

from app.db import Base

revision: str = "0029_tenant_rls"
down_revision: str | Sequence[str] | None = "0028_account_password_relocation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BYPASS = "current_setting('app.tenant_bypass', true) = 'on'"
_ORG = "organization_id = current_setting('app.organization_id', true)"


def _tenant_tables() -> list[str]:
    return sorted(
        table.name for table in Base.metadata.tables.values()
        if "organization_id" in table.columns
    )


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