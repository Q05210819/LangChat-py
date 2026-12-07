"""Canonical inventory of intentional, non-ORM schema objects ("known drift").

The repository deliberately contains schema created by raw SQL inside Alembic migrations
that is **not** modelled in the ORM metadata:

  * the LangGraph checkpoint saver tables and their ``thread_id`` indexes
    (``migrations/versions/0014_workflows_runs.py``), whose DDL is owned by the pinned
    ``langgraph-checkpoint-postgres`` schema rather than SQLAlchemy; and
  * the ``aigc_segment_search`` full-text expression index (migration ``0016``), which is
    an expression index SQLAlchemy cannot reflect back into an ORM ``Index``.

A stock ``alembic check`` diffs ORM metadata against the live database and therefore
*always* reports these objects as ``removed``. Two things depend on this single list:

* ``migrations/env.py`` passes :func:`include_object` to Alembic so autogenerate/``check``
  ignore exactly these objects — ``alembic check`` then exits 0 on a clean head while any
  *new*, unlisted drift still surfaces (and fails the check);
* ``app/tenancy/drill.py`` uses :data:`KNOWN_PREEXISTING_DRIFT` to assert the migration
  drill introduces no drift beyond this documented baseline.

Adding schema outside the ORM is a deliberate design choice; when you do it, add the
object here **and** explain why in a migration comment. Never widen this set to silence a
diff you did not intend.
"""

from __future__ import annotations

# Tables created by raw SQL in a migration but intentionally absent from ORM metadata.
KNOWN_DRIFT_TABLES: frozenset[str] = frozenset({
    "checkpoint_migrations",
    "checkpoints",
    "checkpoint_writes",
    "checkpoint_blobs",
})

# Indexes created by raw SQL that have no ORM ``Index`` counterpart.
KNOWN_DRIFT_INDEXES: frozenset[str] = frozenset({
    "checkpoints_thread_id_idx",
    "checkpoint_writes_thread_id_idx",
    "checkpoint_blobs_thread_id_idx",
    "ix_aigc_segment_search_tsv",
})

# The exact ``(verb, kind, name)`` tuples a stock ``alembic check`` emits for the objects
# above: they exist in the database but not in the ORM, so they show up as "removed".
KNOWN_PREEXISTING_DRIFT: frozenset[tuple[str, str, str]] = frozenset(
    {("removed", "table", name) for name in KNOWN_DRIFT_TABLES}
    | {("removed", "index", name) for name in KNOWN_DRIFT_INDEXES}
)


def include_object(
    object_, name: str | None, type_: str, reflected: bool, compare_to,
) -> bool:
    """Alembic ``include_object`` hook: hide known non-ORM objects from autogenerate.

    Returns ``False`` only for objects that *exist in the database* (``reflected``) but
    have *no ORM counterpart* (``compare_to is None``) **and** whose name is on the known
    list. Anything else — most importantly a brand-new table/index with an unlisted name —
    is returned ``True`` so ``alembic check`` still flags it.
    """
    if not reflected or compare_to is not None:
        return True
    if type_ == "table" and name in KNOWN_DRIFT_TABLES:
        return False
    if type_ == "index" and name in KNOWN_DRIFT_INDEXES:
        return False
    return True


def unexpected_drift(
    reported: set[tuple[str, str, str]],
) -> set[tuple[str, str, str]]:
    """Return the reported autogenerate ops that are *not* part of the known baseline."""
    return set(reported) - KNOWN_PREEXISTING_DRIFT
