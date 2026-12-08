#!/usr/bin/env python3
"""Entry point for the deployment backup CLI.

The implementation lives in ``backend/app/backup`` so it is importable by tests and can
reuse the application's dependencies. This shim exists so operators can invoke it from the
repository root without knowing the backend package layout::

    cd backend && uv run python ../deploy/backup.py backup
    cd backend && uv run python ../deploy/backup.py drill --latest

Run it from ``backend/`` (not the repository root) so ``uv`` resolves the backend project
and ``.env`` is read from the same directory the service uses.
"""

from __future__ import annotations

import sys
from pathlib import Path


def _bootstrap() -> None:
    backend = Path(__file__).resolve().parents[1] / 'backend'
    if not (backend / 'app' / 'backup' / 'cli.py').is_file():
        raise SystemExit(f'找不到 backend 应用目录：{backend}')
    sys.path.insert(0, str(backend))


def main() -> int:
    _bootstrap()
    from app.backup.cli import main as cli_main

    return cli_main()


if __name__ == '__main__':
    raise SystemExit(main())