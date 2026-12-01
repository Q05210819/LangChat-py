from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Principal:
    kind: Literal['USER', 'API_KEY']
    subject_id: str
    organization_id: str
    user_id: str | None
    permissions: frozenset[str]
