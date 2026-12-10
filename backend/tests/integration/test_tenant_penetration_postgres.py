"""Wave 5-E: real-PostgreSQL cross-tenant penetration suite.

Every path in §7 ("no path allows cross-tenant access") is exercised against a *real*
PostgreSQL database migrated with the actual Alembic chain to ``head`` (0033), then
interrogated as a **NOSUPERUSER NOBYPASSRLS** role (a superuser would bypass RLS no
matter what), plus the SQLAlchemy ``Database``/``FileService`` layers.

The database is a throwaway (``pen_<hex>``) built per module: upgrade to 0032, seed two
tenants with synthetic rows via :func:`app.tenancy.drill._seed` (reusing the exact same
fixtures the drill uses, so every tenant table has representative data), upgrade to head
(0033, which backfills ``aigc_checkpoint_thread`` from the seeded runs), grant the
non-superuser role DML, then run the attacks. It is dropped at teardown.

Coverage map (§7):

1. raw SQL read/write/delete across ``users``/``aigc_knowledge``/``aigc_segment_vector``/
   ``aigc_run``/``aigc_security_event`` → 0 rows / rejected;
2. ``session.get`` of ``User``/``KnowledgeBase``/``Job``/``StoredFile`` with the other
   tenant's primary key → ``None``;
3. bulk ORM + Core ``update``/``delete`` → rowcount 0 cross-tenant, correct same-tenant;
4. signed download URLs → 403 for a foreign org / expired / tampered / unknown id;
5. vector isolation on ``aigc_segment_vector``/``aigc_segment_search`` + ``drop_collection``
   drops only the named physical table (Milvus path explicitly skipped, not faked);
6. checkpoint: ``aigc_checkpoint_thread`` RLS enforced; the LangGraph saver tables carry
   **no** RLS policy (documented open item — application path only), never faked;
7. dynamic policy coverage: every tenant table has ``<table>_tenant_isolation``;
8. GUC propagation from the tenant context + default-deny with no context.

When the container is unreachable the module skips; ``LANGNEXA_REQUIRE_PG=1`` turns that
into a hard failure so PR acceptance cannot mistake a missing container for a green run.
"""

import asyncio
import os
import subprocess
import uuid

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import delete, text, update

import app.main  # noqa: F401  registers every ORM table for the mapper registry
from app.api.errors import PlatformError
from app.auth.entities import User
from app.db import Database
from app.files.entities import StoredFile
from app.files.service import FileService
from app.jobs.entities import Job
from app.knowledge import pgvector
from app.knowledge.entities import KnowledgeBase
from app.settings import Settings
from app.tenancy import drill
from app.tenancy.context import reset_context, set_context, tenant_bypass
from app.tenancy.drill import Scale
from tests.integration.test_tenancy_rls_postgres import (
    BACKEND,
    PORT,
    UV,
    _admin,
    require_pg,
)

A_ORG = 'drill-org-0000'
B_ORG = 'drill-org-0001'

# Tables probed by the raw-SQL isolation test (§7.1). All carry organization_id.
RAW_TABLES = ('users', 'aigc_knowledge', 'aigc_segment_vector', 'aigc_run', 'aigc_security_event')

# LangGraph saver tables: created by raw SQL in migration 0014, not ORM models, and not
# given an RLS policy by 0029/0033. They are the documented open item for §7.6.
SAVER_TABLES = ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes', 'checkpoint_migrations')


def _run(coro):
    """Run an async body on a Selector loop (psycopg async needs it on Windows)."""
    if os.name == 'nt':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(coro)


def _admin_conn(database: str):
    return psycopg.connect(
        host='127.0.0.1', port=PORT, user='langnexa', password='langnexa',
        dbname=database, autocommit=True, connect_timeout=3,
    )


def _role_conn(pg):
    return psycopg.connect(**pg['connect'])


def _begin_as(conn, organization_id=None, bypass=False):
    conn.execute('BEGIN')
    if organization_id is not None:
        conn.execute(sql.SQL('SET LOCAL app.organization_id = {}').format(
            sql.Literal(organization_id)))
    if bypass:
        conn.execute("SET LOCAL app.tenant_bypass = 'on'")


