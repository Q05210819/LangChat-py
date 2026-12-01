"""Wire shapes for the monitor and explore overview endpoints."""

from decimal import Decimal

from pydantic import ConfigDict
from pydantic.alias_generators import to_camel

from app.api.errors import PlatformDTO


class ObservabilityDTO(PlatformDTO):
    # ``modelId``/``modelName`` are legitimate payload names, not the Pydantic
    # ``model_`` namespace.
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,
        ser_json_temporal='milliseconds',
        protected_namespaces=(),
    )


class MetricCardDTO(ObservabilityDTO):
    label: str
    value: str
    description: str | None = None
    hint: str
    tone: str


class MonitorTrendPointDTO(ObservabilityDTO):
    date: str
    call_count: int
    token_count: int


class DistributionItemDTO(ObservabilityDTO):
    name: str
    call_count: int
    token_count: int


class TopModelDTO(ObservabilityDTO):
    model_id: str | None = None
    model_name: str | None = None
    provider: str
    call_count: int
    token_count: int
    avg_duration: int
    error_count: int


class RecentCallDTO(ObservabilityDTO):
    id: str
    model_id: str | None = None
    model_name: str | None = None
    provider: str
    model: str
    call_type: str
    scene: str
    prompt_token: int | None = None
    completion_token: int | None = None
    total_token: int | None = None
    duration: int | None = None
    status: str
    error_code: str | None = None
    amount: Decimal | None = None
    create_time: int


class ModelCallOverviewDTO(ObservabilityDTO):
    window_days: int
    metrics: list[MetricCardDTO]
    call_count: int
    total_tokens: int
    error_count: int
    avg_duration: int
    unknown_usage_count: int
    # ``None`` means at least one call had unobservable usage and none could be priced;
    # zero is reserved for a window with no calls at all.
    total_amount: Decimal | None = None
    currency: str = 'CNY'
    trend: list[MonitorTrendPointDTO]
    provider_distribution: list[DistributionItemDTO]
    call_type_distribution: list[DistributionItemDTO]
    scene_distribution: list[DistributionItemDTO]
    top_models: list[TopModelDTO]
    recent_calls: list[RecentCallDTO]


class ExploreTrendPointDTO(ObservabilityDTO):
    date: str
    value: int


class ExploreTrendSeriesDTO(ObservabilityDTO):
    key: str
    label: str
    unit: str
    points: list[ExploreTrendPointDTO]


class ExploreOverviewDTO(ObservabilityDTO):
    core_metrics: list[MetricCardDTO]
    trend_series: list[ExploreTrendSeriesDTO]
    governance_metrics: list[MetricCardDTO]
    document_metrics: list[MetricCardDTO]
    provider_metrics: list[dict] = []
    recent_activities: list[dict] = []
