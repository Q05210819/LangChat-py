"""Tenant context and bypass for ORM filtering.

TenantContext carries the current organization and account (the global user).
The ContextVar is set by request middleware after authentication and cleared
when the request ends. Code that must run without tenant filtering can
temporarily bypass it via `tenant_bypass()` or `tenant_scope()`.

This module runs in 'shadow' mode (TENANCY_ENFORCE = False) initially:
filters log what they would apply but do not rewrite queries. The log warns
developers about missing organization_id constraints.
"""
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import NamedTuple

logger = logging.getLogger(__name__)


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


@contextmanager
def tenant_bypass(reason: str) -> Iterator[None]:
    """Run a block as an explicit platform-level, cross-tenant operation.

    This does not need an active tenant context, so it fits process-level work
    (startup recovery, migrations, seed). ``reason`` is logged so every
    cross-tenant statement has an auditable justification. The previous
    context (or its absence) is restored on exit.
    """
    if not reason:
        raise ValueError('tenant_bypass() requires a reason')
    ctx = _current_context.get()
    bypassed = ctx._replace(is_bypass=True) if ctx else TenantContext('', '', is_bypass=True)
    token = _current_context.set(bypassed)
    logger.info('tenant bypass: %s', reason)
    try:
        yield
    finally:
        _current_context.reset(token)


@contextmanager
def tenant_scope(organization_id: str, account_id: str = '') -> Iterator[None]:
    """Run a block under one tenant, e.g. a worker executing that tenant's job.

    Background work has no account behind it, so ``account_id`` defaults to
    empty. The previous context is restored on exit.
    """
    if not organization_id:
        raise ValueError('tenant_scope() requires an organization_id')
    token = _current_context.set(TenantContext(organization_id, account_id))
    try:
        yield
    finally:
        _current_context.reset(token)