def _admin_count(database, table, organization_id):
    conn = _admin_conn(database)
    try:
        return conn.execute(
            f'SELECT count(*) FROM {table} WHERE organization_id = %s', (organization_id,),
        ).fetchone()[0]
    finally:
        conn.close()


def _admin_one(database, query, params=()):
    conn = _admin_conn(database)
    try:
        return conn.execute(query, params).fetchone()
    finally:
        conn.close()


@pytest.fixture(scope='module')
def pg(tmp_path_factory):
    try:
        probe = _admin()
    except psycopg.OperationalError:
        require_pg()
    probe.close()

    suffix = uuid.uuid4().hex[:8]
    database = f'pen_{suffix}'
    role = f'pen_user_{suffix}'
    password = 'pw'
    admin = _admin()
    try:
        admin.execute(f'CREATE DATABASE "{database}"')
        admin.execute(sql.SQL(
            'CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOBYPASSRLS'
        ).format(sql.Identifier(role), sql.Literal(password)))
    finally:
        admin.close()

    url = f'postgresql+psycopg://langnexa:langnexa@127.0.0.1:{PORT}/{database}'
    role_url = f'postgresql+psycopg://{role}:{password}@127.0.0.1:{PORT}/{database}'
    alembic_dir = tmp_path_factory.mktemp('pen')

    def upgrade(revision):
        assert UV is not None, 'uv is required to run the Alembic CLI'
        env = {k: v for k, v in os.environ.items() if not k.startswith('LANGNEXA_')}
        env['LANGNEXA_DATABASE_URL'] = url
        result = subprocess.run(
            [UV, 'run', '--project', str(BACKEND), 'alembic', '-c',
             str(BACKEND / 'alembic.ini'), 'upgrade', revision],
            cwd=alembic_dir, env=env, capture_output=True, text=True, encoding='utf-8',
            errors='replace', timeout=300,
        )
        assert result.returncode == 0, f'alembic upgrade {revision} failed:\n{result.stderr}'

    # 0032 -> seed two tenants -> 0033 (backfills aigc_checkpoint_thread from the runs).
    upgrade('0032_billing_lifecycle')

    seed = psycopg.connect(
        host='127.0.0.1', port=PORT, user='langnexa', password='langnexa', dbname=database,
    )
    try:
        drill._seed(seed, Scale(
            orgs=2, users_per_org=2, knowledge_per_org=1, segments_per_knowledge=2,
            messages_per_org=2, model_calls_per_org=2,
        ))
    finally:
        seed.close()

    upgrade('head')

    admin = _admin(database)
    try:
        admin.execute(sql.SQL('GRANT USAGE, CREATE ON SCHEMA public TO {}').format(
            sql.Identifier(role)))
        admin.execute(sql.SQL(
            'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}'
        ).format(sql.Identifier(role)))
        admin.execute(sql.SQL(
            'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}'
        ).format(sql.Identifier(role)))
    finally:
        admin.close()

    yield dict(
        database=database, role=role, password=password, url=url, role_url=role_url,
        connect=dict(
            host='127.0.0.1', port=PORT, dbname=database, user=role, password=password,
            autocommit=True,
        ),
    )

    admin = _admin()
    try:
        admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        admin.execute(f'DROP ROLE IF EXISTS "{role}"')
    finally:
        admin.close()


def _database(pg):
    return Database(Settings(_env_file=None, database_url=pg['role_url']))


# -- 1. raw SQL isolation -------------------------------------------------------------


