"""Retention for durable workflow artifacts.

Runs are kept for audit, but their bulk — persisted events and LangGraph checkpoints —
must not grow without bound. This module implements the deletion half of the retention
policy from the phase-2 plan (§WS3):

* terminal run events older than ``run_event_retention_seconds`` (default 90 days);
* checkpoint references of terminal runs older than
  ``workflow_checkpoint_retention_seconds`` (default 7 days).

Deletion of the referenced rows in the LangGraph checkpoint tables is the saver's
concern; when a ``RunCheckpointRef`` row is dropped the resume endpoint already refuses
to resume (``RUN_NOT_RESUMABLE``), and the events endpoint reports the explicit
``RUN_EVENTS_EXPIRED`` gap instead of silently returning a partial stream.

The function is intentionally a plain coroutine rather than a registered job kind: this
slice does not own the scheduling infrastructure (WS9). Operators should invoke it from
their scheduler (Celery beat / cron) once per hour or day; the call is idempotent and
safe to run concurrently, because it only deletes rows strictly older than the cutoffs.
"""

from sqlalchemy import delete, select

from app.auth.entities import now_ms
from app.db import Database
from app.runtime.entities import Run, RunCheckpointRef, RunEventRow
from app.settings import Settings

TERMINAL_RUN_STATUSES = ('COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED', 'TIMEOUT')


async def cleanup_expired(database: Database, settings: Settings) -> dict[str, int]:
    """Delete expired events and checkpoint references for terminal runs.

    Returns a small report ``{events, checkpoints}`` with the number of deleted rows so a
    scheduler can log it. Not wired to a timer here; see the module docstring.
    """
    now = now_ms()
    event_cutoff = now - settings.run_event_retention_seconds * 1000
    checkpoint_cutoff = now - settings.workflow_checkpoint_retention_seconds * 1000

    async with database.sessions.begin() as db:
        terminal = select(Run.id).where(Run.status.in_(TERMINAL_RUN_STATUSES))
        events = await db.execute(delete(RunEventRow).where(
            RunEventRow.run_id.in_(terminal),
            RunEventRow.create_time < event_cutoff,
        ))
        checkpoints = await db.execute(delete(RunCheckpointRef).where(
            RunCheckpointRef.run_id.in_(terminal),
            RunCheckpointRef.updated_at < checkpoint_cutoff,
        ))
        return {
            'events': events.rowcount or 0,
            'checkpoints': checkpoints.rowcount or 0,
        }
