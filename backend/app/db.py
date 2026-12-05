from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.settings import Settings


class Base(DeclarativeBase):
    pass


class Database:
    """Own an engine per application lifecycle; construction does not connect."""

    def __init__(self, settings: Settings):
        options = {"pool_pre_ping": True, "hide_parameters": True}
        if not settings.database_url.startswith("sqlite"):
            options.update(pool_size=5, max_overflow=5,
                           pool_timeout=settings.health_timeout_seconds)
        self.engine = create_async_engine(settings.database_url, **options)
        if settings.database_url.startswith("sqlite"):
            from sqlalchemy import event

            @event.listens_for(self.engine.sync_engine, "connect")
            def enable_foreign_keys(connection, _):
                cursor = connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()
        else:
            self._install_row_security_hook()
        self.sessions = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )

    def _install_row_security_hook(self) -> None:
        """Propagate the tenant context into PostgreSQL GUCs at transaction start.

        Migration 0029 enables RLS keyed on ``app.organization_id`` and
        ``app.tenant_bypass``. We set both as transaction-local values (the third
        ``set_config`` argument is ``is_local = true``), so they are reset
        automatically at the end of each transaction and never leak between
        pooled connections. This is only installed for non-SQLite (PostgreSQL)
        URLs; SQLite relies solely on the ORM filter.
        """
        from sqlalchemy import event, text

        from app.tenancy.context import current

        # ``begin`` is the connection-level event that fires when a pooled connection
        # actually starts a transaction (``after_begin`` is a Session event and cannot
        # be attached to an Engine). ``AsyncSession.begin()`` begins lazily on the first
        # statement, i.e. after the authentication dependency has set the context.
        @event.listens_for(self.engine.sync_engine, "begin")
        def set_tenant_gucs(connection) -> None:
            ctx = current()
            org = ctx.organization_id if ctx else ""
            bypass = "on" if (ctx and ctx.is_bypass) else "off"
            connection.execute(
                text("SELECT set_config('app.organization_id', :org, true)"),
                {"org": org or ""},
            )
            connection.execute(
                text("SELECT set_config('app.tenant_bypass', :bypass, true)"),
                {"bypass": bypass},
            )

    async def close(self) -> None:
        await self.engine.dispose()