@pytest.mark.parametrize('table', RAW_TABLES)
def test_raw_sql_cross_tenant_is_denied(pg, table):
    expected_a = _admin_count(pg['database'], table, A_ORG)
    expected_b = _admin_count(pg['database'], table, B_ORG)
    assert expected_a > 0 and expected_b > 0, f'{table} not seeded for both tenants'

    conn = _role_conn(pg)
    try:
        _begin_as(conn, A_ORG)
        # Org A only ever sees its own rows.
        seen = {row[0] for row in conn.execute(
            f'SELECT DISTINCT organization_id FROM {table}').fetchall()}
        assert seen == {A_ORG}, (table, seen)
        assert conn.execute(
            f'SELECT count(*) FROM {table} WHERE organization_id = %s', (B_ORG,),
        ).fetchone()[0] == 0
        # A no-op write targeting B matches zero rows under RLS.
        assert conn.execute(
            f'UPDATE {table} SET organization_id = organization_id WHERE organization_id = %s',
            (B_ORG,),
        ).rowcount == 0
        assert conn.execute(
            f'DELETE FROM {table} WHERE organization_id = %s', (B_ORG,),
        ).rowcount == 0
        conn.execute('ROLLBACK')

        # A real B row is still there afterwards (nothing leaked across tenants).
        assert _admin_count(pg['database'], table, B_ORG) == expected_b
    finally:
        conn.close()


def test_cross_tenant_insert_into_audit_table_is_rejected(pg):
    conn = _role_conn(pg)
    try:
        _begin_as(conn, A_ORG)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO aigc_security_event (id, organization_id, action, decision, "
                "metadata_json, create_time) VALUES (%s, %s, 'x', 'allow', '{}', 0)",
                (uuid.uuid4().hex, B_ORG),
            )
        conn.execute('ROLLBACK')
    finally:
        conn.close()


# -- 2. ORM session.get with the other tenant's primary key ---------------------------


@pytest.mark.parametrize('model', [User, KnowledgeBase, Job, StoredFile])
def test_session_get_of_foreign_primary_key_returns_none(pg, model):
    other_id = _admin_one(
        pg['database'],
        f'SELECT id FROM {model.__tablename__} WHERE organization_id = %s LIMIT 1',
        (B_ORG,),
    )[0]
    own_id = _admin_one(
        pg['database'],
        f'SELECT id FROM {model.__tablename__} WHERE organization_id = %s LIMIT 1',
        (A_ORG,),
    )[0]

    async def body():
        database = _database(pg)
        try:
            set_context(A_ORG, '')
            async with database.sessions() as db:
                assert await db.get(model, other_id) is None
                assert await db.get(model, own_id) is not None
            reset_context()
        finally:
            await database.close()

    _run(body())


# -- 3. bulk ORM + Core update/delete -------------------------------------------------


def test_bulk_cross_tenant_write_affects_zero_rows_same_tenant_lands(pg):
    async def body():
        database = _database(pg)
        try:
            set_context(A_ORG, '')
            async with database.sessions() as db:
                # ORM-enabled UPDATE / DELETE against B: zero rows.
                assert (await db.execute(
                    update(User).where(User.organization_id == B_ORG)
                    .values(username='hijacked').execution_options(synchronize_session=False),
                )).rowcount == 0
                assert (await db.execute(
                    delete(User).where(User.organization_id == B_ORG)
                    .execution_options(synchronize_session=False),
                )).rowcount == 0
                # Same tenant still writable.
                assert (await db.execute(
                    update(User).where(User.organization_id == A_ORG)
                    .values(real_name='renamed').execution_options(synchronize_session=False),
                )).rowcount >= 1
                await db.rollback()

            async with database.sessions() as db:
                # Core text() UPDATE / DELETE against B: zero rows.
                assert (await db.execute(text(
                    "UPDATE users SET username = 'x' WHERE organization_id = :o"), {'o': B_ORG},
                )).rowcount == 0
                assert (await db.execute(text(
                    'DELETE FROM users WHERE organization_id = :o'), {'o': B_ORG},
                )).rowcount == 0
                await db.rollback()
            reset_context()
        finally:
            await database.close()

    _run(body())
    # B's rows are intact after all the cross-tenant attempts.
    assert _admin_count(pg['database'], 'users', B_ORG) == 2


# -- 4. signed download URLs ----------------------------------------------------------


