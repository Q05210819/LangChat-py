"""Outbound email abstraction (SaaS Wave 1-G).

Two backends share one tiny interface:

- ``LogMailer`` records messages in ``outbox`` and writes them to the log. It never
  touches the network, so tests and unconfigured deployments stay fully offline.
- ``SmtpMailer`` delivers through SMTP. It is selected only when ``mail_backend='SMTP'``
  and fails loudly if a required setting is missing rather than silently dropping mail.

Verification and invitation mail both go through this module, so a deployment can swap in
a real provider without touching the signup code.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage

from app.governance.content import redact_text
from app.settings import Settings

logger = logging.getLogger(__name__)


@dataclass
class MailMessage:
    to: str
    subject: str
    body: str = field(repr=False)


class Mailer:
    async def send(self, message: MailMessage) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class LogMailer(Mailer):
    """Log-only mailer: no external calls, keeps an in-memory outbox for assertions."""

    def __init__(self) -> None:
        self.outbox: list[MailMessage] = []

    async def send(self, message: MailMessage) -> None:
        self.outbox.append(message)
        # Bodies carry verification/invitation tokens and signed URLs; logs only ever get
        # the redacted head of the body, never the raw text.
        logger.info(
            'mail (LOG backend) to=%s subject=%s body=%s',
            message.to, message.subject, redact_text(message.body, limit=80),
        )


class SmtpMailer(Mailer):
    def __init__(self, settings: Settings) -> None:
        if not settings.smtp_host:
            raise RuntimeError('mail_backend=SMTP requires LANGCHAT_SMTP_HOST')
        self._settings = settings

    def _deliver(self, message: MailMessage) -> None:
        settings = self._settings
        email = EmailMessage()
        email['From'] = settings.mail_from
        email['To'] = message.to
        email['Subject'] = message.subject
        email.set_content(message.body)
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as server:
            if settings.smtp_use_tls:
                server.starttls()
            if settings.smtp_username:
                password = (
                    settings.smtp_password.get_secret_value()
                    if settings.smtp_password else ''
                )
                server.login(settings.smtp_username, password)
            server.send_message(email)

    async def send(self, message: MailMessage) -> None:
        # smtplib is blocking; keep the event loop responsive.
        await asyncio.to_thread(self._deliver, message)


def create_mailer(settings: Settings) -> Mailer:
    if settings.mail_backend == 'SMTP':
        return SmtpMailer(settings)
    return LogMailer()
