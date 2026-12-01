"""Model-call monitoring and real organization explore statistics.

Both reports are org-scoped and built from persisted rows only: no demo numbers, and no
message content — monitor rows carry usage metadata, never prompts or replies.
"""

from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.entities import Agent
from app.auth.entities import User
from app.auth.principal import Principal
from app.observability.entities import ModelCall
from app.observability.schemas import (
    DistributionItemDTO,
    ExploreOverviewDTO,
    ExploreTrendPointDTO,
    ExploreTrendSeriesDTO,
    MetricCardDTO,
    ModelCallOverviewDTO,
    MonitorTrendPointDTO,
    RecentCallDTO,
    TopModelDTO,
)
from app.observability.usage import total_amount
from app.runtime.entities import Message

DEFAULT_WINDOW_DAYS = 7
MAX_WINDOW_DAYS = 90
UNKNOWN_LABEL = '未标注'


def resolve_window_days(value: int | None) -> int:
    if value is None or value <= 0:
        return DEFAULT_WINDOW_DAYS
    return min(value, MAX_WINDOW_DAYS)


def window_days_bounds(days: int) -> tuple[datetime, list[date]]:
    """Return the first instant of the window and every local day in it, inclusive."""
    today = date.today()
    first = today - timedelta(days=days - 1)
    return datetime.combine(first, time.min), [first + timedelta(days=i) for i in range(days)]


def to_ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _day_of(ms: int) -> date:
    return datetime.fromtimestamp(ms / 1000).date()


def _day_label(day: date) -> str:
    return day.strftime('%m-%d')


def format_count(value: int) -> str:
    if value >= 100_000_000:
        return f'{value / 100_000_000:.2f} 亿'
    if value >= 10_000:
        return f'{value / 10_000:.2f} 万'
    return str(value)


def _average(values: list[int]) -> int:
    return sum(values) // len(values) if values else 0


def _is_error(row: ModelCall) -> bool:
    return row.status != 'SUCCESS'


def _distribution(rows: list[ModelCall], attribute: str) -> list[DistributionItemDTO]:
    buckets: dict[str, list[int]] = {}
    for row in rows:
        raw = getattr(row, attribute)
        name = (raw or '').strip() or UNKNOWN_LABEL
        bucket = buckets.setdefault(name, [0, 0])
        bucket[0] += 1
        bucket[1] += row.total_tokens or 0
    items = [
        DistributionItemDTO(name=name, call_count=calls, token_count=tokens)
        for name, (calls, tokens) in buckets.items()
    ]
    return sorted(items, key=lambda item: (-item.call_count, item.name))


def _top_models(rows: list[ModelCall]) -> list[TopModelDTO]:
    buckets: dict[tuple[str | None, str | None], dict] = {}
    for row in rows:
        bucket = buckets.setdefault((row.model_id, row.model_name), {
            'provider': row.provider,
            'calls': 0,
            'tokens': 0,
            'durations': [],
            'errors': 0,
        })
        bucket['calls'] += 1
        bucket['tokens'] += row.total_tokens or 0
        if row.latency_ms is not None:
            bucket['durations'].append(row.latency_ms)
        if _is_error(row):
            bucket['errors'] += 1
    items = [
        TopModelDTO(
            model_id=model_id,
            model_name=model_name,
            provider=values['provider'],
            call_count=values['calls'],
            token_count=values['tokens'],
            avg_duration=_average(values['durations']),
            error_count=values['errors'],
        )
        for (model_id, model_name), values in buckets.items()
    ]
    return sorted(
        items, key=lambda item: (-item.token_count, -item.call_count, item.model_id or ''),
    )[:8]


def _recent_call(row: ModelCall) -> RecentCallDTO:
    return RecentCallDTO(
        id=row.id,
        model_id=row.model_id,
        model_name=row.model_name,
        provider=row.provider,
        model=row.model,
        call_type=row.call_type,
        scene=row.scene,
        prompt_token=row.prompt_tokens,
        completion_token=row.completion_tokens,
        total_token=row.total_tokens,
        duration=row.latency_ms,
        status=row.status,
        error_code=row.error_code,
        amount=row.amount,
        create_time=row.create_time,
    )


def _monitor_metrics(
    call_count: int, total_tokens: int, avg_duration: int, error_count: int,
) -> list[MetricCardDTO]:
    success_rate = 100.0 if call_count == 0 else (call_count - error_count) * 100 / call_count
    return [
        MetricCardDTO(
            label='调用总量', value=format_count(call_count),
            hint='统计窗口内的模型调用次数', tone='primary',
        ),
        MetricCardDTO(
            label='Token 消耗', value=format_count(total_tokens),
            hint='输入与输出 Token 合计', tone='success',
        ),
        MetricCardDTO(
            label='平均耗时', value=f'{avg_duration} ms',
            hint='单次模型调用的平均响应时间', tone='warning',
        ),
        MetricCardDTO(
            label='调用成功率', value=f'{success_rate:.1f}%',
            hint='当前窗口无失败调用' if error_count == 0 else f'失败 {error_count} 次',
            tone='success' if error_count == 0 else 'error',
        ),
    ]


