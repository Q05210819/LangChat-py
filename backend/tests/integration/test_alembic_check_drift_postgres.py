"""CD-04: ``alembic check`` is green on the documented baseline and red on new drift.

Against a real PostgreSQL (skipped without the test container), this proves the
``app.schema_drift.include_object`` hook does exactly what the debt item asks:

* at migration head the stock ``alembic check`` exits 0 — the LangGraph saver tables/
  indexes and the ``aigc_segment_search`` expression index no longer masquerade as
  "removed" drift;
* the moment an *unlisted* non-ORM table appears, ``alembic check`` fails and names it,
  so newly-introduced drift cannot slip in unnoticed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path

import psycopg
import pytest

from tests.integration.test_tenancy_rls_postgres import PORT, _admin, require_pg

BACKEND = Path(__file__).resolve().parents[2]
UV = shutil.which('uv')

pytestmark = pytest.mark.skipif(UV is None, reason='uv is required to run the Alembic CLI')


def _alembic(database_url: str, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith('LANGNEXA_')}
    env['LANGNEXA_DATABASE_URL'] = database_url
    return subprocess.run(
        [UV, 'run', '--project', str(BACKEND), 'alembic', '-c', str(BACKEND / 'alembic.ini'),
         *args],
        cwd=cwd, env=env, capture_output=True, text=True, encoding='utf-8',
        errors='replace', timeout=600,
    )


def test_alembic_check_passes_at_head_and_flags_unknown_drift(tmp_path):
    try:
        probe = _admin()
    except psycopg.OperationalError:
        require_pg()
    probe.close()

    database = f'drift_check_{uuid.uuid4().hex[:8]}'
    admin = _admin()
    try:
        admin.execute(f'CREATE DATABASE "{database}"')
    finally:
        admin.close()
    url = f'postgresql+psycopg://langnexa:langnexa@127.0.0.1:{PORT}/{database}'

    try:
        upgrade = _alembic(url, tmp_path, 'upgrade', 'head')
        assert upgrade.returncode == 0, upgrade.stderr

        # Known baseline: the intentional non-ORM objects must NOT be reported.
        clean = _alembic(url, tmp_path, 'check')
        assert clean.returncode == 0, clean.stdout + clean.stderr
        assert 'No new upgrade operations detected' in (clean.stdout + clean.stderr)
        assert 'checkpoints' not in (clean.stdout + clean.stderr)
        assert 'ix_aigc_segment_search_tsv' not in (clean.stdout + clean.stderr)

        # A brand-new, unlisted non-ORM table must fail the check and be named.
        admin = _admin(database)
        try:
            admin.execute('CREATE TABLE totally_unmanaged_drift_marker (id int primary key)')
        finally:
            admin.close()

        dirty = _alembic(url, tmp_path, 'check')
        combined = dirty.stdout + dirty.stderr
        assert dirty.returncode != 0, combined
        assert 'totally_unmanaged_drift_marker' in combined
    finally:
        admin = _admin()
        try:
            admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        finally:
            admin.close()
