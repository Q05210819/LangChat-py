"""Application logging startup regressions.

Uvicorn configures only its own loggers. These tests pin the handler that makes ``app.*``
INFO records, including the ``LogMailer`` line, visible in container output.
"""

import logging

import pytest

from app.logging import APP_LOGGER_NAME, configure_logging
from app.mailer import LogMailer, MailMessage


@pytest.fixture
def app_logger():
    logger = logging.getLogger(APP_LOGGER_NAME)
    handlers = list(logger.handlers)
    level = logger.level
    logger.handlers.clear()
    try:
        yield logger
    finally:
        logger.handlers.clear()
        logger.handlers.extend(handlers)
        logger.setLevel(level)


async def test_log_mailer_info_is_emitted_to_stdout(app_logger, capsys):
    configure_logging('INFO')
    await LogMailer().send(MailMessage(
        to='user@example.com',
        subject='Verify your email',
        body='verification link: https://app.example.com/verify?ticket=example',
    ))

    output = capsys.readouterr().out
    assert 'mail (LOG backend)' in output
    assert 'to=user@example.com subject=Verify your email' in output


def test_configure_logging_twice_keeps_one_handler(app_logger):
    configure_logging('INFO')
    configure_logging('WARNING')

    assert len(app_logger.handlers) == 1
    assert app_logger.level == logging.WARNING