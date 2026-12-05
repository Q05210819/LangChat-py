"""Usage projection, billing arithmetic and per-call recording."""

from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import now_ms
from app.models.types import Usage
from app.observability.entities import ModelCall
from app.observability.metrics import inc_counter

AMOUNT_STEP = Decimal('0.000001')


def usage_dict(usage: Usage | None) -> dict[str, int | None] | None:
    if usage is None:
        return None
    return {
        'prompt_tokens': usage.prompt_tokens,
        'completion_tokens': usage.completion_tokens,
        'total_tokens': usage.total_tokens,
    }


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(AMOUNT_STEP, rounding=ROUND_HALF_UP)


def call_amount(
    *,
    billing_type: str | None,
    input_price: Decimal | None,
    output_price: Decimal | None,
    times_price: Decimal | None,
    usage: Usage | None,
) -> Decimal | None:
    """Price one call with the prices snapshotted at call time.

    Unknown usage or missing prices produce ``None`` rather than zero: a call whose
    consumption we could not observe must not look free in cost reports.
    """
    if billing_type == 'TOKEN':
        if usage is None or input_price is None or output_price is None:
            return None
        if usage.prompt_tokens is None or usage.completion_tokens is None:
            return None
        prompt = Decimal(usage.prompt_tokens) * Decimal(input_price)
        completion = Decimal(usage.completion_tokens) * Decimal(output_price)
        return _quantize((prompt + completion) / Decimal(1000))
    if billing_type == 'TIMES':
        if times_price is None:
            return None
        return _quantize(Decimal(times_price))
    return None


def total_amount(amounts: list[Decimal | None], *, row_count: int) -> Decimal | None:
    """Sum known call amounts without mistaking unknown pricing for zero.

    No calls in the window is a real zero. Calls that exist but none of which could be
    priced are unknown, so the total is ``None`` rather than a misleading 0.
    """
    known = [amount for amount in amounts if amount is not None]
    if known:
        return sum(known, Decimal('0'))
    if row_count == 0:
        return Decimal('0')
    return None


def record_model_call(
    db: AsyncSession,
    *,
    run_id: str,
    organization_id: str,
    provider: str,
    model: str,
    usage: Usage | None,
    latency_ms: int,
    status: str,
    model_id: str | None = None,
    model_name: str | None = None,
    call_type: str = 'CHAT',
    scene: str = 'AGENT_CHAT',
    billing_type: str | None = None,
    input_price: Decimal | None = None,
    output_price: Decimal | None = None,
    times_price: Decimal | None = None,
    error_code: str | None = None,
) -> ModelCall:
    amount = call_amount(
        billing_type=billing_type,
        input_price=input_price,
        output_price=output_price,
        times_price=times_price,
        usage=usage,
    )
    row = ModelCall(
        run_id=run_id,
        organization_id=organization_id,
        model_id=model_id,
        model_name=model_name,
        provider=provider,
        model=model,
        call_type=call_type,
        scene=scene,
        prompt_tokens=usage.prompt_tokens if usage else None,
        completion_tokens=usage.completion_tokens if usage else None,
        total_tokens=usage.total_tokens if usage else None,
        latency_ms=latency_ms,
        status=status,
        error_code=error_code,
        billing_type=billing_type,
        input_price=input_price,
        output_price=output_price,
        times_price=times_price,
        amount=amount,
        create_time=now_ms(),
    )
    db.add(row)
    # Low-cardinality provider metrics (5-C). Only the provider name is a label; no
    # tenant, model or run id ever reaches the global aggregate.
    labels = {'provider': provider}
    inc_counter('provider_calls_total', labels)
    if usage is not None and usage.total_tokens is not None:
        inc_counter('provider_tokens_total', labels, amount=float(usage.total_tokens))
    if amount is not None:
        inc_counter(
            'provider_cost_micros_total', labels,
            amount=float(amount) * 1_000_000,
        )
    return row
