"""Tenant context and bypass for ORM filtering.

TenantContext carries the current organization and account (the global user).
The ContextVar is set by request middleware after authentication and cleared
when the request ends. Code that must run without tenant filtering can
temporarily bypass it via `bypass_tenancy()`.

This module runs in 'shadow' mode (TENANCY_ENFORCE = False) initially:
filters log what they would apply but do not rewrite queries. The log warns
developers about missing organization_id constraints.
"""
from contextvars import ContextVar
from typing import NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession


class TenantContext(NamedTuple):
    """Current tenant information derived from the authenticated principal."""
    organization_id: str
    account_id: str
    is_bypass: bool = False


# Global context variable, default None when outside any request.
_current_context: ContextVar[TenantContext | None] = ContextVar(
    "_tenant_context", default=None
)


def current() -> TenantContext | None:
    """Return the current tenant context, if one is set."""
    return _current_context.get()


def set_context(organization_id: str, account_id: str) -> None:
    """Set the tenant context for the current async flow.

    Must be called before any database operations that should be scoped.
    """
    _current_context.set(TenantContext(organization_id, account_id))


def reset_context() -> None:
    """Clear the tenant context."""
    _current_context.set(None)


def bypass_tenancy(db: AsyncSession | None = None) -> None:
    """Temporarily mark the current (or upcoming) operations as tenant‑bypassed.

    If called while a context is already set, that context's ``is_bypass``
    flag becomes True for the remainder of its lifetime. If called before any
    context exists (e.g., in a background job), the next ``set_context`` will
    start a bypassed context.

    For a local bypass around a single block, use ``with bypass_block():``
    instead of this global toggle.
    """
    ctx = _current_context.get()
    if ctx is None:
        # No context yet; the upcoming context will be born bypassed.
        # We cannot set a bypassed context here because we lack org/account.
        # Store a sentinel that the next set_context will read.
        _current_context.set(TenantContext("", "", is_bypass=True))
    else:
        # Switch the existing context to bypass mode.
        _current_context.set(ctx._replace(is_bypass=True))


class _BypassBlock:
    """Context manager that temporarily bypasses tenant filtering."""
    def __init__(self, db: AsyncSession | None = None):
        self.db = db
        self._original: TenantContext | None = None

    async def __aenter__(self):
        ctx = _current_context.get()
        if ctx is None:
            raise RuntimeError(
                "bypass_block() requires an active tenant context; "
                "call set_context() first or use bypass_tenancy(db) "
                "for global bypass"
            )
        self._original = ctx
        _current_context.set(ctx._replace(is_bypass=True))
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self._original is not None:
            _current_context.set(self._original)


def bypass_block(db: AsyncSession | None = None) -> _BypassBlock:
    """Context manager that temporarily disables tenant filtering.

    Example:
        async with bypass_block(db):
            await db.execute(delete(User).where(...))

    The caller must already have a tenant context set; the block temporarily
    flips its ``is_bypass`` flag to True and restores it afterward.
    """
    return _BypassBlock(db)