def test_signed_url_foreign_org_expired_tampered_unknown_are_403(pg):
    file_id, file_org = _admin_one(
        pg['database'],
        "SELECT id, organization_id FROM aigc_oss WHERE organization_id = %s LIMIT 1",
        (A_ORG,),
    )

    async def body():
        settings = Settings(
            _env_file=None, database_url=pg['role_url'], file_signing_secret='pen-secret',
        )
        service = FileService(settings, None)
        database = _database(pg)
        try:
            async with database.sessions() as db:
                now = service.now_ms()
                # Correct organisation: the capability URL resolves the row.
                good = service.signature(file_id, file_org, now + 60_000)
                row = await service.load_signed(db, file_id, now + 60_000, good)
                assert row.id == file_id

                # Signed under the *other* tenant: 403, never unlocks the file.
                foreign = service.signature(file_id, B_ORG, now + 60_000)
                with pytest.raises(PlatformError) as exc:
                    await service.load_signed(db, file_id, now + 60_000, foreign)
                assert exc.value.code == 'FILE_403'

                # Expired: signature over a past expiry → 403.
                expired_ts = now - 1_000
                expired = service.signature(file_id, file_org, expired_ts)
                with pytest.raises(PlatformError) as exc:
                    await service.load_signed(db, file_id, expired_ts, expired)
                assert exc.value.code == 'FILE_403'

                # Tampered signature → 403.
                with pytest.raises(PlatformError) as exc:
                    await service.load_signed(db, file_id, now + 60_000, '00' * 32)
                assert exc.value.code == 'FILE_403'

                # Unknown id gets the same 403 (existence is not probeable).
                with pytest.raises(PlatformError) as exc:
                    await service.load_signed(db, 'file_missing', now + 60_000, good)
                assert exc.value.code == 'FILE_403'
        finally:
            await database.close()

    _run(body())


# -- 5. vector isolation + drop_collection scope --------------------------------------


@pytest.mark.parametrize('table', ['aigc_segment_vector', 'aigc_segment_search'])
def test_vector_rows_are_tenant_isolated(pg, table):
    expected_a = _admin_count(pg['database'], table, A_ORG)
    expected_b = _admin_count(pg['database'], table, B_ORG)
    assert expected_a > 0 and expected_b > 0

    conn = _role_conn(pg)
    try:
        _begin_as(conn, A_ORG)
        assert conn.execute(
            f'SELECT count(*) FROM {table} WHERE organization_id = %s', (B_ORG,),
        ).fetchone()[0] == 0
        assert conn.execute(
            f'SELECT count(*) FROM {table} WHERE organization_id = %s', (A_ORG,),
        ).fetchone()[0] == expected_a
        # DELETE targets only A; B's vectors survive.
        deleted = conn.execute(
            f'DELETE FROM {table} WHERE organization_id = %s', (A_ORG,),
        ).rowcount
        assert deleted == expected_a
        conn.execute('ROLLBACK')
    finally:
        conn.close()
    assert _admin_count(pg['database'], table, B_ORG) == expected_b


