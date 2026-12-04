"""Durable job handler for media video generation (WS4).

The handler defers to :meth:`MediaService.run_video_job`, which claims the lease, submits the
provider job and polls it to a single terminal state. It is only registered when
``media_enabled`` is on, so a ``media.generate`` job can never be dispatched while media is
disabled.
"""

from __future__ import annotations

from app.jobs.registry import JobContext, JobResult
from app.media.service import MediaService


class MediaGenerateJobHandler:
    def __init__(self, service: MediaService):
        self.service = service

    async def __call__(self, context: JobContext, database) -> JobResult:
        return await self.service.run_video_job(context)
