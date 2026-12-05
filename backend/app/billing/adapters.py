"""Provider adapters wrapped with usage metering (SaaS Wave 3-B).

These decorators are the *single egress*: the rest of the code base never writes usage
rows, it just calls a wrapped adapter. Every wrapper is transparent when no
:class:`~app.billing.metering.MeteringService` is configured (unit tests that build a
service directly, scripts), so importing and wrapping is always safe.

A model call is recorded as ``model_call = 1`` plus, when the provider reported usage,
one ``token`` event priced from the prices snapshotted on the model row. Both share an
idempotency-key prefix so retirement/retry cannot count the call twice. A call that
raises is still billed as ``model_call = 1`` (providers charge for failed attempts) but
carries no token quantity, because none was observed.
"""

from __future__ import annotations

from decimal import Decimal

from app.billing import metering
from app.billing.entities import (
    METRIC_MODEL_CALL,
    SOURCE_MEDIA_IMAGE,
    SOURCE_MEDIA_OCR,
    SOURCE_MEDIA_VIDEO,
)
from app.models.types import EmbeddingBatch, ModelRequest, Usage

__all__ = ['instrument_adapter', 'instrument_media_adapter']


class InstrumentedModelAdapter:
    """Wrap a ``ModelAdapter`` so its calls land in the usage ledger."""

    def __init__(
        self,
        inner,
        *,
        billing_type: str | None = None,
        input_price: Decimal | None = None,
        output_price: Decimal | None = None,
        times_price: Decimal | None = None,
        model_id: str | None = None,
        model_name: str | None = None,
    ) -> None:
        self._inner = inner
        self._billing_type = billing_type
        self._input_price = input_price
        self._output_price = output_price
        self._times_price = times_price
        self._model_id = model_id
        self._model_name = model_name

    @property
    def provider(self) -> str:
        return getattr(self._inner, 'provider', '')

    def __getattr__(self, name):
        # Any capability the adapter grows later flows through untouched.
        return getattr(self._inner, name)

    async def stream(self, request: ModelRequest):
        usage: Usage | None = None
        error: BaseException | None = None
        completed = False
        try:
            async for chunk in self._inner.stream(request):
                if chunk.type == 'USAGE' and chunk.usage is not None:
                    usage = chunk.usage
                yield chunk
            completed = True
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            error = exc
            raise
        finally:
            if completed or error is not None:
                await self._record(
                    usage=usage,
                    resource_type='model',
                    resource_id=self._model_id or self._model_name,
                )

    async def embed(self, texts) -> EmbeddingBatch:
        try:
            batch = await self._inner.embed(texts)
        except BaseException:  # noqa: BLE001 - re-raised below
            await self._record(
                usage=None,
                resource_type='embedding',
                resource_id=self._model_id or self._model_name,
            )
            raise
        await self._record(
            usage=batch.usage,
            resource_type='embedding',
            resource_id=self._model_id or self._model_name,
        )
        return batch

    async def _record(
        self, *, usage: Usage | None, resource_type: str, resource_id: str | None,
    ) -> None:
        await metering.record_call(
            usage=usage,
            billing_type=self._billing_type,
            input_price=self._input_price,
            output_price=self._output_price,
            times_price=self._times_price,
            resource_type=resource_type,
            resource_id=resource_id,
        )


class InstrumentedMediaAdapter:
    """Wrap a ``MediaAdapter`` and bill successful image/OCR/video submissions.

    ``poll_video`` is a status probe, not a new generation, so it is deliberately not
    metered: polling must never spend the tenant's quota.
    """

    def __init__(self, inner) -> None:
        self._inner = inner

    @property
    def provider(self) -> str:
        return getattr(self._inner, 'provider', '')

    @property
    def capabilities(self):
        return self._inner.capabilities

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def generate_image(self, request, context):
        result = await self._inner.generate_image(request, context)
        await metering.record(
            organization_id=context.organization_id,
            metric=METRIC_MODEL_CALL,
            quantity=1,
            source=SOURCE_MEDIA_IMAGE,
            resource_type='media_task',
            resource_id=request.model_id,
        )
        return result

    async def recognize_image(self, request, context):
        result = await self._inner.recognize_image(request, context)
        await metering.record(
            organization_id=context.organization_id,
            metric=METRIC_MODEL_CALL,
            quantity=1,
            source=SOURCE_MEDIA_OCR,
            resource_type='media_task',
            resource_id=request.model_id,
        )
        return result

    async def submit_video(self, request, context):
        ref = await self._inner.submit_video(request, context)
        await metering.record(
            organization_id=context.organization_id,
            metric=METRIC_MODEL_CALL,
            quantity=1,
            source=SOURCE_MEDIA_VIDEO,
            resource_type='media_task',
            resource_id=getattr(ref, 'task_id', None) or request.idempotency_key,
        )
        return ref

    async def poll_video(self, ref, context):
        return await self._inner.poll_video(ref, context)


def instrument_adapter(adapter, **pricing):
    """Wrap ``adapter`` when metering is configured; otherwise return it unchanged."""
    if metering.current_service() is None:
        return adapter
    return InstrumentedModelAdapter(adapter, **pricing)


def instrument_media_adapter(adapter):
    if metering.current_service() is None:
        return adapter
    return InstrumentedMediaAdapter(adapter)