"""Sandbox execution records.

One row records a single attempt to run a restricted Python script inside an isolated
container against a workspace. The image is always selected from a server-side allowlist
(``image_profile``), never accepted from the caller. Container logs are written to a
private ``aigc_oss`` object and only the summary/file id/hash are exposed.
"""

from sqlalchemy import BigInteger, Boolean, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity, now_ms
from app.db import Base

SANDBOX_STATUSES = frozenset({
    'QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'TIMEOUT', 'REJECTED',
})
SANDBOX_LANGUAGES = frozenset({'python'})


class SandboxExecution(Identity, Audit, Base):
    __tablename__ = 'aigc_sandbox_execution'
    __table_args__ = (
        Index('ix_aigc_sandbox_execution_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_workspace.id', ondelete='CASCADE'), index=True,
    )
    run_id: Mapped[str | None] = mapped_column(String(50), index=True)
    job_id: Mapped[str | None] = mapped_column(String(50), index=True)
    image_profile: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default='QUEUED', index=True)
    resource_limits_json: Mapped[str] = mapped_column(Text, default='{}')
    exit_code: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(100))
    logs_file_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_oss.id', ondelete='SET NULL'),
    )
    logs_sha256: Mapped[str | None] = mapped_column(String(64))
    logs_truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    start_time: Mapped[int | None] = mapped_column(BigInteger)
    finish_time: Mapped[int | None] = mapped_column(BigInteger)
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
