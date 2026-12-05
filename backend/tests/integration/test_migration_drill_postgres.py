"""Wave 5-E: execute the migration drill end-to-end against real PostgreSQL.

Runs ``python -m app.tenancy.drill --scale small`` in a subprocess exactly the way an
operator would. The drill builds a throwaway ``langchat_drill_*`` database, migrates
0032 -> seed -> head, downgrades back to 0032, re-upgrades, and asserts row counts,
schema shape, RLS coverage and ``alembic check`` stability at each waypoint, then drops
the scratch database.

Skipped when the test container is unreachable; ``LANGCHAT_REQUIRE_PG=1`` turns that
skip into a failure. The manual ``--scale medium`` timing attached to the PR report is
run by hand against the same container (the drill's ``--orgs``/``--users-per-org`` ...
knobs make the larger scale explicit and on request only).
"""

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import psycopg

from tests.integration.test_tenancy_rls_postgres import PORT, _admin, require_pg

BACKEND = Path(__file__).resolve().parents[2]


def test_small_scale_migration_drill_passes():
    try:
        probe = _admin()
    except psycopg.OperationalError:
        require_pg()
    probe.close()

    uv = shutil.which('uv')
    assert uv is not None, 'uv is required to run the drill'

    database = f'langchat_drill_test_{uuid.uuid4().hex[:8]}'
    url = f'postgresql+psycopg://langchat:langchat@127.0.0.1:{PORT}/{database}'
    env = {key: value for key, value in os.environ.items() if not key.startswith('LANGCHAT_')}
    # Deliberately leave LANGCHAT_DATABASE_URL unset: the drill refuses to run when its
    # target equals the *configured* database, and it injects the URL into the Alembic
    # subprocesses itself.

    try:
        result = subprocess.run(
            [uv, 'run', '--project', str(BACKEND), 'python', '-m', 'app.tenancy.drill',
             '--database-url', url, '--scale', 'small'],
            cwd=str(BACKEND), env=env, capture_output=True, text=True, encoding='utf-8',
            errors='replace', timeout=900,
        )
        assert result.returncode == 0, (
            f'drill exited {result.returncode}\nstdout:\n{result.stdout}\n'
            f'stderr:\n{result.stderr}'
        )
        report = json.loads(result.stdout)
        assert report['passed'] is True, report
        assert report['scale'] == 'small'
        assert report['seededRows'] > 0
        assert report['schema']['problems'] == []
        assert report['schema']['newTables'] == 5
        assert report['schema']['tenantTables'] == 81
        assert report['schema']['rlsPolicies'] == 81
        assert report['alembicCheck'] == 'stable'
        # The drill drops its own scratch database unless --keep is passed.
        admin = _admin()
        try:
            exists = admin.execute(
                'SELECT 1 FROM pg_database WHERE datname = %s', (database,),
            ).fetchone()
        finally:
            admin.close()
        assert exists is None, 'drill must drop its scratch database by default'
    finally:
        admin = _admin()
        try:
            admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        finally:
            admin.close()