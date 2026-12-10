"""Rename the persisted RBAC permission prefix from langchat: to langnexa:

Revision ID: 0038_perm_prefix_rename
Revises: 0037_data_subject_request
Create Date: 2026-12-10

The product rename moves every permission code emitted by the seed data from
``langchat:<resource>:<action>`` to ``langnexa:<resource>:<action>``. Those codes live in
``menus.perms`` and are the strings the API compares against (``require_permission``), so a
code-only rename would leave every existing deployment with menus that no longer grant the
renamed permissions. ``app.auth.seed`` only inserts missing menus and never rewrites an
existing row, so the rewrite has to happen in a migration.

A fresh deployment is unaffected: ``migrate`` runs before ``init``/seed, ``menus`` is still
empty here, the ``WHERE`` matches nothing, and the seed then inserts the ``langnexa:``
codes directly.

The table is RLS-forced (migration 0029), so on PostgreSQL the update sets
``app.tenant_bypass`` locally for its transaction; otherwise a non-BYPASSRLS migration role
would see and update zero rows.
"""
from collections.abc import Sequence

from alembic import op

# Alembic's PostgreSQL ``alembic_version.version_num`` is VARCHAR(32); keep this id short.
revision: str = "0038_perm_prefix_rename"
down_revision: str | Sequence[str] | None = "0037_data_subject_request"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _is_sqlite() -> bool:
    return op.get_context().dialect.name == "sqlite"


def upgrade() -> None:
    if not _is_sqlite():
        # RLS-forced table: a non-bypass role sees no rows without this local GUC.
        op.execute("SELECT set_config('app.tenant_bypass', 'on', true)")
    # ``replace`` works on both PostgreSQL and SQLite; ``LIKE`` skips NULL perms rows.
    op.execute(
        "UPDATE menus SET perms = replace(perms, 'langchat:', 'langnexa:') "
        "WHERE perms LIKE 'langchat:%'"
    )


def downgrade() -> None:
    if not _is_sqlite():
        op.execute("SELECT set_config('app.tenant_bypass', 'on', true)")
    op.execute(
        "UPDATE menus SET perms = replace(perms, 'langnexa:', 'langchat:') "
        "WHERE perms LIKE 'langnexa:%'"
    )