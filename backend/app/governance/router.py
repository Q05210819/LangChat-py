"""Governance HTTP surface (M5 WS8).

Every mutating endpoint requires an explicit organization-level permission; reads of
personal queues (notifications, content reviews) are scoped to the caller. All SQL is
organization-scoped in the service layer; nothing is filtered after fetch.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.api.errors import ok
from app.auth.policy import require_permission
from app.auth.router import DB, Current
from app.governance.alerts import CostAlertService
from app.governance.audit import SecurityEventService
from app.governance.content import (
    CONTENT_REVIEW_PERMISSION,
    ContentPolicyService,
    ContentSafetyService,
)
from app.governance.notifications import NotificationService
from app.governance.quota import QuotaService
from app.governance.routing import ModelRouteService
from app.governance.schemas import (
    ContentPolicyInput,
    ContentReviewDecisionInput,
    CostAlertInput,
    ModelRouteInput,
    QuotaInput,
)

router = APIRouter(prefix='/api/v1/aigc', tags=['governance'])

MODEL_ROUTE_MANAGE = 'aigc:governance:model-route:manage'
QUOTA_MANAGE = 'aigc:governance:quota:manage'
CONTENT_POLICY_MANAGE = 'aigc:governance:content-policy:manage'
COST_ALERT_MANAGE = 'aigc:governance:cost-alert:manage'
CONTENT_REVIEW = CONTENT_REVIEW_PERMISSION
SECURITY_EVENT_VIEW = 'aigc:governance:security-event'


def _settings(request: Request):
    return request.app.state.settings


def _routes(request: Request) -> ModelRouteService:
    return ModelRouteService(_settings(request), request.app.state.database)


def _quotas(request: Request) -> QuotaService:
    return QuotaService(_settings(request), request.app.state.database)


def _policies(request: Request) -> ContentPolicyService:
    return ContentPolicyService(_settings(request), request.app.state.database)


def _alerts(request: Request) -> CostAlertService:
    return CostAlertService(_settings(request), request.app.state.database)


def _notifications(request: Request) -> NotificationService:
    return NotificationService(_settings(request), request.app.state.database)


def _content(request: Request) -> ContentSafetyService:
    return ContentSafetyService(_settings(request), request.app.state.database)


def _audit(request: Request) -> SecurityEventService:
    return SecurityEventService(_settings(request), request.app.state.database)


# -- model routes ---------------------------------------------------------------------


@router.get('/model-routes')
async def list_model_routes(db: DB, current: Current, request: Request):
    require_permission(current.principal, MODEL_ROUTE_MANAGE)
    return ok(await _routes(request).list_routes(db, current.principal))


@router.post('/model-routes')
async def create_model_route(
    body: ModelRouteInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, MODEL_ROUTE_MANAGE)
    return ok(await _routes(request).create(db, current.principal, body))


@router.put('/model-routes/{route_id}')
async def update_model_route(
    route_id: str, body: ModelRouteInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, MODEL_ROUTE_MANAGE)
    return ok(await _routes(request).update(db, current.principal, route_id, body))


# -- quotas ---------------------------------------------------------------------------


@router.get('/quotas')
async def list_quotas(db: DB, current: Current, request: Request):
    require_permission(current.principal, QUOTA_MANAGE)
    return ok(await _quotas(request).list_quotas(db, current.principal))


@router.post('/quotas')
async def create_quota(body: QuotaInput, db: DB, current: Current, request: Request):
    require_permission(current.principal, QUOTA_MANAGE)
    return ok(await _quotas(request).create(db, current.principal, body))


@router.put('/quotas/{quota_id}')
async def update_quota(
    quota_id: str, body: QuotaInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, QUOTA_MANAGE)
    return ok(await _quotas(request).update(db, current.principal, quota_id, body))


@router.delete('/quotas/{quota_id}')
async def delete_quota(quota_id: str, db: DB, current: Current, request: Request):
    require_permission(current.principal, QUOTA_MANAGE)
    await _quotas(request).delete(db, current.principal, quota_id)
    return ok(True)


@router.get('/usage/quotas')
async def quota_usage(db: DB, current: Current, request: Request):
    # A caller sees their own applicable usage without any admin permission.
    return ok(await _quotas(request).usage(db, current.principal))


# -- content policies -----------------------------------------------------------------


@router.get('/content-policies')
async def list_content_policies(db: DB, current: Current, request: Request):
    require_permission(current.principal, CONTENT_POLICY_MANAGE)
    return ok(await _policies(request).list(db, current.principal))


@router.post('/content-policies')
async def create_content_policy(
    body: ContentPolicyInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, CONTENT_POLICY_MANAGE)
    return ok(await _policies(request).create(db, current.principal, body))


@router.put('/content-policies/{policy_id}')
async def update_content_policy(
    policy_id: str, body: ContentPolicyInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, CONTENT_POLICY_MANAGE)
    return ok(await _policies(request).update(db, current.principal, policy_id, body))


# -- cost alerts ----------------------------------------------------------------------


@router.get('/cost-alerts')
async def list_cost_alerts(db: DB, current: Current, request: Request):
    require_permission(current.principal, COST_ALERT_MANAGE)
    return ok(await _alerts(request).list_alerts(db, current.principal))


@router.post('/cost-alerts')
async def create_cost_alert(
    body: CostAlertInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, COST_ALERT_MANAGE)
    return ok(await _alerts(request).create(db, current.principal, body))


@router.put('/cost-alerts/{alert_id}')
async def update_cost_alert(
    alert_id: str, body: CostAlertInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, COST_ALERT_MANAGE)
    return ok(await _alerts(request).update(db, current.principal, alert_id, body))


@router.delete('/cost-alerts/{alert_id}')
async def delete_cost_alert(alert_id: str, db: DB, current: Current, request: Request):
    require_permission(current.principal, COST_ALERT_MANAGE)
    await _alerts(request).delete(db, current.principal, alert_id)
    return ok(True)


# -- notifications --------------------------------------------------------------------


@router.get('/notifications')
async def list_notifications(
    db: DB, current: Current, request: Request,
    unreadOnly: bool = Query(default=False),
    after: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
):
    return ok(await _notifications(request).list_notifications(
        db, current.principal, unread_only=unreadOnly, after=after, limit=limit,
    ))


@router.post('/notifications/{notification_id}/read')
async def read_notification(
    notification_id: str, db: DB, current: Current, request: Request,
):
    return ok(await _notifications(request).mark_read(
        db, current.principal, notification_id,
    ))


# -- content reviews ------------------------------------------------------------------


@router.get('/content-reviews')
async def list_content_reviews(
    db: DB, current: Current, request: Request,
    status: str = Query(default='PENDING_REVIEW'),
    category: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
):
    require_permission(current.principal, CONTENT_REVIEW)
    return ok(await _content(request).list_reviews(
        db, current.principal, status=status, category=category, limit=limit,
    ))


@router.post('/content-reviews/{check_id}/decision')
async def decide_content_review(
    check_id: str, body: ContentReviewDecisionInput,
    db: DB, current: Current, request: Request,
):
    require_permission(current.principal, CONTENT_REVIEW)
    return ok(await _content(request).decide(
        db, current.principal, check_id,
        decision=body.decision, note=body.note,
    ))


# -- security events ------------------------------------------------------------------


@router.get('/security-events')
async def list_security_events(
    db: DB, current: Current, request: Request,
    requestId: str | None = Query(default=None),
    runId: str | None = Query(default=None),
    action: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
):
    require_permission(current.principal, SECURITY_EVENT_VIEW)
    return ok(await _audit(request).list_events(
        db, current.principal,
        request_id=requestId, run_id=runId, action=action, limit=limit,
    ))
