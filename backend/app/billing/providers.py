"""Billing provider abstraction and its deterministic fake (SaaS Wave 4-B).

No real payment provider is wired in this wave. The interface exists so a deployment can
add Stripe/Paddle later without touching the webhook, lifecycle or reconciliation code,
and so the same tests can drive a scripted provider today.

The default deployment is *unconfigured*: every call raises
``BILLING_PROVIDER_UNCONFIGURED`` (503). That is a fail-closed choice, not a stub — no
code path can accidentally treat a missing credential as a successful payment. The
``fake`` provider is explicit (``LANGNEXA_BILLING_PROVIDER=fake`` plus a webhook secret)
and is exactly what its name says: deterministic local HMAC, no network, no settlement.

Fake webhook signature: lowercase hex HMAC-SHA256 over the raw request body, compared in
constant time. The same ``external_event_id`` replay is deduplicated in the database, so
the signature itself needs no nonce.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import TYPE_CHECKING, Protocol

from app.api.errors import PlatformError

if TYPE_CHECKING:
    from pydantic import SecretStr

    from app.settings import Settings


class BillingProvider(Protocol):
    """The operations the application needs from a payment provider."""

    name: str

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> dict:
        """Verify a delivery's signature and return its decoded event object."""


class UnconfiguredBillingProvider:
    """Fail-closed provider used whenever no provider and secret are configured."""

    name = 'unconfigured'

    @staticmethod
    def _refuse() -> None:
        raise PlatformError(
            'BILLING_PROVIDER_UNCONFIGURED',
            '计费供应商尚未配置，支付与订阅变更不可用',
            503,
        )

    def verify_webhook(self, *_args, **_kwargs) -> dict:
        self._refuse()


class FakeBillingProvider:
    """Deterministic local provider: HMAC webhooks, no network, no settlement.

    It intentionally cannot be mistaken for a real processor: it never contacts a
    network and never charges a card; every delivery is signed with the local secret.
    """

    name = 'fake'

    def __init__(self, secret: SecretStr | str) -> None:
        raw = secret.get_secret_value() if hasattr(secret, 'get_secret_value') else secret
        if not raw:
            raise PlatformError(
                'BILLING_PROVIDER_UNCONFIGURED',
                '计费供应商尚未配置，支付与订阅变更不可用',
                503,
            )
        self._secret = raw.encode('utf-8')

    # -- webhook -----------------------------------------------------------

    def signature(self, raw_body: bytes) -> str:
        return hmac.new(self._secret, raw_body, hashlib.sha256).hexdigest()

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> dict:
        if not signature:
            raise PlatformError('BILLING_SIGNATURE_INVALID', '缺少签名', 401)
        expected = self.signature(raw_body)
        if not hmac.compare_digest(expected, signature.strip().lower()):
            raise PlatformError('BILLING_SIGNATURE_INVALID', '签名校验失败', 401)
        try:
            event = json.loads(raw_body.decode('utf-8'))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PlatformError('BILLING_WEBHOOK_INVALID', 'webhook 报文不是合法 JSON') from exc
        if not isinstance(event, dict):
            raise PlatformError('BILLING_WEBHOOK_INVALID', 'webhook 报文必须是对象')
        for field in ('external_event_id', 'event_type', 'organization_id'):
            if not event.get(field):
                raise PlatformError(
                    'BILLING_WEBHOOK_INVALID', f'webhook 缺少字段 {field}',
                )
        return event


_current: BillingProvider = UnconfiguredBillingProvider()


def configure_billing_provider(settings: Settings) -> BillingProvider:
    """Select the provider from settings; fail closed on an incomplete configuration."""
    global _current
    secret = settings.billing_webhook_secret
    if settings.billing_provider == 'fake' and secret is not None:
        _current = FakeBillingProvider(secret)
    else:
        _current = UnconfiguredBillingProvider()
    return _current


def current_billing_provider() -> BillingProvider:
    return _current


def reset_billing_provider() -> None:
    global _current
    _current = UnconfiguredBillingProvider()