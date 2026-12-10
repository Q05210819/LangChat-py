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
from app.billing.entities import (
    BILLING_EVENT_PAYMENT_FAILED,
    BILLING_EVENT_SUBSCRIPTION_UPDATED,
    SUB_STATUS_ACTIVE,
    SUB_STATUS_CANCELED,
    SUB_STATUS_PAST_DUE,
)

if TYPE_CHECKING:
    from pydantic import SecretStr

    from app.settings import Settings


class BillingProvider(Protocol):
    """The operations the application needs from a payment provider."""

    name: str

    def create_checkout(
        self, organization_id: str, plan_code: str, *, period_days: int,
        external_ref: str | None = None,
    ) -> dict:
        """Start a checkout and return ``provider``/``externalRef``/``eventType``."""

    def change_plan(
        self, organization_id: str, plan_code: str, *, period_days: int,
    ) -> dict:
        """Change an existing subscription's plan and return the provider reference."""

    def cancel(self, external_ref: str, *, at_period_end: bool = True) -> dict:
        """Cancel a provider subscription, immediately or at the period end."""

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

    def create_checkout(self, *_args, **_kwargs) -> dict:
        self._refuse()

    def change_plan(self, *_args, **_kwargs) -> dict:
        self._refuse()

    def cancel(self, *_args, **_kwargs) -> dict:
        self._refuse()

    def verify_webhook(self, *_args, **_kwargs) -> dict:
        self._refuse()


class FakeBillingProvider:
    """Deterministic local provider: same inputs, same references; HMAC webhooks.

    It intentionally cannot be mistaken for a real processor: it never contacts a
    network, never charges a card and returns synthetic references prefixed ``fake_``.
    """

    name = 'fake'

    def __init__(self, secret: SecretStr | str, currency: str = 'CNY') -> None:
        raw = secret.get_secret_value() if hasattr(secret, 'get_secret_value') else secret
        if not raw:
            raise PlatformError(
                'BILLING_PROVIDER_UNCONFIGURED',
                '计费供应商尚未配置，支付与订阅变更不可用',
                503,
            )
        self._secret = raw.encode('utf-8')
        self.currency = currency

    # -- deterministic references ------------------------------------------

    def _ref(self, *parts: object) -> str:
        digest = hashlib.sha256(':'.join(str(part) for part in parts).encode('utf-8'))
        return f'fake_{digest.hexdigest()[:40]}'

    def create_checkout(
        self, organization_id: str, plan_code: str, *, period_days: int,
        external_ref: str | None = None,
    ) -> dict:
        ref = external_ref or self._ref('checkout', organization_id, plan_code, period_days)
        return {
            'provider': self.name,
            'externalRef': ref,
            'organizationId': organization_id,
            'planCode': plan_code,
            'status': 'PENDING',
            'currency': self.currency,
        }

    def change_plan(
        self, organization_id: str, plan_code: str, *, period_days: int,
    ) -> dict:
        return {
            'provider': self.name,
            'externalRef': self._ref('change', organization_id, plan_code, period_days),
            'organizationId': organization_id,
            'planCode': plan_code,
            'status': SUB_STATUS_ACTIVE,
            'currency': self.currency,
        }

    def cancel(self, external_ref: str, *, at_period_end: bool = True) -> dict:
        return {
            'provider': self.name,
            'externalRef': external_ref,
            'status': SUB_STATUS_CANCELED if not at_period_end else SUB_STATUS_ACTIVE,
            'cancelAtPeriodEnd': at_period_end,
        }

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
        _current = FakeBillingProvider(secret, currency=settings.billing_currency)
    else:
        _current = UnconfiguredBillingProvider()
    return _current


def current_billing_provider() -> BillingProvider:
    return _current


def reset_billing_provider() -> None:
    global _current
    _current = UnconfiguredBillingProvider()


# Event types the webhook path knows how to apply. Kept next to the provider so a new
# provider maps its own names onto the same application verbs.
WEBHOOK_EVENT_STATUS = {
    'invoice.paid': SUB_STATUS_ACTIVE,
    BILLING_EVENT_SUBSCRIPTION_UPDATED: None,
    BILLING_EVENT_PAYMENT_FAILED: SUB_STATUS_PAST_DUE,
    'payment.failed': SUB_STATUS_PAST_DUE,
}