"""Assemble a :class:`JobDispatcher` for a standalone Celery worker (A5).

The API process registers every job handler inside its FastAPI lifespan
(``app.main.create_app``). A Celery worker has no lifespan, so this module rebuilds the
same *heavy-task* handlers against the worker's own engine: knowledge indexing, reparse,
media generation and sandbox execution. Only those kinds are routed to Celery by
:mod:`app.jobs.dispatch`; a workflow run keeps executing in the reconciler, so it is
deliberately not registered here.

Media and sandbox stay gated by their settings flags exactly as on the API side: their
handlers are only registered when the feature is enabled, so a ``media.generate`` /
``sandbox.exec`` job can never be executed by a worker that has the feature switched off.
"""

from __future__ import annotations

from app.files.factory import create_storage
from app.files.service import FileService
from app.governance.content import ContentSafetyService
from app.jobs.dispatch import JobDispatcher
from app.knowledge.indexing import JOB_KIND as INDEX_JOB_KIND
from app.knowledge.indexing import IndexJobHandler
from app.knowledge.reparse import REPARSE_JOB_KIND, ReparseJobHandler
from app.media.service import MEDIA_JOB_KIND, MediaGenerateJobHandler, MediaService
from app.sandbox.service import (
    SANDBOX_JOB_KIND,
    SandboxExecJobHandler,
    SandboxService,
)
from app.settings import Settings
from app.workspace.service import WorkspaceService


def register_heavy_handlers(
    dispatcher: JobDispatcher,
    settings: Settings,
    database,
    *,
    files: FileService,
    media: MediaService | None = None,
    sandbox: SandboxService | None = None,
) -> None:
    """Register the job kinds a Celery worker may execute.

    Shared by ``app.main.create_app`` and :func:`build_worker_dispatcher`, so the API
    process and Celery worker always register the same kinds with identical wiring.
    ``media``/``sandbox`` handlers stay gated by their settings flags, so a job can never
    be executed by a worker with the feature switched off.
    """
    # Late-bound client factory: tests (and operators) may replace
    # ``dispatcher.client_factory`` after startup, as they could before the registry.
    client_factory = lambda: dispatcher.client_factory()  # noqa: E731
    dispatcher.registry.register(
        INDEX_JOB_KIND,
        IndexJobHandler(settings, database, client_factory=client_factory),
    )
    dispatcher.registry.register(
        REPARSE_JOB_KIND,
        ReparseJobHandler(
            settings, database, files.storage,
            client_factory=client_factory,
            # The follow-up index job is itself routed through this dispatcher, so it is
            # enqueued to Celery (when enabled) instead of running in the worker loop.
            schedule=dispatcher.schedule,
        ),
    )
    if settings.media_enabled and media is not None:
        dispatcher.registry.register(
            MEDIA_JOB_KIND, MediaGenerateJobHandler(media),
        )
    if settings.sandbox_enabled and sandbox is not None:
        dispatcher.registry.register(
            SANDBOX_JOB_KIND, SandboxExecJobHandler(sandbox),
        )


def build_worker_dispatcher(settings: Settings, database) -> JobDispatcher:
    """Build a dispatcher registering every kind a Celery worker may execute."""
    dispatcher = JobDispatcher(settings, database)
    files = FileService(settings, create_storage(settings))
    media = sandbox = None
    if settings.media_enabled or settings.sandbox_enabled:
        content = ContentSafetyService(settings, database)
        if settings.media_enabled:
            media = MediaService(settings, database, files, content)
        if settings.sandbox_enabled:
            workspaces = WorkspaceService(settings, files, content)
            sandbox = SandboxService(settings, database, files, workspaces)
    register_heavy_handlers(
        dispatcher, settings, database, files=files, media=media, sandbox=sandbox,
    )
    return dispatcher


__all__ = ['build_worker_dispatcher', 'register_heavy_handlers']
