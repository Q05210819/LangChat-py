"""Accounts, user organizations membership and organization fields (SaaS Wave 1-A)

Revision ID: 0022_accounts_membership
Revises: 0021_media_tasks
Create Date: 2026-12-04

Adds the global identity/membership data model that later waves build on:

- ``accounts``: global identity (email + password), not tenant scoped.
- ``user_organizations``: which account is a member of which organization.
- ``account_trial_grants``: one-time trial grant per (account, plan).
- new ``organizations`` columns (slug/status/owner/plan/billing timestamps/settings).
- nullable ``users.account_id`` pointing at the new account.

Existing development data is backfilled: every user becomes an account, joins its
organization, and every organization gets a unique slug. This PR does not change login or
session behaviour, so ``users.password_hash`` and the legacy session flow stay untouched.
"""
import time
from collections.abc import Sequence
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision: str = "0022_accounts_membership"
down_revision: str | Sequence[str] | None = "0021_media_tasks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_LEGACY_ID = "org_default"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _as_sql() -> bool:
    return bool(getattr(op.get_context(), "as_sql", False))


def upgrade() -> None:
    _create_accounts()
    _extend_users()
    _extend_organizations()
    _create_user_organizations()
    _create_account_trial_grants()
    _backfill()


def _create_accounts() -> None:
    op.create_table(
        "accounts",
        sa.Column("email", sa.String(254), nullable=False, unique=True),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("email_verified_at", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("last_login_at", sa.BigInteger(), nullable=True),
        sa.Column("failed_attempts", sa.Integer(), nullable=False,
                  server_default=sa.text("0")),
        sa.Column("locked_until", sa.BigInteger(), nullable=True),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.Column("update_time", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="accounts_pkey"),
    )


def _extend_users() -> None:
    # SQLite cannot ALTER TABLE ADD COLUMN with a foreign key: batch copy-and-move.
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("account_id", sa.String(50), nullable=True))
        batch.create_foreign_key(
            "users_account_id_fkey", "accounts", ["account_id"], ["id"],
        )