async def monitor_overview(
    db: AsyncSession, principal: Principal, window_days: int | None,
) -> ModelCallOverviewDTO:
    window = resolve_window_days(window_days)
    first, days = window_days_bounds(window)
    rows = list(await db.scalars(select(ModelCall).where(
        ModelCall.organization_id == principal.organization_id,
        ModelCall.create_time >= to_ms(first),
    ).order_by(ModelCall.create_time.desc(), ModelCall.id.desc())))

    call_count = len(rows)
    total_tokens = sum(row.total_tokens or 0 for row in rows)
    unknown_usage_count = sum(1 for row in rows if row.total_tokens is None)
    error_count = sum(1 for row in rows if _is_error(row))
    durations = [row.latency_ms for row in rows if row.latency_ms is not None]
    avg_duration = _average(durations)

    trend = {day: [0, 0] for day in days}
    for row in rows:
        point = trend.get(_day_of(row.create_time))
        if point is not None:
            point[0] += 1
            point[1] += row.total_tokens or 0

    return ModelCallOverviewDTO(
        window_days=window,
        metrics=_monitor_metrics(call_count, total_tokens, avg_duration, error_count),
        call_count=call_count,
        total_tokens=total_tokens,
        error_count=error_count,
        avg_duration=avg_duration,
        unknown_usage_count=unknown_usage_count,
        total_amount=total_amount(
            [row.amount for row in rows], row_count=call_count,
        ),
        trend=[
            MonitorTrendPointDTO(
                date=_day_label(day), call_count=values[0], token_count=values[1],
            )
            for day, values in trend.items()
        ],
        provider_distribution=_distribution(rows, 'provider'),
        call_type_distribution=_distribution(rows, 'call_type'),
        scene_distribution=_distribution(rows, 'scene'),
        top_models=_top_models(rows),
        recent_calls=[_recent_call(row) for row in rows[:10]],
    )


def _delta_hint(current: int, previous: int) -> str:
    delta = current - previous
    if delta == 0:
        return '较前 7 天 持平'
    return f'较前 7 天 {delta:+,}'


def _delta_tone(current: int, previous: int) -> str:
    if current > previous:
        return 'success'
    if current < previous:
        return 'warning'
    return 'primary'


def _token_total(message: Message) -> int:
    return (message.input_token or 0) + (message.output_token or 0)


async def explore_overview(db: AsyncSession, principal: Principal) -> ExploreOverviewDTO:
    organization_id = principal.organization_id
    current_start, days = window_days_bounds(DEFAULT_WINDOW_DAYS)
    previous_start = current_start - timedelta(days=DEFAULT_WINDOW_DAYS)
    current_ms = to_ms(current_start)
    previous_ms = to_ms(previous_start)

    messages = list(await db.scalars(select(Message).where(
        Message.organization_id == organization_id,
        Message.create_time >= previous_ms,
    )))
    current_messages = [item for item in messages if item.create_time >= current_ms]
    previous_messages = [item for item in messages if item.create_time < current_ms]

    users = list(await db.scalars(select(User).where(
        User.organization_id == organization_id,
        User.create_time >= previous_ms,
    )))
    current_users = [item for item in users if item.create_time >= current_ms]
    previous_users = [item for item in users if item.create_time < current_ms]

    statuses = list(await db.scalars(select(Agent.status).where(
        Agent.organization_id == organization_id,
    )))

    message_count = len(current_messages)
    previous_message_count = len(previous_messages)
    token_count = sum(_token_total(item) for item in current_messages)
    previous_token_count = sum(_token_total(item) for item in previous_messages)
    user_count = len(current_users)
    previous_user_count = len(previous_users)
    published_count = sum(1 for status in statuses if status == 'PUBLISHED')

    core_metrics = [
        MetricCardDTO(
            label='消息数量', value=format_count(message_count),
            description='近 7 天消息总量。',
            hint=_delta_hint(message_count, previous_message_count),
            tone=_delta_tone(message_count, previous_message_count),
        ),
        MetricCardDTO(
            label='Token 消耗量', value=format_count(token_count),
            description='近 7 天输入+输出 Token 总量。',
            hint=_delta_hint(token_count, previous_token_count),
            tone=_delta_tone(token_count, previous_token_count),
        ),
        MetricCardDTO(
            label='用户数量', value=format_count(user_count),
            description='近 7 天新增用户数量。',
            hint=_delta_hint(user_count, previous_user_count),
            tone=_delta_tone(user_count, previous_user_count),
        ),
        MetricCardDTO(
            label='应用数量', value=format_count(len(statuses)),
            description='当前已配置智能体应用总数（含草稿与发布）。',
            hint=f'已发布 {published_count}', tone='primary',
        ),
    ]

    message_trend = {day: 0 for day in days}
    token_trend = {day: 0 for day in days}
    for item in current_messages:
        day = _day_of(item.create_time)
        if day in message_trend:
            message_trend[day] += 1
            token_trend[day] += _token_total(item)
    user_trend = {day: 0 for day in days}
    for item in current_users:
        day = _day_of(item.create_time)
        if day in user_trend:
            user_trend[day] += 1

    def series(key: str, label: str, unit: str, values: dict[date, int]):
        return ExploreTrendSeriesDTO(
            key=key, label=label, unit=unit,
            points=[
                ExploreTrendPointDTO(date=_day_label(day), value=values[day])
                for day in days
            ],
        )

    return ExploreOverviewDTO(
        core_metrics=core_metrics,
        trend_series=[
            series('message', '消息量趋势', '条', message_trend),
            series('token', 'Token 消耗趋势', 'tokens', token_trend),
            series('user', '新增用户趋势', '人', user_trend),
        ],
        governance_metrics=[],
        document_metrics=[],
        provider_metrics=[],
        recent_activities=[],
    )
