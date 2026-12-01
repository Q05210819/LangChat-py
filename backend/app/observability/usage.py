"""Usage projection and per-call recording."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import now_ms
from app.models.types import Usage
from app.observability.entities import ModelCall


def usage_dict(usage: Usage | None) -> dict[str, int | None] | None:
    if usage is None:
        return None
    return {
        'prompt_tokens': usage.prompt_tokens,
        'completion_tokens': usage.completion_tokens,
        'total_tokens': usage.total_tokens,
    }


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
    error_code: str | None = None,
) -> ModelCall:
    row = ModelCall(
        run_id=run_id,
        organization_id=organization_id,
        provider=provider,
        model=model,
        prompt_tokens=usage.prompt_tokens if usage else None,
        completion_tokens=usage.completion_tokens if usage else None,
        total_tokens=usage.total_tokens if usage else None,
        latency_ms=latency_ms,
        status=status,
        error_code=error_code,
        create_time=now_ms(),
    )
    db.add(row)
    return row
