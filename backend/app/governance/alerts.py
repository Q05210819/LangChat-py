"""Cost alert evaluation and in-app notification.

Alerts are evaluated twice: once right after a ``ModelCall`` settles (so a spike is seen
immediately) and once periodically by the ``governance.cost_alert.evaluate`` job as a
reconciliation backstop. Dedupe is by ``alert_id + window`` via a unique idempotency key, so
however many times either path runs in one window, at most one event — and therefore one
notification per recipient — is produced.

Delivery is in-app only. No external mail/IM is attempted when it is not configured. A
recipient must be a user in the same organization as the alert; that check happens in SQL
before the notification row is written.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api.errors import PlatformError
from app.auth.entities import User, now_ms
from app.auth.principal import Principal
from app.governance.content import redact_text
from app.governance.entities import CostAlert, CostAlertEvent, Notification
from app.governance.quota import window_bounds, window_key
from app.governance.schemas import CostAlertDTO, CostAlertInput
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.observability.entities import ModelCall
from app.observability.usage import total_amount
from app.settings import Settings

COST_ALERT_JOB_KIND = 'governance.cost_alert.evaluate'
METRICS = frozenset({'TOKEN', 'AMOUNT'})


def _parse_ids(raw: str | None) -> list[str]:
    try:
        value = json.loads(raw or '[]')
    except (TypeError, ValueError):
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def alert_dto(row: CostAlert) -> CostAlertDTO:
    return CostAlertDTO(
        id=row.id,
        organization_id=row.organization_id,
        department_id=row.department_id,
        name=row.name,
        metric=row.metric,
        threshold=float(row.threshold),
        window_kind=row.window_kind,
        recipient_user_ids=_parse_ids(row.recipient_user_ids_json),
        enabled=row.enabled,
        creator=row.creator,
        create_time=row.create_time,
    )


@dataclass
class AlertOutcome:
    status: str
    evaluated: int = 0
    triggered: int = 0
    notifications: int = 0
    error: str | None = None
    detail: dict = field(default_factory=dict)


class CostAlertService:
    def __init__(self, settings: Settings, database=None):
        self.settings = settings
        self.database = database

    # -- CRUD ---------------------------------------------------------------------

    async def list_alerts(self, db, principal: Principal) -> list[CostAlertDTO]:
        rows = await db.scalars(select(CostAlert).where(
            CostAlert.organization_id == principal.organization_id,
        ).order_by(CostAlert.create_time.desc(), CostAlert.id))
        return [alert_dto(row) for row in rows]

    def _validate(self, body: CostAlertInput) -> tuple[str, str]:
        metric = (body.metric or '').strip().upper()
        if metric not in METRICS:
            raise PlatformError('COST_ALERT_METRIC_UNKNOWN', '未知告警指标', 400)
        window_kind = (body.window_kind or '').strip().upper()
        if window_kind not in ('DAY', 'MONTH', 'TOTAL'):
            raise PlatformError('COST_ALERT_WINDOW_UNKNOWN', '未知告警窗口', 400)
        return metric, window_kind

    async def create(self, db, principal: Principal, body: CostAlertInput) -> CostAlertDTO:
        if not body.name or body.threshold is None:
            raise PlatformError('COMMON_400', 'name/threshold 不能为空', 400)
        metric, window_kind = self._validate(body)
        row = CostAlert(
            organization_id=principal.organization_id,
            department_id=body.department_id,
            name=body.name,
            metric=metric,
            threshold=Decimal(str(body.threshold)),
            window_kind=window_kind,
            recipient_user_ids_json=json.dumps(
                list(body.recipient_user_ids or []), ensure_ascii=False,
            ),
            enabled=body.enabled if body.enabled is not None else True,
            creator=principal.subject_id,
            create_time=now_ms(),
        )
        db.add(row)
        await db.flush()
        return alert_dto(row)

    async def update(
        self, db, principal: Principal, alert_id: str, body: CostAlertInput,
    ) -> CostAlertDTO:
        row = await db.scalar(select(CostAlert).where(
            CostAlert.id == alert_id,
            CostAlert.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '成本告警不存在', 404)
        if body.name is not None:
            row.name = body.name
        if body.metric is not None:
            row.metric = self._validate(
                CostAlertInput(metric=body.metric, window_kind=body.window_kind or row.window_kind),
            )[0]
        if body.window_kind is not None:
            row.window_kind = self._validate(
                CostAlertInput(metric=body.metric or row.metric, window_kind=body.window_kind),
            )[1]
        if body.threshold is not None:
            row.threshold = Decimal(str(body.threshold))
        if body.recipient_user_ids is not None:
            row.recipient_user_ids_json = json.dumps(
                list(body.recipient_user_ids), ensure_ascii=False,
            )
        if body.enabled is not None:
            row.enabled = body.enabled
        if body.department_id is not None or 'department_id' in body.model_fields_set:
            row.department_id = body.department_id
        await db.flush()
        return alert_dto(row)

    async def delete(self, db, principal: Principal, alert_id: str) -> bool:
        row = await db.scalar(select(CostAlert).where(
            CostAlert.id == alert_id,
            CostAlert.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '成本告警不存在', 404)
        await db.delete(row)
        await db.flush()
        return True

    # -- evaluation ---------------------------------------------------------------

    async def _observe(
        self, db, alert: CostAlert, start: int | None, end: int | None,
    ) -> Decimal | None:
        conditions = [
            ModelCall.organization_id == alert.organization_id,
            ModelCall.status == 'SUCCESS',
        ]
        if start is not None:
            conditions.append(ModelCall.create_time >= start)
        if end is not None:
            conditions.append(ModelCall.create_time < end)
        if alert.metric == 'TOKEN':
            total = await db.scalar(select(func.sum(ModelCall.total_tokens)).where(*conditions))
            return Decimal(int(total or 0))
        rows = list(await db.scalars(select(ModelCall.amount).where(*conditions)))
        return total_amount(rows, row_count=len(rows))

    async def evaluate(
        self, db, organization_id: str, *, now: int | None = None,
    ) -> AlertOutcome:
        now = now if now is not None else now_ms()
        alerts = list(await db.scalars(select(CostAlert).where(
            CostAlert.organization_id == organization_id,
            CostAlert.enabled.is_(True),
        )))
        evaluated = triggered = notifications = 0
        for alert in alerts:
            start, end = window_bounds(alert.window_kind, now)
            observed = await self._observe(db, alert, start, end)
            evaluated += 1
            if observed is None:
                # Unknown consumption can never be compared to a threshold safely.
                continue
            if observed < Decimal(str(alert.threshold)):
                continue
            window = window_key(alert.window_kind, now)
            key = f'{alert.id}:{window}'
            created = await self._record_event(db, alert, window, observed, key, now)
            if created is None:
                continue
            triggered += 1
            notifications += await self._notify(db, alert, observed, window, created)
        await db.flush()
        return AlertOutcome(
            'succeeded', evaluated=evaluated, triggered=triggered,
            notifications=notifications,
        )

    async def evaluate_after_settlement(
        self, db, organization_id: str, run_id: str | None = None,
    ) -> AlertOutcome:
        return await self.evaluate(db, organization_id)

    async def _record_event(
        self, db, alert: CostAlert, window: str, observed: Decimal, key: str, now: int,
    ) -> CostAlertEvent | None:
        existing = await db.scalar(select(CostAlertEvent).where(
            CostAlertEvent.idempotency_key == key,
        ))
        if existing is not None:
            return None
        event = CostAlertEvent(
            organization_id=alert.organization_id,
            alert_id=alert.id,
            window_key=window,
            observed_value=observed,
            status='FIRED',
            idempotency_key=key,
            create_time=now,
        )
        try:
            async with db.begin_nested():
                db.add(event)
                await db.flush()
        except IntegrityError:
            return None
        return event

    async def _notify(
        self, db, alert: CostAlert, observed: Decimal, window: str, event: CostAlertEvent,
    ) -> int:
        recipient_ids = _parse_ids(alert.recipient_user_ids_json)
        if not recipient_ids:
            return 0
        users = list(await db.scalars(select(User).where(
            User.id.in_(recipient_ids),
            User.organization_id == alert.organization_id,
        )))
        count = 0
        now = now_ms()
        title = f'成本告警：{alert.name}'
        body = (
            f'窗口 {window} 内 {alert.metric} 观测值 {observed} '
            f'超过阈值 {alert.threshold}。'
        )
        for user in users:
            notification = Notification(
                organization_id=alert.organization_id,
                recipient_user_id=user.id,
                category='COST_ALERT',
                title=title,
                redacted_body=redact_text(body, limit=None),
                resource_kind='COST_ALERT',
                resource_id=alert.id,
                create_time=now,
            )
            db.add(notification)
            await db.flush()
            if event.notification_id is None:
                event.notification_id = notification.id
            count += 1
        # No external send: in-app notification is the only channel in this deployment.
        return count


class CostAlertEvaluateJobHandler:
    def __init__(self, settings: Settings, database):
        self.service = CostAlertService(settings, database)
        self.database = database

    async def __call__(self, context: JobContext, database) -> JobResult:
        lease = leases.JobLease(
            job_id=context.job_id,
            attempt=context.attempt,
            attempt_token=context.attempt_token,
            worker_id=context.worker_id,
        )
        async with database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if (
                job is None
                or job.status != 'running'
                or job.attempt_token != lease.attempt_token
            ):
                return JobResult(status='skipped')
            # The job row's organization is authoritative; a payload naming a
            # different tenant must not steer evaluation across organizations.
            requested = context.payload.get('organizationId')
            if requested and str(requested) != context.organization_id:
                raise ValueError('organizationId in payload does not match the job organization')
            outcome = await self.service.evaluate(db, context.organization_id)
            await db.flush()
            await leases.complete_job(db, lease)
            return JobResult(status='handled', detail={
                'evaluated': outcome.evaluated,
                'triggered': outcome.triggered,
                'notifications': outcome.notifications,
            })
