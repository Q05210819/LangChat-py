"""Resolve the live Alembic head from the checked-in script directory.

The old ``app.tenancy.export.ALEMBIC_REVISION`` was a hand-written string that went stale
(``0033`` while head was ``0035``). Reading the head from the actual ``migrations`` tree
means an export or backup manifest always names the revision the code will migrate to.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from alembic.script import ScriptDirectory

BACKEND_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = BACKEND_ROOT / 'migrations'


class AlembicHeadError(RuntimeError):
    """The script directory is missing, empty or has diverged beyond one head."""


@lru_cache(maxsize=4)
def alembic_head(script_dir: str | None = None) -> str:
    """Return the single current head revision id (or ``a,b`` if heads diverged).

    A diverged history (two heads) is reported as the comma-joined sorted list rather than
    silently picking one: a deployment in that state needs an explicit merge migration,
    and the value is still stable for manifest/verify comparisons.
    """
    directory = Path(script_dir) if script_dir else MIGRATIONS_DIR
    if not directory.is_dir():
        raise AlembicHeadError(f'Alembic migrations 目录不存在：{directory}')
    try:
        script = ScriptDirectory(str(directory))
        heads = tuple(sorted(script.get_heads()))
    except Exception as exc:  # alembic raises several unrelated exception types
        raise AlembicHeadError(f'无法读取 Alembic head：{directory}') from exc
    if not heads:
        raise AlembicHeadError(f'Alembic migrations 目录没有任何 revision：{directory}')
    return ','.join(heads)


__all__ = ['AlembicHeadError', 'BACKEND_ROOT', 'MIGRATIONS_DIR', 'alembic_head']