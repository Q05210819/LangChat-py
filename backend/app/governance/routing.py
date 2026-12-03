"""Explicit model routing.

A route names one primary model plus an ordered fallback list for a (scene, capability).
Resolution never invents a default model: it walks exactly the configured models in order,
skips ones whose type cannot serve the capability, and fails closed when nothing is
authorized. An unknown capability is rejected rather than silently mapped to chat.
"""

from __future__ import annotations

import json

from sqlalchemy import select

from app.api.errors import PlatformError
from app.auth.principal import Principal
from app.governance.entities import ModelRoute
from app.governance.schemas import ModelRouteDTO, ModelRouteInput
from app.models.entities import Model

# Capability → model types that can serve it. An unlisted capability is unknown.
CAPABILITY_TYPES: dict[str, frozenset[str]] = {
    'CHAT': frozenset({'CHAT', 'REASONING'}),
    'REASONING': frozenset({'CHAT', 'REASONING'}),
    'EMBEDDINGS': frozenset({'EMBEDDINGS'}),
    'EMBEDDING': frozenset({'EMBEDDINGS'}),
}


def normalize_capability(value: str) -> str:
    normalized = (value or '').strip().upper()
    if normalized not in CAPABILITY_TYPES:
        raise PlatformError(
            'MODEL_ROUTE_CAPABILITY_UNKNOWN', f'未知模型能力 {value}', 400,
        )
    return normalized


def _parse_ids(raw: str | None) -> list[str]:
    try:
        value = json.loads(raw or '[]')
    except (TypeError, ValueError):
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def route_dto(row: ModelRoute) -> ModelRouteDTO:
    return ModelRouteDTO(
        id=row.id,
        organization_id=row.organization_id,
        department_id=row.department_id,
        scene=row.scene,
        capability=row.capability,
        primary_model_id=row.primary_model_id,
        fallback_model_ids=_parse_ids(row.fallback_model_ids_json),
        enabled=row.enabled,
        creator=row.creator,
        updater=row.updater,
        create_time=row.create_time,
        update_time=row.update_time,
    )


class ModelRouteService:
    def __init__(self, settings=None, database=None):
        self.settings = settings
        self.database = database

    async def list_routes(self, db, principal: Principal) -> list[ModelRouteDTO]:
        rows = await db.scalars(select(ModelRoute).where(
            ModelRoute.organization_id == principal.organization_id,
        ).order_by(ModelRoute.scene, ModelRoute.capability, ModelRoute.id))
        return [route_dto(row) for row in rows]

    async def _validate_models(
        self, db, principal: Principal, capability: str, model_ids: list[str],
    ) -> None:
        allowed = CAPABILITY_TYPES[capability]
        for model_id in model_ids:
            model = await db.scalar(select(Model).where(
                Model.id == model_id,
                Model.organization_id == principal.organization_id,
            ))
            if model is None:
                raise PlatformError(
                    'MODEL_ROUTE_MODEL_UNKNOWN', f'模型 {model_id} 不存在', 400,
                )
            if model.type not in allowed:
                raise PlatformError(
                    'MODEL_ROUTE_CAPABILITY_MISMATCH',
                    f'模型 {model_id} 不支持能力 {capability}', 400,
                )

    async def create(
        self, db, principal: Principal, body: ModelRouteInput,
    ) -> ModelRouteDTO:
        if not body.scene or not body.capability or not body.primary_model_id:
            raise PlatformError('COMMON_400', 'scene/capability/primaryModelId 不能为空', 400)
        capability = normalize_capability(body.capability)
        fallbacks = list(body.fallback_model_ids or [])
        await self._validate_models(
            db, principal, capability, [body.primary_model_id, *fallbacks],
        )
        row = ModelRoute(
            organization_id=principal.organization_id,
            department_id=body.department_id,
            scene=body.scene,
            capability=capability,
            primary_model_id=body.primary_model_id,
            fallback_model_ids_json=json.dumps(fallbacks, ensure_ascii=False),
            enabled=body.enabled if body.enabled is not None else True,
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        db.add(row)
        await db.flush()
        return route_dto(row)

    async def update(
        self, db, principal: Principal, route_id: str, body: ModelRouteInput,
    ) -> ModelRouteDTO:
        row = await db.scalar(select(ModelRoute).where(
            ModelRoute.id == route_id,
            ModelRoute.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '路由不存在', 404)
        if body.capability is not None:
            row.capability = normalize_capability(body.capability)
        if body.scene is not None:
            row.scene = body.scene
        if body.department_id is not None or 'department_id' in body.model_fields_set:
            row.department_id = body.department_id
        if body.primary_model_id is not None:
            row.primary_model_id = body.primary_model_id
        if body.fallback_model_ids is not None:
            row.fallback_model_ids_json = json.dumps(
                list(body.fallback_model_ids), ensure_ascii=False,
            )
        if body.enabled is not None:
            row.enabled = body.enabled
        await self._validate_models(
            db, principal, row.capability,
            [row.primary_model_id, *_parse_ids(row.fallback_model_ids_json)],
        )
        row.updater = principal.subject_id
        await db.flush()
        return route_dto(row)

    async def resolve(
        self,
        db,
        principal: Principal,
        *,
        scene: str,
        capability: str,
        department_id: str | None = None,
    ) -> Model:
        """Return the first authorized model for the route, in explicit order."""
        capability = normalize_capability(capability)
        routes = list(await db.scalars(select(ModelRoute).where(
            ModelRoute.organization_id == principal.organization_id,
            ModelRoute.scene == scene,
            ModelRoute.capability == capability,
            ModelRoute.enabled.is_(True),
        ).order_by(ModelRoute.department_id.is_(None))))
        if not routes:
            raise PlatformError(
                'MODEL_ROUTE_UNAVAILABLE', '未配置可用的模型路由', 400,
            )
        # A department-specific route wins over the org-wide route; require it match.
        scoped = [r for r in routes if r.department_id == department_id]
        chosen = scoped[0] if scoped else routes[0]
        candidates = [chosen.primary_model_id, *_parse_ids(chosen.fallback_model_ids_json)]
        allowed = CAPABILITY_TYPES[capability]
        for model_id in candidates:
            model = await db.scalar(select(Model).where(
                Model.id == model_id,
                Model.organization_id == principal.organization_id,
            ))
            if model is not None and model.type in allowed:
                return model
        raise PlatformError(
            'MODEL_ROUTE_UNAVAILABLE', '路由中没有可用的授权模型', 400,
        )
