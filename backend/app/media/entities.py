"""Media task storage (WS4).

An ``aigc_media_task`` is one durable media generation request (image, OCR or video). It
carries owner and department scope so polling and downloads can be authorized at the resource
level, while the heavy request body is kept in a bounded JSON snapshot
(``request_snapshot``) rather than the shared job payload. A task reaches a single terminal
state; a failure never registers a success artifact.
"""

from sqlalchemy import BigInteger, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity
from app.db import Base

MEDIA_TASK_STATUSES = frozenset({'QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED'})
MEDIA_MODALITIES = frozenset({'IMAGE', 'OCR', 'VIDEO'})


class MediaTask(Identity, Audit, Base):
    __tablename__ = 'aigc_media_task'
    __table_args__ = (
        Index('ix_aigc_media_task_organization_id_id', 'organization_id', 'id'),

        Index('ix_aigc_media_task_owner_status', 'owner_id', 'status'),
        Index('ix_aigc_media_task_job_id', 'job_id'),
    )

    organization_id: Mapped[str] = mapped_column(ForeignKey('organizations.id', ondelete='CASCADE'))
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'))
    department_id: Mapped[str | None] = mapped_column(String(50))
    run_id: Mapped[str | None] = mapped_column(String(50))
    job_id: Mapped[str | None] = mapped_column(String(50))
    provider: Mapped[str] = mapped_column(String(100))
    model: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default='QUEUED')
    request_snapshot: Mapped[str] = mapped_column(Text, default='{}')
    redacted_prompt_hash: Mapped[str | None] = mapped_column(String(64))
    result_file_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_oss.id', ondelete='SET NULL'),
    )
    error_code: Mapped[str | None] = mapped_column(String(100))
    finished_at: Mapped[int | None] = mapped_column(BigInteger)
