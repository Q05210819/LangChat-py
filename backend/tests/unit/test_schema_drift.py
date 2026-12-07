"""CD-04: the known-drift inventory is exact, honest, and narrowly scoped.

Pure-Python guards (no database) for :mod:`app.schema_drift`, the single source of truth
shared by ``migrations/env.py`` and the migration drill:

* the set is exactly the four LangGraph saver tables + their three ``thread_id`` indexes
  + the ``aigc_segment_search`` full-text index, all reported as ``removed``;
* none of those names is (or silently becomes) an ORM-mapped table/index — otherwise the
  ``include_object`` hook could hide real drift;
* ``include_object`` hides only reflected, unmodelled, *listed* objects and lets
  everything else (new tables, newly-modelled known names, added columns) through.
"""

from __future__ import annotations

import importlib

from app import schema_drift
from app.db import Base

# Populate ``Base.metadata`` with every production ORM module (same list the migration
# tests use) so the "is this an ORM object?" checks are meaningful.
ORM_MODULES = (
    'app.auth.entities', 'app.files.entities', 'app.models.entities',
    'app.knowledge.entities', 'app.jobs.entities', 'app.agents.entities',
    'app.runtime.entities', 'app.observability.entities', 'app.skills.entities',
    'app.mcp.entities', 'app.analysis.entities', 'app.prompts.entities',
    'app.workflows.entities', 'app.connectors.entities', 'app.a2a.entities',
    'app.memory.entities', 'app.governance.entities', 'app.workspace.entities',
    'app.sandbox.entities', 'app.media.entities', 'app.features.entities',
    'app.billing.entities', 'app.tenancy.entities',
)

for _module in ORM_MODULES:
    importlib.import_module(_module)


def test_known_drift_inventory_matches_design():
    assert schema_drift.KNOWN_DRIFT_TABLES == {
        'checkpoint_migrations', 'checkpoints', 'checkpoint_writes', 'checkpoint_blobs',
    }
    assert schema_drift.KNOWN_DRIFT_INDEXES == {
        'checkpoints_thread_id_idx', 'checkpoint_writes_thread_id_idx',
        'checkpoint_blobs_thread_id_idx', 'ix_aigc_segment_search_tsv',
    }
    assert len(schema_drift.KNOWN_PREEXISTING_DRIFT) == 8
    assert {verb for verb, _kind, _name in schema_drift.KNOWN_PREEXISTING_DRIFT} == {'removed'}
    assert (
        {name for verb, kind, name in schema_drift.KNOWN_PREEXISTING_DRIFT if kind == 'table'}
        == set(schema_drift.KNOWN_DRIFT_TABLES)
    )


def test_known_drift_names_are_not_orm_objects():
    # A known-drift table that later gains an ORM model would make include_object hide a
    # *real* comparison; the set must be pruned instead. Guard against that drift.
    for name in schema_drift.KNOWN_DRIFT_TABLES:
        assert name not in Base.metadata.tables, (
            f'{name!r} is now ORM-mapped but still listed as known non-ORM drift'
        )
    orm_index_names = {
        index.name
        for table in Base.metadata.tables.values()
        for index in table.indexes
        if index.name
    }
    for name in schema_drift.KNOWN_DRIFT_INDEXES:
        assert name not in orm_index_names, (
            f'{name!r} is now an ORM index but still listed as known non-ORM drift'
        )


def test_include_object_hides_only_listed_reflected_unmodelled_objects():
    inc = schema_drift.include_object
    # Listed + reflected + unmodelled -> hidden.
    assert inc(None, 'checkpoints', 'table', True, None) is False
    assert inc(None, 'checkpoint_blobs', 'table', True, None) is False
    assert inc(None, 'ix_aigc_segment_search_tsv', 'index', True, None) is False
    # Unlisted reflected table -> surfaced (so new drift alerts).
    assert inc(None, 'brand_new_table', 'table', True, None) is True
    # Listed name but now has an ORM model -> must NOT be hidden.
    assert inc(None, 'checkpoints', 'table', True, object()) is True
    # Objects being added (not reflected from DB) are never hidden.
    assert inc(None, 'checkpoints', 'table', False, None) is True
    # A column that happens to share a known table's name is not the table.
    assert inc(None, 'checkpoints', 'column', True, None) is True


def test_unexpected_drift_classification():
    assert schema_drift.unexpected_drift(set(schema_drift.KNOWN_PREEXISTING_DRIFT)) == set()
    extra = ('removed', 'table', 'mystery_table')
    reported = set(schema_drift.KNOWN_PREEXISTING_DRIFT) | {extra}
    assert schema_drift.unexpected_drift(reported) == {extra}
