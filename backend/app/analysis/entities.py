"""Business datasource configuration.

Passwords never live in this table: ``credential_id`` points at the encrypted
``credentials`` row (purpose ``datasource:<id>``). ``structure_json`` is the operator's
semantic layer (business names, imported/enabled flags) and is the only thing the model
ever sees.
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, synonym

from app.auth.entities import Audit, Identity
from app.auth.policy import register_resource
from app.db import Base


class Datasource(Identity, Audit, Base):
    __tablename__ = 'aigc_datasource'
    __table_args__ = (
        Index('ix_aigc_datasource_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    # Added in 0012: datasources did not previously carry an owner. Backfilled from
    # ``creator``; rows that cannot be mapped stay NULL and are not org-wide readable.
    owner_id: Mapped[str | None] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    name: Mapped[str] = mapped_column(String(200))
    db_type: Mapped[str] = mapped_column(String(20))
    host: Mapped[str] = mapped_column(String(255), default='')
    port: Mapped[int | None] = mapped_column(Integer)
    database_name: Mapped[str] = mapped_column(String(200), default='')
    url: Mapped[str] = mapped_column(String(1000), default='')
    username: Mapped[str] = mapped_column(String(200), default='')
    credential_id: Mapped[str | None] = mapped_column(
        ForeignKey('credentials.id', ondelete='SET NULL'),
    )
    schema_name: Mapped[str] = mapped_column(String(200), default='')
    structure_json: Mapped[str] = mapped_column(Text, default='')
    remark: Mapped[str] = mapped_column(String(1000), default='')
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class SemanticModel(Identity, Audit, Base):
    """A named semantic definition over one datasource's introspected tables."""

    __tablename__ = 'aigc_semantic_model'
    __table_args__ = (
        UniqueConstraint(
            'organization_id', 'datasource_id', 'name',
            name='aigc_semantic_model_organization_id_datasource_id_name_key',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    owner_id: Mapped[str | None] = mapped_column(
        ForeignKey('users.id', ondelete='SET NULL'), index=True,
    )
    datasource_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_datasource.id', ondelete='CASCADE'), index=True,
    )
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), index=True)
    # Circular reference kept as a plain column (no FK) so creation order is portable.
    current_revision_id: Mapped[str | None] = mapped_column(String(50))


class SemanticModelRevision(Identity, Base):
    """Append-only definition revision; never updated in place."""

    __tablename__ = 'aigc_semantic_model_revision'
    __table_args__ = (
        UniqueConstraint(
            'semantic_model_id', 'revision_no',
            name='aigc_semantic_model_revision_semantic_model_id_revision_no_key',
        ),
        Index(
            'ix_aigc_semantic_model_revision_org_semantic_model_id',
            'organization_id', 'semantic_model_id',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    semantic_model_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_semantic_model.id', ondelete='CASCADE'), index=True,
    )
    revision_no: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[str] = mapped_column(String(20))
    definition_json: Mapped[str] = mapped_column(Text)
    definition_hash: Mapped[str] = mapped_column(String(64))
    creator: Mapped[str | None] = mapped_column(String(50))
    create_time: Mapped[int] = mapped_column(BigInteger)


class QueryReview(Identity, Audit, Base):
    """A prepared query snapshot. ``requester_id`` doubles as the owner for ACL checks."""

    __tablename__ = 'aigc_query_review'
    __table_args__ = (
        Index('ix_aigc_query_review_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    datasource_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_datasource.id', ondelete='CASCADE'), index=True,
    )
    requester_id: Mapped[str] = mapped_column(String(50), index=True)
    approver_id: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), index=True)
    risk_reasons_json: Mapped[str] = mapped_column(Text)
    sql_template_with_bind_names: Mapped[str] = mapped_column(Text)
    sql_hash: Mapped[str] = mapped_column(String(64))
    bind_params_ciphertext: Mapped[str | None] = mapped_column(Text)
    bind_params_key_version: Mapped[str | None] = mapped_column(String(50))
    approved_hash: Mapped[str | None] = mapped_column(String(64))
    policy_version: Mapped[str | None] = mapped_column(String(100))
    semantic_revision_id: Mapped[str | None] = mapped_column(String(50))
    idempotency_scope: Mapped[str | None] = mapped_column(String(200))
    decision_note: Mapped[str | None] = mapped_column(Text)
    expiry: Mapped[int | None] = mapped_column(BigInteger)

    # The generic resource predicate looks for ``owner_id``; alias it to ``requester_id``.
    owner_id = synonym('requester_id')


class QueryExecution(Identity, Base):
    """Idempotent execution record for an approved review; results are never stored."""

    __tablename__ = 'aigc_query_execution'
    __table_args__ = (
        UniqueConstraint(
            'query_review_id', 'idempotency_key',
            name='aigc_query_execution_query_review_id_idempotency_key_key',
        ),
        Index(
            'ix_aigc_query_execution_organization_id_query_review_id',
            'organization_id', 'query_review_id',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    query_review_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_query_review.id', ondelete='CASCADE'), index=True,
    )
    idempotency_key: Mapped[str] = mapped_column(String(200), index=True)
    approved_hash: Mapped[str] = mapped_column(String(64))
    actor_id: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), index=True)
    started_at: Mapped[int | None] = mapped_column(BigInteger)
    finished_at: Mapped[int | None] = mapped_column(BigInteger)
    row_count: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(100))
    create_time: Mapped[int] = mapped_column(BigInteger)


class DatasourceScopeRule(Identity, Audit, Base):
    """Typed row predicate / column allowlist mapped to a WS10 data scope grant."""

    __tablename__ = 'aigc_datasource_scope_rule'
    __table_args__ = (
        Index(
            'ix_aigc_datasource_scope_rule_organization_id_datasource_id',
            'organization_id', 'datasource_id',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    scope_grant_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_data_scope_grant.id', ondelete='SET NULL'), index=True,
    )
    datasource_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_datasource.id', ondelete='CASCADE'), index=True,
    )
    table_name: Mapped[str] = mapped_column(String(200), index=True)
    allowed_columns_json: Mapped[str] = mapped_column(Text, default='[]')
    row_filter_json: Mapped[str] = mapped_column(Text, default='{}')
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class BusinessConnector(Identity, Audit, Base):
    """A read-only SaaS/ERP data source defined by allowlisted read operations."""

    __tablename__ = 'aigc_business_connector'
    __table_args__ = (
        UniqueConstraint(
            'organization_id', 'name',
            name='aigc_business_connector_organization_id_name_key',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    owner_id: Mapped[str | None] = mapped_column(
        ForeignKey('users.id', ondelete='SET NULL'), index=True,
    )
    name: Mapped[str] = mapped_column(String(200))
    base_url: Mapped[str] = mapped_column(String(1000))
    credential_id: Mapped[str | None] = mapped_column(
        ForeignKey('credentials.id', ondelete='SET NULL'),
    )
    allowed_read_operations_json: Mapped[str] = mapped_column(Text, default='[]')
    semantic_mapping_json: Mapped[str] = mapped_column(Text, default='{}')
    page_config_json: Mapped[str] = mapped_column(Text, default='{}')
    status: Mapped[str] = mapped_column(String(20), index=True)


register_resource('semantic_model', SemanticModel)
register_resource('business_connector', BusinessConnector)
register_resource('query_review', QueryReview)
