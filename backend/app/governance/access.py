"""Shared access helpers for the governance services."""

from __future__ import annotations

from sqlalchemy import select

from app.api.errors import PlatformError
from app.auth.entities import User
from app.auth.principal import Principal


def require_user(principal: Principal) -> str:
    """Content review, notification read and similar personal actions are user-only."""
    if principal.kind != 'USER' or not principal.user_id:
        raise PlatformError('AUTH_403', '无权限访问', 403)
    return principal.user_id


async def principal_department(db, principal: Principal) -> str | None:
    if principal.kind != 'USER' or not principal.user_id:
        return None
    return await db.scalar(select(User.dept_id).where(User.id == principal.user_id))
