"""OpenAPI connector, per-operation allowlist and HTTP custom tool entities.

No row in these tables stores a header value or a plaintext token. Connector credentials
are references to encrypted ``credentials`` rows; custom-tool headers are a
``{headerName: credentialId}`` map. Both are resolved through ``CredentialService`` only at
call time.
"""

from sqlalchemy import (
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity
from app.auth.policy import register_resource
from app.db import Base


class OpenApiConnector(Identity, Audit, Base):
    __tablename__ = 'aigc_openapi_connector'
    __table_args__ = (
        Index('ix_aigc_openapi_connector_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    name: Mapped[str] = mapped_column(String(200))
    base_url: Mapped[str] = mapped_column(String(2000))
    # Canonical snapshot of the spec accepted at registration time. Runtime never refetches
    # the remote document; a re-discovery is an explicit user action.
    spec_json: Mapped[str] = mapped_column(Text, default='{}')
    spec_hash: Mapped[str] = mapped_column(String(64), default='')
    credential_id: Mapped[str | None] = mapped_column(
        ForeignKey('credentials.id', ondelete='SET NULL'),
    )
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=30)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(20), default='ACTIVE')


class OpenApiOperation(Identity, Audit, Base):
    """Explicit allowlist row; an operation is callable only when ``enabled`` is true."""

    __tablename__ = 'aigc_openapi_operation'
    __table_args__ = (
        UniqueConstraint('connector_id', 'operation_key'),
        UniqueConstraint('connector_id', 'tool_name'),
        Index(
            'ix_aigc_openapi_operation_organization_id_connector_id',
            'organization_id', 'connector_id',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    connector_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_openapi_connector.id', ondelete='CASCADE'), index=True,
    )
    operation_key: Mapped[str] = mapped_column(String(500))
    operation_id: Mapped[str | None] = mapped_column(String(500))
    http_method: Mapped[str] = mapped_column(String(10))
    path: Mapped[str] = mapped_column(String(2000))
    tool_name: Mapped[str] = mapped_column(String(64))
    schema_hash: Mapped[str] = mapped_column(String(64))
    input_schema_json: Mapped[str] = mapped_column(Text, default='{}')
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    side_effect_class: Mapped[str] = mapped_column(String(10), default='READ')
    approval_required: Mapped[bool] = mapped_column(Boolean, default=False)


class CustomTool(Identity, Audit, Base):
    __tablename__ = 'aigc_custom_tool'
    __table_args__ = (
        Index('ix_aigc_custom_tool_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    http_method: Mapped[str] = mapped_column(String(10), default='GET')
    url_template: Mapped[str] = mapped_column(String(2000))
    parameters_json: Mapped[str] = mapped_column(Text, default='{}')
    # Exactly ``{headerName: credentialId}``. Values are resolved at call time only.
    header_credential_refs_json: Mapped[str] = mapped_column(Text, default='{}')
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=30)
    approval_required: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


register_resource('openapi_connector', OpenApiConnector)
register_resource('custom_tool', CustomTool)