def _extend_organizations() -> None:
    # NOT NULL columns added to an existing table need a server_default so rows created
    # before this revision (e.g. by test_0018) survive the upgrade.
    with op.batch_alter_table("organizations") as batch:
        batch.add_column(sa.Column("slug", sa.String(80), nullable=True))
        batch.add_column(sa.Column("status", sa.String(20), nullable=False,
                                   server_default=sa.text("'ACTIVE'")))
        batch.add_column(sa.Column("owner_account_id", sa.String(50), nullable=True))
        batch.add_column(sa.Column("plan_id", sa.String(50), nullable=True))
        batch.add_column(sa.Column("trial_ends_at", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("suspended_at", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("deleted_at", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("data_region", sa.String(32), nullable=False,
                                   server_default=sa.text("'default'")))
        batch.add_column(sa.Column("settings_json", sa.Text(), nullable=False,
                                   server_default=sa.text("'{}'")))
        batch.add_column(sa.Column("creator", sa.String(50), nullable=True))
        batch.add_column(sa.Column("updater", sa.String(50), nullable=True))
        batch.add_column(sa.Column("create_time", sa.BigInteger(), nullable=False,
                                   server_default=sa.text("0")))
        batch.add_column(sa.Column("update_time", sa.BigInteger(), nullable=False,
                                   server_default=sa.text("0")))
        batch.create_foreign_key(
            "organizations_owner_account_id_fkey", "accounts", ["owner_account_id"], ["id"],
        )


def _create_user_organizations() -> None:
    op.create_table(
        "user_organizations",
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("account_id", sa.String(50), nullable=False),
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("user_id", sa.String(50), nullable=False),
        sa.Column("status", sa.String(20), nullable=False,
                  server_default=sa.text("'ACTIVE'")),
        sa.Column("is_default", sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column("role_rank", sa.Integer(), nullable=True),
        sa.Column("joined_at", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.Column("invited_by", sa.String(50), nullable=True),
        sa.PrimaryKeyConstraint("id", name="user_organizations_pkey"),
        sa.ForeignKeyConstraint(
            ["account_id"], ["accounts.id"], ondelete="CASCADE",
            name="user_organizations_account_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE",
            name="user_organizations_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="user_organizations_user_id_fkey",
        ),
        sa.UniqueConstraint("account_id", "organization_id",
                            name="uq_user_organizations_account_org"),
    )
    op.create_index("ix_user_organizations_organization_id", "user_organizations",
                    ["organization_id"])
    op.create_index("ix_user_organizations_account_id", "user_organizations",
                    ["account_id"])


def _create_account_trial_grants() -> None:
    op.create_table(
        "account_trial_grants",
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("account_id", sa.String(50), nullable=False),
        sa.Column("plan_code", sa.String(100), nullable=False),
        sa.Column("granted_at", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.Column("revoked_at", sa.BigInteger(), nullable=True),
        sa.Column("reason", sa.String(200), nullable=True),
        sa.PrimaryKeyConstraint("id", name="account_trial_grants_pkey"),
        sa.ForeignKeyConstraint(
            ["account_id"], ["accounts.id"], ondelete="CASCADE",
            name="account_trial_grants_account_id_fkey",
        ),
        sa.UniqueConstraint("account_id", "plan_code",
                            name="uq_account_trial_grants_account_plan"),
    )


def _backfill() -> None:
    if _as_sql():
        # Offline --sql has no rows to read; backfill only runs against a live database.
        return
    bind = op.get_bind()
    now = _now_ms()

    # Unique slug for every organization: the legacy org keeps the friendly slug.
    org_rows = bind.execute(
        sa.text("SELECT id FROM organizations WHERE slug IS NULL"),
    ).fetchall()
    for (org_id,) in org_rows:
        slug = "default" if org_id == _ORG_LEGACY_ID else f"org-{org_id}"
        bind.execute(
            sa.text("UPDATE organizations SET slug = :slug WHERE id = :id"),
            {"slug": slug, "id": org_id},
        )

    # One account per legacy user, linked back through users.account_id.
    user_rows = bind.execute(sa.text(
        "SELECT id, email, password_hash, organization_id, creator, updater, "
        "create_time, update_time FROM users WHERE account_id IS NULL",
    )).fetchall()
    seen_emails: set[str] = set()
    for user_id, email, password_hash, org_id, creator, updater, create_time, update_time in user_rows:
        account_id = uuid4().hex
        account_email = (email or "").strip().lower()
        if not account_email or account_email in seen_emails:
            # Users without an email (or sharing one) get a stable unique placeholder.
            account_email = f"{user_id}@org_default.invalid"
        seen_emails.add(account_email)
        created = create_time or now
        bind.execute(
            sa.text(
                "INSERT INTO accounts (id, email, password_hash, creator, updater, "
                "create_time, update_time) VALUES "
                "(:id, :email, :password_hash, :creator, :updater, :created, :created)",
            ),
            {"id": account_id, "email": account_email, "password_hash": password_hash,
             "creator": creator, "updater": updater, "created": created},
        )
        bind.execute(
            sa.text("UPDATE users SET account_id = :account_id WHERE id = :user_id"),
            {"account_id": account_id, "user_id": user_id},
        )
        bind.execute(
            sa.text(
                "INSERT INTO user_organizations (id, account_id, organization_id, user_id, "
                "status, is_default, joined_at) VALUES "
                "(:id, :account_id, :organization_id, :user_id, 'ACTIVE', :is_default, :joined_at)",
            ),
            {"id": uuid4().hex, "account_id": account_id, "organization_id": org_id,
             "user_id": user_id, "is_default": True, "joined_at": created},
        )


def downgrade() -> None:
    op.drop_table("account_trial_grants")
    op.drop_index("ix_user_organizations_account_id", table_name="user_organizations")
    op.drop_index("ix_user_organizations_organization_id", table_name="user_organizations")
    op.drop_table("user_organizations")

    with op.batch_alter_table("users") as batch:
        batch.drop_constraint("users_account_id_fkey", type_="foreignkey")
        batch.drop_column("account_id")

    with op.batch_alter_table("organizations") as batch:
        batch.drop_constraint("organizations_owner_account_id_fkey", type_="foreignkey")
        batch.drop_column("update_time")
        batch.drop_column("create_time")
        batch.drop_column("updater")
        batch.drop_column("creator")
        batch.drop_column("settings_json")
        batch.drop_column("data_region")
        batch.drop_column("deleted_at")
        batch.drop_column("suspended_at")
        batch.drop_column("trial_ends_at")
        batch.drop_column("plan_id")
        batch.drop_column("owner_account_id")
        batch.drop_column("status")
        batch.drop_column("slug")

    op.drop_table("accounts")
