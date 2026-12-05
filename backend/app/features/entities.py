"""Per-organization profile and feature-flag ORM models (SaaS Wave 2-B)."""
from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity
from app.db import Base


class OrganizationProfile(Identity, Audit, Base):
    """Per-organization display/contact settings. One row per organization.

    ``organization_id`` is unique: a profile is an attribute of exactly one tenant.
    """

    __tablename__ = 'organization_profiles'
    __table_args__ = (
        Index('ix_organization_profiles_organization_id_id', 'organization_id', 'id'),

        UniqueConstraint('organization_id', name='uq_organization_profiles_organization_id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    display_name: Mapped[str | None] = mapped_column(String(200))
    contact_email: Mapped[str | None] = mapped_column(String(254))
    contact_phone: Mapped[str | None] = mapped_column(String(50))
    timezone: Mapped[str | None] = mapped_column(String(64))
    locale: Mapped[str | None] = mapped_column(String(20))
    description: Mapped[str | None] = mapped_column(Text)


class OrganizationFeatureFlag(Identity, Audit, Base):
    """Per-organization feature override (enable/disable plus an optional numeric limit).

    The absence of a row means the deployment/plan default applies. A row only ever
    narrows or widens a feature for its own organization.
    """

    __tablename__ = 'organization_feature_flags'
    __table_args__ = (
        UniqueConstraint(
            'organization_id', 'feature_key',
            name='uq_organization_feature_flags_organization_id_feature_key',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    feature_key: Mapped[str] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    limit_value: Mapped[int | None] = mapped_column(Integer)