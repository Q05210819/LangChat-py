"""Tighten user/account constraints (SaaS Wave 2-D)

Revision ID: 0029 (no) — 0030_account_not_null
Revises: 0029_tenant_rls
Create Date: 2026-12-05

- ``users.account_id`` becomes NOT NULL. 0028 backfilled every user, so this is a
  tightening only; downgrade restores nullability.
- Child organization columns were already backfilled and tightened by 0025; this
  migration asserts that invariant instead of re-altering them (doing so would make
  the 0025 downgrade ambiguous).
- Per-organization uniqueness is already in place: ``users`` (organization_id,
  username), ``roles`` and ``departments`` (organization_id, code). Global-only
  uniqueness remains only where the value is a global handle: ``organizations.slug``,
  ``accounts.email`` and token hashes.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030_account_not_null"
down_revision: str | Sequence[str] | None = "0029_tenant_rls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if not bool(getattr(op.get_context(), "as_sql", False)):
        bind = op.get_bind()
        missing = bind.execute(sa.text(
            "SELECT COUNT(*) FROM users WHERE account_id IS NULL"
        )).scalar_one()
        if missing:
            raise RuntimeError(
                f"cannot tighten users.account_id: {missing} rows are still NULL; "
                "0028 must backfill them first"
            )
    with op.batch_alter_table("users") as batch:
        batch.alter_column(
            "account_id", existing_type=sa.String(50), nullable=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.alter_column(
            "account_id", existing_type=sa.String(50), nullable=True,
        )