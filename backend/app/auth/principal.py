from dataclasses import dataclass
from typing import Literal

from app.api.errors import PlatformError


@dataclass(frozen=True)
class Principal:
    kind: Literal['USER', 'API_KEY']
    subject_id: str
    organization_id: str
    user_id: str | None
    permissions: frozenset[str]
    # Explicit ``kind:action:id`` grants for non-user principals. API keys receive them
    # from their bound agent revision; user principals never use this field.
    grants: frozenset[str] = frozenset()
    # Global account behind a USER principal (from the tenant-bound session).
    account_id: str | None = None


def require_user(principal: Principal, message: str = '无权限访问') -> str:
    """Personal actions are user-only; API keys never inherit their creator's rights."""
    if principal.kind != 'USER' or not principal.user_id:
        raise PlatformError('AUTH_403', message, 403)
    return principal.user_id
