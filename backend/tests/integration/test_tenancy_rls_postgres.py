"""PostgreSQL row-level security isolation tests (SaaS Wave 2-A).

These run against a real PostgreSQL container (``langchat-test-pg`` on host port 55432).
A throwaway database is migrated with the actual Alembic chain — including
``0029_tenant_rls`` — and then interrogated as a *non-superuser* role, because a
superuser bypasses RLS regardless of ``FORCE ROW LEVEL SECURITY``.

Proven here:

- every tenant table has a ``{table}_tenant_isolation`` policy;
- with ``app.organization_id`` set, a tenant sees only its own rows;
- cross-tenant UPDATE/DELETE affect zero rows, while the same-tenant write lands;
- with neither ``app.organization_id`` nor ``app.tenant_bypass`` set, the policy denies
  everything (default deny: NULL comparison → NULL → not true);
- an INSERT that plants a foreign ``organization_id`` is rejected by ``WITH CHECK``;
- the transaction-local ``app.tenant_bypass='on'`` GUC restores cross-tenant visibility.

The container is optional: if it is not reachable the tests skip (the SQLite enforcement
suite in ``test_tenancy_enforcement.py`` covers the ORM layer unconditionally).
"""

import os
import shutil
import subprocess
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

BACKEND = Path(__file__).resolve().parents[2]
UV = shutil.which('uv')
PORT = 55432
ADMIN = dict(host='127.0.0.1', port=PORT, user='langchat', password='langchat', dbname='postgres')


def require_pg(reason: str = 'PostgreSQL test container not available at 127.0.0.1:55432'):
    """Skip normally, but fail hard when ``LANGCHAT_REQUIRE_PG=1``.

    PR acceptance runs with ``LANGCHAT_REQUIRE_PG=1`` so a missing container cannot be
    mistaken for a green run; everyday development still skips (the SQLite suites cover
    the same rules without a database container).
    """
    if os.environ.get('LANGCHAT_REQUIRE_PG') == '1':
        pytest.fail(f'{reason} (required: LANGCHAT_REQUIRE_PG=1)')
    pytest.skip(reason)


def _admin(dbname: str = 'postgres'):
    return psycopg.connect(
        **{**ADMIN, 'dbname': dbname}, autocommit=True, connect_timeout=3,
    )


def _alembic(database_url: str, cwd: Path) -> None:
    assert UV is not None, 'uv is required to run the Alembic CLI'
    env = {key: value for key, value in os.environ.items() if not key.startswith('LANGCHAT_')}
    env['LANGCHAT_DATABASE_URL'] = database_url
    result = subprocess.run(
        [UV, 'run', '--project', str(BACKEND), 'alembic', '-c', str(BACKEND / 'alembic.ini'),
         'upgrade', 'head'],
        cwd=cwd, env=env, capture_output=True, text=True, encoding='utf-8',
        errors='replace', timeout=300,
    )
    assert result.returncode == 0, f'alembic upgrade head failed:\n{result.stderr}'


@pytest.fixture(scope='module')
def rls(tmp_path_factory):
    try:
        probe = _admin()
    except psycopg.OperationalError:
        require_pg()
    probe.close()

    suffix = uuid.uuid4().hex[:8]
    database = f'rls_{suffix}'
    role = f'rls_user_{suffix}'
    password = 'pw'
    admin = _admin()
    try:
        admin.execute(f'CREATE DATABASE "{database}"')
        admin.execute(
            sql.SQL('CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOBYPASSRLS').format(
                sql.Identifier(role), sql.Literal(password),
            )
        )
    finally:
        admin.close()

    _alembic(
        f'postgresql+psycopg://langchat:langchat@127.0.0.1:{PORT}/{database}',
        tmp_path_factory.mktemp('alembic'),
    )

    admin = _admin(database)
    try:
        admin.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        admin.execute(
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}"'
        )
        admin.execute(f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}"')
        admin.execute(
            "INSERT INTO organizations (id, name) VALUES ('org-a', 'A'), ('org-b', 'B')"
        )
        admin.execute(
            "INSERT INTO roles (id, organization_id, name, code, builtin, create_time, "
            "update_time) VALUES ('r-a', 'org-a', 'RA', 'RA', false, 0, 0), "
            "('r-b', 'org-b', 'RB', 'RB', false, 0, 0)"
        )
    finally:
        admin.close()

    yield dict(
        database=database, role=role, password=password,
        connect=dict(
            host='127.0.0.1', port=PORT, dbname=database, user=role, password=password,
            autocommit=True,
        ),
    )

    # Teardown: drop the throwaway database and role; termination handles stray sessions.
    admin = _admin()
    try:
        admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        admin.execute(f'DROP ROLE IF EXISTS "{role}"')
    finally:
        admin.close()


@pytest.fixture
def tenant(rls):
    connection = psycopg.connect(**rls['connect'])
    try:
        yield connection
    finally:
        connection.close()


