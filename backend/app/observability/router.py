"""Operator model-call monitoring and the authenticated explore overview."""

from fastapi import APIRouter, Query

from app.api.errors import ok
from app.auth.policy import require_permission
from app.auth.router import DB, Current
from app.observability.service import explore_overview, monitor_overview

router = APIRouter(prefix='/api/v1/monitor', tags=['observability'])
explore_router = APIRouter(prefix='/api/v1/explore', tags=['observability'])


@router.get('/model-calls/overview')
async def model_call_overview(
    db: DB,
    current: Current,
    window_days: int | None = Query(default=None, alias='windowDays'),
):
    # Aggregates are metadata only, but the page itself is an operator tool.
    require_permission(current.principal, 'aigc:monitor:model-call')
    return ok(await monitor_overview(db, current.principal, window_days))


@explore_router.get('/overview')
async def explore(db: DB, current: Current):
    # Every authenticated member sees real organization numbers, never demo data.
    return ok(await explore_overview(db, current.principal))
