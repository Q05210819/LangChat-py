"""Agent market visibility and owner-only per-agent usage statistics.

The market applies the same resource predicate as running an agent: a published agent is
listed only when its owner or organization sharing makes it visible. Aggregates expose
counts and dimensions only; prompts, replies and API key secrets never leave the owner.
"""

from decimal import Decimal

from fastapi import APIRouter, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.entities import APP_TYPES, Agent, AgentApiKey
from app.agents.service import AgentService
from app.api.errors import PlatformDTO, PlatformError, ok
from app.auth.data_scope import visible_predicate
from app.auth.principal import Principal
from app.auth.router import DB, Current
from app.observability.entities import ModelCall
from app.observability.service import resolve_window_days, to_ms, window_days_bounds
from app.observability.usage import total_amount
from app.runtime.entities import Run

router = APIRouter(prefix='/api/v1/market', tags=['market'])


class AgentApiKeyUsageDTO(PlatformDTO):
    id: str
    name: str
    call_count: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    unknown_usage_count: int
    error_count: int
    avg_duration: int
    total_amount: Decimal | None = None
    last_call_time: int | None = None


class AgentStatsDTO(PlatformDTO):
    agent_id: str
    window_days: int
    call_count: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    unknown_usage_count: int
    error_count: int
    avg_duration: int
    total_amount: Decimal | None = None
    currency: str = 'CNY'
    last_call_time: int | None = None
    api_keys: list[AgentApiKeyUsageDTO]


def _usage(rows: list[ModelCall]) -> dict:
    durations = [row.latency_ms for row in rows if row.latency_ms is not None]
    prompt = sum(row.prompt_tokens or 0 for row in rows)
    completion = sum(row.completion_tokens or 0 for row in rows)
    return {
        'call_count': len(rows),
        'input_tokens': prompt,
        'output_tokens': completion,
        'total_tokens': sum(row.total_tokens or 0 for row in rows),
        'unknown_usage_count': sum(1 for row in rows if row.total_tokens is None),
        'error_count': sum(1 for row in rows if row.status != 'SUCCESS'),
        'avg_duration': sum(durations) // len(durations) if durations else 0,
        'total_amount': total_amount(
            [row.amount for row in rows], row_count=len(rows),
        ),
        'last_call_time': max((row.create_time for row in rows), default=None),
    }


class MarketService:
    def __init__(self, agents: AgentService):
        self.agents = agents

    async def list_agents(
        self, db: AsyncSession, principal: Principal, app_type: str | None = None,
    ) -> list[Agent]:
        predicate = await visible_predicate(db, Agent, principal, 'use', kind='agent')
        query = select(Agent).where(
            Agent.organization_id == principal.organization_id,
            predicate,
            Agent.status == 'PUBLISHED',
        )
        if app_type:
            query = query.where(Agent.app_type == app_type)
        rows = await db.scalars(
            query.order_by(Agent.create_time.desc(), Agent.id),
        )
        return list(rows)

    async def stats(
        self, db: AsyncSession, principal: Principal, agent_id: str,
        window_days: int | None,
    ) -> AgentStatsDTO:
        agent = await self.agents.load_owned(db, principal, agent_id)
        window = resolve_window_days(window_days)
        first, _ = window_days_bounds(window)
        result = await db.execute(
            select(ModelCall, Run.api_key_id)
            .join(Run, Run.id == ModelCall.run_id)
            .where(
                ModelCall.organization_id == principal.organization_id,
                Run.agent_id == agent.id,
                ModelCall.create_time >= to_ms(first),
            )
        )
        pairs = list(result.all())
        rows = [model_call for model_call, _ in pairs]
        by_key: dict[str | None, list[ModelCall]] = {}
        for model_call, api_key_id in pairs:
            by_key.setdefault(api_key_id, []).append(model_call)

        keys = list(await db.scalars(select(AgentApiKey).where(
            AgentApiKey.agent_id == agent.id,
            AgentApiKey.organization_id == principal.organization_id,
        ).order_by(AgentApiKey.create_time.desc(), AgentApiKey.id)))
        breakdown = []
        for key in keys:
            usage = _usage(by_key.get(key.id, []))
            breakdown.append(AgentApiKeyUsageDTO(
                id=key.id, name=key.name, **usage,
            ))
        breakdown.sort(key=lambda item: (-item.call_count, -(item.last_call_time or 0)))

        overall = _usage(rows)
        return AgentStatsDTO(
            agent_id=agent.id, window_days=window, api_keys=breakdown, **overall,
        )


def service(request: Request) -> MarketService:
    return MarketService(AgentService(request.app.state.settings))


@router.get('/agents')
async def market_agents(
    db: DB,
    current: Current,
    request: Request,
    app_type: str | None = Query(default=None, alias='appType'),
):
    market = service(request)
    normalized = None
    if app_type:
        normalized = app_type.strip().upper()
        if normalized not in APP_TYPES:
            raise PlatformError('COMMON_400', f'未知应用类型 {app_type}', 400)
    rows = await market.list_agents(db, current.principal, normalized)
    return ok([market.agents.dto(row) for row in rows])


@router.get('/agents/{agent_id}/stats')
async def agent_stats(
    agent_id: str,
    db: DB,
    current: Current,
    request: Request,
    window_days: int | None = Query(default=None, alias='windowDays'),
):
    return ok(await service(request).stats(
        db, current.principal, agent_id, window_days,
    ))