def test_drop_collection_only_drops_the_named_physical_table(pg):
    collection_a = f'col_a_{uuid.uuid4().hex[:8]}'
    collection_b = f'col_b_{uuid.uuid4().hex[:8]}'
    conn = _role_conn(pg)
    try:
        for name in (collection_a, collection_b):
            conn.execute(f'CREATE TABLE {name} (segment_id text primary key)')
            conn.execute(f"INSERT INTO {name} VALUES ('s1')")
    finally:
        conn.close()

    async def body():
        database = _database(pg)
        try:
            set_context(A_ORG, '')
            async with database.sessions() as db:
                await pgvector.drop_collection(db, collection_a)
                await db.commit()
            reset_context()
        finally:
            await database.close()

    _run(body())

    conn = _admin_conn(pg['database'])
    try:
        names = {row[0] for row in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'").fetchall()}
    finally:
        conn.close()
    assert collection_a not in names, 'drop_collection must drop A\'s table'
    assert collection_b in names, 'drop_collection must NOT touch B\'s table'


def test_milvus_vector_path_is_skipped_explicitly(pg):  # noqa: ARG001 - uses fixture for context
    pytest.skip(
        'Milvus is not configured in the test environment; the pgvector vector path is '
        'covered above on real PostgreSQL. Run against a Milvus instance to add this leg.'
    )


# -- 6. checkpoint mapping RLS + saver-table open item --------------------------------


def test_checkpoint_thread_mapping_is_tenant_isolated(pg):
    expected_a = _admin_count(pg['database'], 'aigc_checkpoint_thread', A_ORG)
    expected_b = _admin_count(pg['database'], 'aigc_checkpoint_thread', B_ORG)
    assert expected_a > 0 and expected_b > 0, 'runs must have been backfilled into threads'
    conn = _role_conn(pg)
    try:
        _begin_as(conn, A_ORG)
        assert conn.execute(
            'SELECT count(*) FROM aigc_checkpoint_thread WHERE organization_id = %s', (B_ORG,),
        ).fetchone()[0] == 0
        assert conn.execute(
            'SELECT count(*) FROM aigc_checkpoint_thread WHERE organization_id = %s', (A_ORG,),
        ).fetchone()[0] == expected_a
        assert conn.execute(
            'DELETE FROM aigc_checkpoint_thread WHERE organization_id = %s', (B_ORG,),
        ).rowcount == 0
        conn.execute('ROLLBACK')
    finally:
        conn.close()


def test_saver_tables_have_no_rls_policy_documented_open_item(pg):
    """The LangGraph saver tables are not app-owned and carry no tenant RLS.

    ``AsyncPostgresSaver`` manages its own connection and cannot set the tenant GUC, so
    migration 0033 does not (and cannot) RLS-protect them. This is a **known open item**:
    raw SQL against the saver tables is not tenant-isolated; only the application path
    (which resolves a run -> organization via ``aigc_checkpoint_thread`` before touching a
    thread) refuses cross-tenant resumes. We assert the absence honestly here so the gap
    is visible in CI rather than implied to be closed.
    """
    conn = _admin_conn(pg['database'])
    try:
        rows = conn.execute(
            "SELECT policyname FROM pg_policies WHERE tablename = ANY(%s)",
            (list(SAVER_TABLES),),
        ).fetchall()
    finally:
        conn.close()
    assert rows == [], f'saver tables unexpectedly gained RLS: {rows}'


# -- 7. dynamic policy coverage over every tenant table ------------------------------


def test_every_tenant_table_has_an_isolation_policy(pg):
    conn = _admin_conn(pg['database'])
    try:
        tenant_tables = {row[0] for row in conn.execute(
            "SELECT table_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND column_name = 'organization_id' "
            "AND is_nullable = 'NO'"
        ).fetchall()}
        policies = {row[0] for row in conn.execute(
            "SELECT tablename FROM pg_policies WHERE policyname = tablename || '_tenant_isolation'"
        ).fetchall()}
    finally:
        conn.close()
    missing = sorted(tenant_tables - policies)
    assert not missing, f'tenant tables without an RLS policy: {missing}'
    # 76 tables from 0029 + 5 new in 0033 + 1 new in 0036 == 82.
    assert len(tenant_tables) == 82, len(tenant_tables)


# -- 8. GUC propagation + default deny ------------------------------------------------


def test_tenant_context_propagates_to_gucs_and_default_denies(pg):
    async def body():
        database = _database(pg)

        async def gucs():
            async with database.engine.begin() as connection:
                row = (await connection.execute(text(
                    "SELECT current_setting('app.organization_id', true), "
                    "current_setting('app.tenant_bypass', true)"))).one()
            return tuple(row)

        try:
            reset_context()
            plain = await gucs()
            set_context(A_ORG, '')
            scoped = await gucs()
            with tenant_bypass('penetration test: verify bypass GUC'):
                bypass = await gucs()
            reset_context()
            # No context ⇒ default deny: RLS returns zero rows.
            async with database.engine.begin() as connection:
                denied = (await connection.execute(text('SELECT count(*) FROM users'))).scalar()
            return plain, scoped, bypass, denied
        finally:
            await database.close()

    plain, scoped, bypass, denied = _run(body())
    assert plain == ('', 'off')
    assert scoped == (A_ORG, 'off')
    assert bypass == (A_ORG, 'on')
    assert denied == 0
