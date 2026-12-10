"""Rename seeded brand strings in persisted display fields

Revision ID: 0039_display_brand_rename
Revises: 0038_perm_prefix_rename
Create Date: 2026-12-10

``0038`` rewrites the RBAC permission codes, but the seed also wrote human-visible brand
strings into data columns: the bootstrap admin's display name / email / avatar seed, the
default organization name and the built-in administrator role description.
``app.auth.seed`` is insert-only, so an existing deployment would keep showing the old
brand in the sidebar and profile until these rows are updated here.

Only values that literally contain ``LangChat`` are touched, and each statement is a
no-op on a fresh install (``init``/seed runs after ``migrate`` and writes ``LangNexa``
directly). ``users`` and ``roles`` are RLS-forced (migration 0029), so PostgreSQL sets
``app.tenant_bypass`` locally first.
"""
from collections.abc import Sequence

from alembic import op

# Alembic's PostgreSQL ``alembic_version.version_num`` is VARCHAR(32); keep this id short.
revision: str = "0039_display_brand_rename"
down_revision: str | Sequence[str] | None = "0038_perm_prefix_rename"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _is_sqlite() -> bool:
    return op.get_context().dialect.name == "sqlite"


def _rename(old: str, new: str, old_email: str, new_email: str) -> None:
    if not _is_sqlite():
        # users/roles are RLS-forced tables: set the bypass GUC for this transaction.
        op.execute("SELECT set_config('app.tenant_bypass', 'on', true)")
    # Default organization: not tenant-scoped, no RLS.
    op.execute(
        f"UPDATE organizations SET name = replace(name, '{old}', '{new}') "
        f"WHERE name LIKE '%{old}%'"
    )
    op.execute(
        f"UPDATE users SET real_name = replace(real_name, '{old}', '{new}') "
        f"WHERE real_name LIKE '%{old}%'"
    )
    op.execute(
        f"UPDATE users SET avatar = replace(avatar, '{old}', '{new}') "
        f"WHERE avatar LIKE '%{old}%'"
    )
    # Only the seeded bootstrap address is rewritten; user-owned emails are left alone.
    op.execute(
        f"UPDATE users SET email = '{new_email}' WHERE email = '{old_email}'"
    )
    op.execute(
        f"UPDATE roles SET description = replace(description, '{old}', '{new}') "
        f"WHERE description LIKE '%{old}%'"
    )


def upgrade() -> None:
    _rename("LangChat", "LangNexa", "admin@langchat.local", "admin@langnexa.local")


def downgrade() -> None:
    _rename("LangNexa", "LangChat", "admin@langnexa.local", "admin@langchat.local")