"""Shared access helpers for the governance services."""

from __future__ import annotations

from sqlalchemy import select

from app.auth.entities import User
from app.auth.principal import Principal


async def principal_department(db, principal: Principal) -> str | None:
    if principal.kind != 'USER' or not principal.user_id:
        return None
    return await db.scalar(select(User.dept_id).where(User.id == principal.user_id))
