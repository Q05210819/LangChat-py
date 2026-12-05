"""ORM models introduced by migration 0022: accounts and organization membership."""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.entities import (
    Account,
    AccountTrialGrant,
    Organization,
    User,
    UserOrganization,
)


def _session(tmp_path) -> tuple[Session, object]:
    engine = create_engine(f'sqlite:///{tmp_path / "accounts.db"}')
    tables = [
        Account.__table__, Organization.__table__, User.__table__,
        UserOrganization.__table__, AccountTrialGrant.__table__,
    ]
    Account.metadata.create_all(engine, tables=tables)
    return Session(engine), engine


def test_account_defaults_and_unique_email(tmp_path):
    session, engine = _session(tmp_path)
    try:
        account = Account(email='user@example.com', password_hash='hash')
        session.add(account)
        session.flush()

        assert len(account.id) == 32
        assert account.status == 1
        assert account.failed_attempts == 0
        assert account.email_verified_at is None
        assert account.locked_until is None
        assert account.create_time is not None
        assert account.update_time is not None
    finally:
        session.close()
        engine.dispose()


def test_account_email_unique_constraint(tmp_path):
    """Inserting a second Account with the same email must raise IntegrityError."""
    session, engine = _session(tmp_path)
    try:
        session.add(Account(email='user@example.com', password_hash='hash'))
        session.flush()

        session.add(Account(email='user@example.com', password_hash='hash2'))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()
    finally:
        session.close()
        engine.dispose()


def test_organization_and_membership_defaults(tmp_path):
    session, engine = _session(tmp_path)
    try:
        account = Account(email='owner@example.com', password_hash='hash')
        organization = Organization(name='Acme', slug='acme')
        session.add_all([account, organization])
        session.flush()

        user = User(
            organization_id=organization.id, username='owner', account_id=account.id,
        )
        session.add(user)
        session.flush()

        membership = UserOrganization(
            account_id=account.id,
            organization_id=organization.id,
            user_id=user.id,
        )
        trial = AccountTrialGrant(account_id=account.id, plan_code='TRIAL')
        session.add_all([membership, trial])
        session.flush()

        # Organization columns added in 0022 carry safe non-null defaults.
        assert organization.status == 'ACTIVE'
        assert organization.data_region == 'default'
        assert organization.settings_json == '{}'
        assert organization.plan_id is None
        assert organization.owner_account_id is None
        assert organization.create_time is not None
        assert organization.update_time is not None

        # Every user is linked to its owning account at creation (users.account_id is
        # NOT NULL after migration 0030).
        assert user.account_id == account.id

        assert membership.status == 'ACTIVE'
        assert membership.is_default is False
        assert membership.role_rank is None
        assert membership.joined_at is not None

        assert trial.granted_at is not None
        assert trial.revoked_at is None
    finally:
        session.close()
        engine.dispose()
