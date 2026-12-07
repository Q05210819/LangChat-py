"""Alembic environment: async engine, URL from Settings, never from alembic.ini.

The URL is handed directly to the engine (not via ``config.set_main_option``) so
percent-encoded credentials are not subjected to ConfigParser interpolation, and it is
never logged or printed.
"""

import asyncio
import sys
from logging.config import fileConfig

from alembic import context
from sqlalchemy import event, pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

import app.a2a.entities  # noqa: F401  registers ORM tables for autogenerate/check only
import app.agents.entities  # noqa: F401
import app.analysis.entities  # noqa: F401
import app.auth.entities  # noqa: F401
import app.billing.entities  # noqa: F401
import app.connectors.entities  # noqa: F401
import app.features.entities  # noqa: F401
import app.files.entities  # noqa: F401
import app.governance.entities  # noqa: F401
import app.jobs.entities  # noqa: F401
import app.knowledge.entities  # noqa: F401
import app.mcp.entities  # noqa: F401
import app.media.entities  # noqa: F401
import app.memory.entities  # noqa: F401
import app.models.entities  # noqa: F401
import app.observability.entities  # noqa: F401
import app.prompts.entities  # noqa: F401
import app.runtime.entities  # noqa: F401
import app.sandbox.entities  # noqa: F401
import app.skills.entities  # noqa: F401
import app.tenancy.entities  # noqa: F401
import app.workflows.entities  # noqa: F401
import app.workspace.entities  # noqa: F401
from app.db import Base
from app.schema_drift import include_object
from app.settings import Settings

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Used only by `alembic revision --autogenerate` / `alembic check`. Revisions must define
# their schema explicitly and never call metadata.create_all.
target_metadata = Base.metadata


def _is_sqlite(url: str) -> bool:
    return url.startswith("sqlite")


def _configure(**kwargs) -> None:
    # ``include_object`` hides the intentional non-ORM objects recorded in
    # ``app.schema_drift`` (the LangGraph saver tables/indexes and the full-text expression
    # index) from autogenerate/``check``. Any *unlisted* drift is still reported, so
    # ``alembic check`` stays green for the documented baseline and fails on new drift.
    context.configure(
        target_metadata=target_metadata, include_object=include_object, **kwargs,
    )


def run_migrations_offline(url: str) -> None:
    _configure(
        url=url,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=_is_sqlite(url),
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_sync(connection: Connection) -> None:
    _configure(connection=connection, render_as_batch=connection.dialect.name == "sqlite")
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online(url: str) -> None:
    engine = create_async_engine(url, poolclass=pool.NullPool, hide_parameters=True)
    if _is_sqlite(url):
        # SQLite batch migrations recreate tables; with foreign keys enforced, dropping a
        # parent table would cascade-delete child rows. Keep enforcement off while migrating.
        @event.listens_for(engine.sync_engine, "connect")
        def _disable_foreign_keys(dbapi_connection, _record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=OFF")
            cursor.close()

    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run_sync)
    finally:
        await engine.dispose()


def main() -> None:
    url = Settings().database_url
    if context.is_offline_mode():
        run_migrations_offline(url)
        return
    # psycopg's async driver cannot run on the Windows default Proactor loop.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(run_migrations_online(url), loop_factory=loop_factory)


main()
