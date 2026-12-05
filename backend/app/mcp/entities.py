"""MCP server configuration.

The row stores connection parameters only. Credentials live in the ``headers`` JSON text
(or in the remote engine configuration) and are never returned by list endpoints; a config
change invalidates any session built from the previous fingerprint.
"""

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity
from app.db import Base


class McpServer(Identity, Audit, Base):
    __tablename__ = 'aigc_mcp'
    __table_args__ = (
        Index('ix_aigc_mcp_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    uuid: Mapped[str | None] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    transport: Mapped[str] = mapped_column(String(20), default='HTTP')
    sse_url: Mapped[str | None] = mapped_column(String(1000))
    headers: Mapped[str | None] = mapped_column(Text)
    mcp_json: Mapped[str | None] = mapped_column(Text)
    docker_image: Mapped[str | None] = mapped_column(String(500))
    docker_host: Mapped[str | None] = mapped_column(String(500))
    site_url: Mapped[str | None] = mapped_column(String(1000))
    cover_url: Mapped[str | None] = mapped_column(String(1000))
    tags: Mapped[str | None] = mapped_column(Text)
    authorized: Mapped[bool] = mapped_column(Boolean, default=False)
    timeout: Mapped[int | None] = mapped_column(Integer)
