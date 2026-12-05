from dataclasses import dataclass
from typing import Literal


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
