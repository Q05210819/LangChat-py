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
        self.sessions = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )

    async def close(self) -> None:
        await self.engine.dispose()
