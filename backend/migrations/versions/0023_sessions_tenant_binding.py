"""Tenant-bound sessions (SaaS Wave 1-B)

Revision ID: 0023_sessions_tenant_binding
Revises: 0022_accounts_membership
Create Date: 2026-12-04

A session carries the organization and the global account it was issued for, so later
waves can resolve the tenant from the token alone instead of a deployment-wide setting.

- ``sessions.account_id`` / ``sessions.organization_id`` (FKs, backfilled then NOT NULL)
- ``sessions.auth_method`` (default ``LOCAL``)
- ``sessions.active_org_switched_at`` (nullable, reserved for org switching)

Existing sessions are bound to their user's account/organization. Users that 0022 did
not link (or users created afterwards) get an account and a membership first, using the
same rules as the 0022 backfill.
"""
from collections.abc import Sequence
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision: str = "0023_sessions_tenant_binding"
down_revision: str | Sequence[str] | None = "0022_accounts_membership"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _as_sql() -> bool:
    return bool(getattr(op.get_context(), "as_sql", False))


def upgrade() -> None:
    with op.batch_alter_table("sessions") as batch:
        batch.add_column(sa.Column("account_id", sa.String(50), nullable=True))
        batch.add_column(sa.Column("organization_id", sa.String(50), nullable=True))
        batch.add_column(sa.Column("auth_method", sa.String(20), nullable=False,
                                   server_default=sa.text("'LOCAL'")))
        batch.add_column(sa.Column("active_org_switched_at", sa.BigInteger(),
                                   nullable=True))
        batch.create_foreign_key(
            "sessions_account_id_fkey", "accounts", ["account_id"], ["id"],
        )
        batch.create_foreign_key(
            "sessions_organization_id_fkey", "organizations", ["organization_id"], ["id"],
        )

    _backfill()

    with op.batch_alter_table("sessions") as batch:
        batch.alter_column("account_id", existing_type=sa.String(50), nullable=False)
        batch.alter_column("organization_id", existing_type=sa.String(50), nullable=False)

    op.create_index("ix_sessions_account_id", "sessions", ["account_id"])
    op.create_index("ix_sessions_organization_id", "sessions", ["organization_id"])


def _backfill() -> None:
    if _as_sql():
        # Offline --sql has no rows to read; backfill only runs against a live database.
        return
    bind = op.get_bind()
    _ensure_accounts(bind)
    bind.execute(sa.text(
        "UPDATE sessions SET account_id = ("
        "SELECT users.account_id FROM users WHERE users.id = sessions.user_id"
        ") WHERE account_id IS NULL",
    ))
    bind.execute(sa.text(
        "UPDATE sessions SET organization_id = ("
        "SELECT users.organization_id FROM users WHERE users.id = sessions.user_id"
        ") WHERE organization_id IS NULL",
    ))
    missing = bind.execute(sa.text(
        "SELECT COUNT(*) FROM sessions "
        "WHERE account_id IS NULL OR organization_id IS NULL",
    )).scalar_one()
    if missing:
        raise RuntimeError(
            f"0023 backfill left {missing} sessions without tenant binding; "
            "sessions reference users that do not exist",
        )


def _ensure_accounts(bind) -> None:
    """Give every user an account and a membership before binding their sessions.

    Mirrors the 0022 rules: lowercase email, placeholder ``<user_id>@org_default.invalid``
    for empty or duplicate emails, password hash copied, one default membership per
    (user, organization). Safe to rerun because every statement filters on NULL.
    """
    user_rows = bind.execute(sa.text(
        "SELECT id, email, password_hash, organization_id FROM users "
        "WHERE account_id IS NULL",
    )).fetchall()
    for user_id, email, password_hash, org_id in user_rows:
        account_email = (email or "").strip().lower()
        account_id = _find_account(bind, account_email) if account_email else None
        if account_id is not None and _claimed_by_other(bind, account_id, user_id):
            # Duplicate email: keep the existing account for its owner, use the placeholder.
            account_email, account_id = "", None
        if account_id is None:
            if not account_email:
                account_email = f"{user_id}@org_default.invalid"
                account_id = _find_account(bind, account_email)
            if account_id is None:
                account_id = _insert_account(bind, account_email, password_hash)
        bind.execute(
            sa.text("UPDATE users SET account_id = :account_id WHERE id = :user_id"),
            {"account_id": account_id, "user_id": user_id},
        )
        _ensure_membership(bind, account_id, user_id, org_id)

    # Users linked by 0022 may still miss a membership row for their organization.
    membership_rows = bind.execute(sa.text(
        "SELECT users.account_id, users.id, users.organization_id FROM users "
        "WHERE users.account_id IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM user_organizations "
        "WHERE user_organizations.user_id = users.id "
        "AND user_organizations.organization_id = users.organization_id"
        ")",
    )).fetchall()
    for account_id, user_id, org_id in membership_rows:
        _ensure_membership(bind, account_id, user_id, org_id)


def _find_account(bind, email: str) -> str | None:
    if not email:
        return None
    return bind.execute(
        sa.text("SELECT id FROM accounts WHERE email = :email"), {"email": email},
    ).scalar()


def _claimed_by_other(bind, account_id: str, user_id: str) -> bool:
    return bind.execute(
        sa.text("SELECT 1 FROM users WHERE account_id = :account_id AND id <> :user_id"),
        {"account_id": account_id, "user_id": user_id},
    ).first() is not None


def _insert_account(bind, email: str, password_hash: str) -> str:
    account_id = uuid4().hex
    bind.execute(
        sa.text(
            "INSERT INTO accounts (id, email, password_hash) "
            "VALUES (:id, :email, :password_hash)",
        ),
        {"id": account_id, "email": email, "password_hash": password_hash},
    )
    return account_id


def _ensure_membership(bind, account_id: str, user_id: str, org_id: str) -> None:
    exists = bind.execute(sa.text(
        "SELECT 1 FROM user_organizations "
        "WHERE account_id = :account_id AND organization_id = :organization_id",
    ), {"account_id": account_id, "organization_id": org_id}).first()
    if exists is not None:
        return
    bind.execute(
        sa.text(
            "INSERT INTO user_organizations (id, account_id, organization_id, user_id, "
            "status, is_default) VALUES "
            "(:id, :account_id, :organization_id, :user_id, 'ACTIVE', 1)",
        ),
        {"id": uuid4().hex, "account_id": account_id, "organization_id": org_id,
         "user_id": user_id},
    )


def downgrade() -> None:
    op.drop_index("ix_sessions_organization_id", table_name="sessions")
    op.drop_index("ix_sessions_account_id", table_name="sessions")
    with op.batch_alter_table("sessions") as batch:
        batch.drop_constraint("sessions_organization_id_fkey", type_="foreignkey")
        batch.drop_constraint("sessions_account_id_fkey", type_="foreignkey")
        batch.drop_column("active_org_switched_at")
        batch.drop_column("auth_method")
        batch.drop_column("organization_id")
        batch.drop_column("account_id")