def _begin_as(connection, organization_id=None, bypass=False):
    connection.execute('BEGIN')
    if organization_id is not None:
        connection.execute(
            sql.SQL('SET LOCAL app.organization_id = {}').format(sql.Literal(organization_id))
        )
    if bypass:
        connection.execute("SET LOCAL app.tenant_bypass = 'on'")


def _rollback(connection):
    connection.execute('ROLLBACK')


def _ids(connection):
    return {row[0] for row in connection.execute('SELECT id FROM roles').fetchall()}


def test_every_tenant_table_has_an_isolation_policy(rls):
    admin = _admin(rls['database'])
    try:
        rows = admin.execute(
            'SELECT tablename, policyname FROM pg_policies WHERE policyname LIKE %s',
            ('%_tenant_isolation',),
        ).fetchall()
    finally:
        admin.close()
    policies = dict(rows)
    for table in ('roles', 'users', 'sessions', 'aigc_mcp'):
        assert policies.get(table) == f'{table}_tenant_isolation', table


def test_tenant_sees_only_its_own_rows(tenant):
    _begin_as(tenant, 'org-a')
    assert _ids(tenant) == {'r-a'}
    _rollback(tenant)

    _begin_as(tenant, 'org-b')
    assert _ids(tenant) == {'r-b'}
    _rollback(tenant)


def test_cross_tenant_update_and_delete_affect_zero_rows(tenant):
    _begin_as(tenant, 'org-a')
    updated = tenant.execute("UPDATE roles SET name = 'hijacked' WHERE id = 'r-b'")
    deleted = tenant.execute("DELETE FROM roles WHERE id = 'r-b'")
    assert updated.rowcount == 0
    assert deleted.rowcount == 0
    _rollback(tenant)

    # Same-tenant write proves the policy narrows rather than blocks all writes.
    _begin_as(tenant, 'org-a')
    landed = tenant.execute("UPDATE roles SET name = 'renamed' WHERE id = 'r-a'")
    assert landed.rowcount == 1
    tenant.execute('COMMIT')

    _begin_as(tenant, bypass=True)
    names = dict(tenant.execute('SELECT id, name FROM roles').fetchall())
    _rollback(tenant)
    assert names == {'r-a': 'renamed', 'r-b': 'RB'}


def test_default_deny_when_no_tenant_is_set(tenant):
    _begin_as(tenant)
    assert _ids(tenant) == set()
    assert tenant.execute("UPDATE roles SET name = 'x' WHERE id = 'r-b'").rowcount == 0
    assert tenant.execute("DELETE FROM roles WHERE id = 'r-b'").rowcount == 0
    _rollback(tenant)


def test_cross_tenant_insert_is_rejected(tenant):
    _begin_as(tenant, 'org-a')
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        tenant.execute(
            "INSERT INTO roles (id, organization_id, name, code, builtin, create_time, "
            "update_time) VALUES ('r-c', 'org-b', 'RC', 'RC', false, 0, 0)"
        )
    _rollback(tenant)


def test_bypass_guc_sees_every_tenant(tenant):
    _begin_as(tenant, bypass=True)
    assert _ids(tenant) == {'r-a', 'r-b'}
    _rollback(tenant)


def test_database_propagates_tenant_context_to_gucs(rls):
    """The SQLAlchemy ``Database`` hook must set the RLS GUCs from the context.

    ``app/db.py`` listens for the connection-level ``begin`` event and calls
    ``set_config(..., is_local=true)`` from the current :class:`TenantContext`, so every
    request transaction carries the right ``app.organization_id`` / ``app.tenant_bypass``
    without any per-query plumbing.
    """
    import asyncio

    from sqlalchemy import text

    from app.db import Database
    from app.settings import Settings
    from app.tenancy.context import reset_context, set_context, tenant_bypass

    if os.name == 'nt':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    url = (
        f"postgresql+psycopg://{rls['role']}:{rls['password']}"
        f"@127.0.0.1:{PORT}/{rls['database']}"
    )

    async def gucs(database):
        async with database.engine.begin() as connection:
            row = (await connection.execute(text(
                "SELECT current_setting('app.organization_id', true), "
                "current_setting('app.tenant_bypass', true)"
            ))).one()
        return row

    async def probe():
        database = Database(Settings(_env_file=None, database_url=url))
        try:
            reset_context()
            plain = await gucs(database)
            set_context('org-a', '')
            scoped = await gucs(database)
            with tenant_bypass('test: verify GUC propagation'):
                bypass = await gucs(database)
            reset_context()
            return plain, scoped, bypass
        finally:
            await database.close()

    plain, scoped, bypass = asyncio.run(probe())
    # No context: empty org + bypass off ⇒ RLS default-denies.
    assert tuple(plain) == ('', 'off')
    # A tenant context is propagated verbatim.
    assert tuple(scoped) == ('org-a', 'off')
    # A documented bypass flips the bypass GUC on; the org value is retained but the
    # policy short-circuits on ``app.tenant_bypass`` before it looks at the org.
    assert tuple(bypass) == ('org-a', 'on')