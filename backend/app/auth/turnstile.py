"""Cloudflare Turnstile server-side verification (SaaS Wave 1-G).

When ``turnstile_secret`` is unset the verifier runs in explicit *dev-permissive* mode: it
accepts every token but logs a warning on each call so the bypass is visible in deployment
logs. Once a secret is configured, an empty/rejected token fails closed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from app.settings import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TurnstileResult:
    success: bool
    reason: str = ''


class TurnstileVerifier:
    def __init__(
        self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        # Injectable transport so tests can stub the Cloudflare endpoint.
        self._transport = transport

    @property
    def configured(self) -> bool:
        return self._settings.turnstile_secret is not None

    async def verify(
        self, token: str | None, remote_ip: str | None = None,
    ) -> TurnstileResult:
        if not self.configured:
            logger.warning(
                'Turnstile secret not configured: accepting token in dev-permissive mode',
            )
            return TurnstileResult(True, 'dev-permissive')
        if not token:
            return TurnstileResult(False, 'missing-token')
        data = {
            'secret': self._settings.turnstile_secret.get_secret_value(),
            'response': token,
        }
        if remote_ip:
            data['remoteip'] = remote_ip
        try:
            async with httpx.AsyncClient(
                timeout=self._settings.turnstile_timeout_seconds,
                transport=self._transport,
            ) as client:
                response = await client.post(self._settings.turnstile_verify_url, data=data)
        except httpx.HTTPError:
            logger.warning('Turnstile verification request failed')
            return TurnstileResult(False, 'verification-error')
        if response.status_code != 200:
            return TurnstileResult(False, 'verification-error')
        try:
            payload = response.json()
        except ValueError:
            return TurnstileResult(False, 'verification-error')
        success = bool(payload.get('success'))
        reason = ','.join(payload.get('error-codes') or []) if not success else ''
        return TurnstileResult(success, reason)
