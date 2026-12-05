"""ORM tenant-filter enforcement tests (SQLite).

These exercise the fail-closed ``do_orm_execute`` filter directly, without the request
stack: enforcement is flipped on (the legacy suite runs with it off via ``conftest.py``),
then we prove that

- a tenant-model statement with no context raises ``TENANCY_CONTEXT_MISSING`` (HTTP 500);
- a scoped SELECT only sees the active organization;
- a cross-tenant UPDATE/DELETE affects zero rows (while the same-tenant write works);
- an explicit ``tenant_bypass`` sees every tenant (the sanctioned escape hatch);
- every ``tenant_bypass(`` call site in ``app/`` is recorded in ``BYPASS_INVENTORY.md``.

PostgreSQL RLS (the defense-in-depth layer) is covered separately in
``test_tenancy_rls_postgres.py``.
"""

import ast
from pathlib import Path

import pytest
from sqlalchemy import delete, select, update

import app.tenancy.filter as tenancy_filter
from app.api.errors import PlatformError
from app.auth.entities import Organization, Role
from app.auth.seed import seed
from app.db import Base, Database
from app.settings import Settings
from app.tenancy.context import reset_context, tenant_bypass, tenant_scope
from app.tenancy.registry import startup_registration

APP_DIR = Path(__file__).resolve().parents[2] / 'app'
INVENTORY = APP_DIR / 'tenancy' / 'BYPASS_INVENTORY.md'


@pytest.fixture
async def tenant_db(tmp_path):
    """Two organizations, each with one role; enforcement is off during setup only."""
    settings = Settings(
        _env_file=None, database_url=f'sqlite+aiosqlite:///{tmp_path / "tenancy.db"}',
    )
    database = Database(settings)
    startup_registration()
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    with tenant_bypass('test fixture: seed two organizations'):
        async with database.sessions.begin() as db:
            db.add_all([
                Organization(id='org-a', name='A', slug='a'),
                Organization(id='org-b', name='B', slug='b'),
            ])
            await db.flush()
            db.add_all([
                Role(id='role-a', organization_id='org-a', name='RA', code='RA'),
                Role(id='role-b', organization_id='org-b', name='RB', code='RB'),
            ])
    reset_context()
    try:
        yield database
    finally:
        reset_context()
        await database.close()


def _enforce(monkeypatch):
    monkeypatch.setattr(tenancy_filter, 'TENANCY_ENFORCE', True)


async def test_missing_context_raises_tenancy_context_missing(tenant_db, monkeypatch):
    _enforce(monkeypatch)
    reset_context()
    async with tenant_db.sessions() as db:
        with pytest.raises(PlatformError) as exc:
            await db.scalars(select(Role))
    assert exc.value.code == 'TENANCY_CONTEXT_MISSING'
    assert exc.value.http_status == 500


async def test_scoped_select_only_sees_active_organization(tenant_db, monkeypatch):
    _enforce(monkeypatch)
    with tenant_scope('org-a'):
        async with tenant_db.sessions() as db:
            roles = list(await db.scalars(select(Role)))
    assert {role.id for role in roles} == {'role-a'}


async def test_cross_tenant_update_and_delete_affect_zero_rows(tenant_db, monkeypatch):
    _enforce(monkeypatch)
    # Acting as org-a, try to touch org-b's role: both writes must match nothing.
    with tenant_scope('org-a'):
        async with tenant_db.sessions.begin() as db:
            updated = await db.execute(
                update(Role).where(Role.id == 'role-b').values(name='hijacked')
            )
            deleted = await db.execute(delete(Role).where(Role.id == 'role-b'))
    assert updated.rowcount == 0
    assert deleted.rowcount == 0

    # Same-tenant write succeeds (proves the filter narrows rather than blocks).
    with tenant_scope('org-a'):
        async with tenant_db.sessions.begin() as db:
            ok = await db.execute(
                update(Role).where(Role.id == 'role-a').values(name='renamed')
            )
    assert ok.rowcount == 1

    # Verify org-b's role is intact and org-a's change landed, reading with a bypass.
    with tenant_bypass('verification read across tenants'):
        async with tenant_db.sessions() as db:
            roles = {role.id: role.name for role in await db.scalars(select(Role))}
    assert roles == {'role-a': 'renamed', 'role-b': 'RB'}


async def test_explicit_bypass_sees_all_tenants(tenant_db, monkeypatch):
    _enforce(monkeypatch)
    with tenant_bypass('test: cross-tenant read'):
        async with tenant_db.sessions() as db:
            roles = list(await db.scalars(select(Role)))
    assert {role.id for role in roles} == {'role-a', 'role-b'}


async def test_global_models_are_never_filtered_or_rejected(tenant_db, monkeypatch):
    _enforce(monkeypatch)
    reset_context()
    # ``Organization`` has no organization_id, so it is global: no context required.
    async with tenant_db.sessions() as db:
        orgs = list(await db.scalars(select(Organization)))
    assert {org.id for org in orgs} == {'org-a', 'org-b'}


async def test_seed_bootstraps_the_default_organization_under_enforcement(
    tmp_path, monkeypatch,
):
    """The CLI seed path must work with enforcement on (it uses an inventoried bypass)."""
    _enforce(monkeypatch)
    reset_context()
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "seed.db"}',
    )
    database = Database(settings)
    startup_registration()
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        async with database.sessions.begin() as db:
            await seed(db, settings)
        with tenant_scope(settings.default_organization_id):
            async with database.sessions() as db:
                roles = list(await db.scalars(select(Role)))
        assert roles, 'seed should create the default organization roles'
    finally:
        await database.close()


def _calls_tenant_bypass(source: str) -> bool:
    """True only for a real ``tenant_bypass(...)`` call, not a docstring mention."""
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, 'attr', None)
        if name == 'tenant_bypass':
            return True
    return False


def test_every_tenant_bypass_call_site_is_inventoried():
    """Every ``tenant_bypass(`` call in app/ must be recorded in BYPASS_INVENTORY.md."""
    inventory = INVENTORY.read_text(encoding='utf-8')
    missing = []
    for path in APP_DIR.rglob('*.py'):
        if path == APP_DIR / 'tenancy' / 'context.py':
            continue
        if not _calls_tenant_bypass(path.read_text(encoding='utf-8')):
            continue
        rel = path.relative_to(APP_DIR).as_posix()
        if f'`app/{rel}`' not in inventory:
            missing.append(rel)
    assert not missing, f'tenant_bypass sites missing from BYPASS_INVENTORY.md: {missing}'
