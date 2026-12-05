"""Relocate password hashes from users to accounts (SaaS Wave 2-C)

Revision ID: 0028_account_password_relocation
Revises: 0027_organization_profiles_flags
Create Date: 2026-12-05

``accounts`` is the global authority for credentials. Every legacy user that still
lacks an account gets one (its email is lowercased; a claimed or empty email falls
back to ``<user_id>@<organization_id>.invalid``), the account hash is aligned with the
user hash when the account has no usable hash, and finally ``users.password_hash`` is
dropped. Downgrade adds the column back and copies the account hash down.

The data backfill is skipped in offline ``--sql`` mode (as in earlier data migrations);
the DDL part is still emitted so reviewers can inspect it.
"""
from collections.abc import Sequence
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision: str = "0028_account_password_relocation"
down_revision: str | Sequence[str] | None = "0027_organization_profiles_flags"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _offline() -> bool:
    # ``op.get_context()`` is a MigrationContext; offline mode is exposed as ``as_sql``
    # here (same idiom as 0022/0023/0025), not ``is_offline_mode()``.
    return bool(getattr(op.get_context(), "as_sql", False))


def upgrade() -> None:
    if not _offline():
        _relocate_passwords(op.get_bind())
    with op.batch_alter_table("users") as batch:
        batch.drop_column("password_hash")


def _relocate_passwords(bind) -> None:
    """Create missing accounts and align hashes before the column disappears."""
    rows = bind.execute(sa.text(
        "SELECT id, organization_id, username, email, password_hash, account_id "
        "FROM users"
    )).all()
    taken = {
        row[0] for row in bind.execute(sa.text("SELECT email FROM accounts")).all()
    }
    for user_id, org_id, username, email, legacy_hash, account_id in rows:
        if account_id is not None:
            existing = bind.execute(
                sa.text("SELECT password_hash FROM accounts WHERE id = :id"),
                {"id": account_id},
            ).first()
            # The account is authoritative; only fill a missing/empty hash from the user.
            if existing is not None and not existing[0] and legacy_hash:
                bind.execute(
                    sa.text("UPDATE accounts SET password_hash = :hash WHERE id = :id"),
                    {"hash": legacy_hash, "id": account_id},
                )
            continue
        candidate = (email or "").strip().lower()
        if not candidate or candidate in taken:
            candidate = f"{user_id}@{org_id}.invalid"
        suffix = 0
        while candidate in taken:
            suffix += 1
            candidate = f"{user_id}+{suffix}@{org_id}.invalid"
        new_id = uuid4().hex
        bind.execute(
            sa.text(
                "INSERT INTO accounts (id, email, password_hash, status, "
                "failed_attempts, create_time, update_time) VALUES "
                "(:id, :email, :hash, 1, 0, 0, 0)"
            ),
            {"id": new_id, "email": candidate, "hash": legacy_hash or ""},
        )
        bind.execute(
            sa.text("UPDATE users SET account_id = :account_id WHERE id = :user_id"),
            {"account_id": new_id, "user_id": user_id},
        )
        taken.add(candidate)
    missing = bind.execute(sa.text(
        "SELECT COUNT(*) FROM users WHERE account_id IS NULL"
    )).scalar_one()
    if missing:
        raise RuntimeError(f"0028 left {missing} users without an account")


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("password_hash", sa.Text(), nullable=True))
    if not _offline():
        bind = op.get_bind()
        bind.execute(sa.text(
            "UPDATE users SET password_hash = ("
            "SELECT accounts.password_hash FROM accounts "
            "WHERE accounts.id = users.account_id)"
        ))
        bind.execute(sa.text(
            "UPDATE users SET password_hash = '' WHERE password_hash IS NULL"
        ))
    with op.batch_alter_table("users") as batch:
        batch.alter_column(
            "password_hash", existing_type=sa.Text(), nullable=False,
        )