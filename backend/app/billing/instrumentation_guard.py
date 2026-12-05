"""Startup assertion that every provider egress is metered (SaaS Wave 3-B).

Metering is only trustworthy while nothing side-steps the instrumented adapter. This
guard walks ``app/`` at startup and fails the process when:

* a raw ``create_adapter(...)`` call appears outside the adapter factory (the factory
  is the only place that may build an unwrapped adapter), or
* the two services that construct adapters no longer call the instrument wrappers.

It is a structural check, not a sandbox: it catches the realistic regression — someone
adding a new model client path in a hurry — without pretending Python is a capability
system. The application refuses to start on failure, exactly like the tenancy registry
assertion.
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_APP_ROOT = Path(__file__).resolve().parent.parent
_FACTORY = Path(__file__).resolve().parent.parent / 'models' / 'adapters.py'
# Files allowed to call ``create_adapter``: the factory itself, the one service that
# builds an adapter and immediately passes it to ``instrument_adapter`` (verified by
# ``_REQUIRED_WIRING`` below), and the instrument wrappers.
_ALLOWED_CREATE_CALLERS = {
    _FACTORY,
    Path(__file__).resolve().parent.parent / 'models' / 'service.py',
    Path(__file__).resolve().parent / 'adapters.py',
}
_REQUIRED_WIRING = {
    Path(__file__).resolve().parent.parent / 'models' / 'service.py': 'instrument_adapter(',
    Path(__file__).resolve().parent.parent / 'media' / 'service.py': 'instrument_media_adapter(',
}


def _direct_adapter_creations(path: Path) -> list[int]:
    try:
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    except (OSError, SyntaxError):
        return []
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, 'attr', '')
        if name == 'create_adapter':
            lines.append(node.lineno)
    return lines


def violations() -> list[str]:
    problems: list[str] = []
    for path in sorted(_APP_ROOT.rglob('*.py')):
        if path in _ALLOWED_CREATE_CALLERS:
            continue
        for line in _direct_adapter_creations(path):
            rel = path.relative_to(_APP_ROOT.parent)
            problems.append(
                f'{rel}:{line} builds a model adapter without metering; '
                'route it through app.models.service.ModelService.adapter'
            )
    for path, marker in _REQUIRED_WIRING.items():
        try:
            source = path.read_text(encoding='utf-8')
        except OSError:
            problems.append(f'{path.name} is missing; cannot verify metering wiring')
            continue
        if marker not in source:
            rel = path.relative_to(_APP_ROOT.parent)
            problems.append(f'{rel} no longer calls {marker}')
    return problems


def assert_instrumentation() -> None:
    """Raise ``RuntimeError`` if the single metering egress was circumvented."""
    problems = violations()
    if problems:
        raise RuntimeError(
            'Billing metering egress is not guaranteed at startup:\n  - '
            + '\n  - '.join(problems)
        )
    logger.info('Billing instrumentation guard passed')


__all__ = ['assert_instrumentation', 'violations']