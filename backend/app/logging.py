"""Application logging setup.

Uvicorn configures only its own loggers, so ``app.*`` records reach a root logger with no
handlers and are dropped by ``logging.lastResort``. ``configure_logging`` installs one
stdout handler on the ``app`` logger so INFO records (including the ``LogMailer`` line)
are visible in container output. It is called from the FastAPI lifespan, not at import
time, so tests that import the app do not reconfigure global logging.
"""

from __future__ import annotations

import logging
import sys

APP_LOGGER_NAME = 'app'
_HANDLER_MARKER = '_langnexa_app_logging_handler'


class _StdoutHandler(logging.StreamHandler):
    """Stream handler that follows the current ``sys.stdout``.

    Pytest replaces ``sys.stdout`` for every capture; resolving it per record keeps the
    long-lived application handler from holding a stream that a test already closed.
    """

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stdout
        super().emit(record)


def _level_value(level: str) -> int:
    value = logging.getLevelNamesMapping().get(level.strip().upper())
    if value is None:
        raise ValueError(f'unknown log level: {level!r}')
    return value


def configure_logging(level: str = 'INFO') -> logging.Logger:
    """Attach an idempotent stdout handler to the application logger.

    The logger level is updated on every call; an existing handler installed by another
    host (for example pytest's capture) is left alone.
    """
    logger = logging.getLogger(APP_LOGGER_NAME)
    logger.setLevel(_level_value(level))
    if not any(getattr(handler, _HANDLER_MARKER, False) for handler in logger.handlers):
        handler = _StdoutHandler()
        handler.setFormatter(logging.Formatter('%(levelname)s:     %(name)s - %(message)s'))
        setattr(handler, _HANDLER_MARKER, True)
        logger.addHandler(handler)
    return logger


__all__ = ['APP_LOGGER_NAME', 'configure_logging']