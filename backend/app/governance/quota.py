"""Atomic quota reservation and settlement.

A run reserves its estimated tokens/cost at admission (inside the run-creation
transaction) and settles against real ``ModelCall`` usage at finalize. The reservation row is
unique per ``(run_id, quota_id)`` so both steps are idempotent. Unknown usage is never
settled as zero: the reservation is kept as ``UNKNOWN`` for manual reconciliation.

Concurrency: the first statement in ``reserve`` is a no-op UPDATE on the quota row. On
PostgreSQL that takes a row lock; on SQLite it takes the database write lock, so the
subsequent SUM+INSERT cannot race with another reserving transaction.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select, update

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.auth.principal import Principal
from app.governance.access import principal_department
from app.governance.entities import Quota, QuotaReservation
from app.governance.schemas import QuotaDTO, QuotaInput, QuotaUsageDTO
from app.models.types import Usage
from app.observability.usage import call_amount

WINDOW_KINDS = frozenset({'DAY', 'MONTH', 'TOTAL'})
SUBJECT_TYPES = frozenset({'PRINCIPAL', 'ORG'})
QUOTA_ACTIONS = frozenset({'BLOCK', 'ROUTE'})
ACTIVE_STATUSES = ('RESERVED', 'SETTLED', 'UNKNOWN')


def _to_float(value) -> float | None:
    return float(value) if value is not None else None


def window_bounds(window_kind: str, now: int) -> tuple[int | None, int | None]:
    moment = datetime.fromtimestamp(now / 1000, UTC)
    if window_kind == 'TOTAL':
        return None, None
    if window_kind == 'DAY':
        start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
    elif window_kind == 'MONTH':
        start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1)
        else:
            end = start.replace(month=start.month + 1)
    else:
        raise PlatformError('QUOTA_WINDOW_UNKNOWN', f'未知配额窗口 {window_kind}', 400)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def window_key(window_kind: str, now: int) -> str:
    start, _ = window_bounds(window_kind, now)
    return f'{window_kind}:{start if start is not None else "ALL"}'


def quota_dto(row: Quota) -> QuotaDTO:
    return QuotaDTO(
        id=row.id,
        organization_id=row.organization_id,
        department_id=row.department_id,
        subject_type=row.subject_type,
        subject_id=row.subject_id,
        window_kind=row.window_kind,
        window_start=row.window_start,
        token_limit=row.token_limit,
        cost_limit=_to_float(row.cost_limit),
        action=row.action,
        enabled=row.enabled,
        creator=row.creator,
        updater=row.updater,
        create_time=row.create_time,
        update_time=row.update_time,
    )


def _usage_tokens(usage: Usage | None) -> int | None:
    if usage is None:
        return None
    if usage.total_tokens is not None:
        return usage.total_tokens
    if usage.prompt_tokens is not None and usage.completion_tokens is not None:
        return usage.prompt_tokens + usage.completion_tokens
    return None


class QuotaService:
    def __init__(self, settings=None, database=None):
        self.settings = settings
        self.database = database

    # -- CRUD ---------------------------------------------------------------------

    async def list_quotas(self, db, principal: Principal) -> list[QuotaDTO]:
        rows = await db.scalars(select(Quota).where(
            Quota.organization_id == principal.organization_id,
        ).order_by(Quota.create_time.desc(), Quota.id))
        return [quota_dto(row) for row in rows]

    async def create(self, db, principal: Principal, body: QuotaInput) -> QuotaDTO:
        if not body.subject_type or not body.subject_id or not body.window_kind:
            raise PlatformError(
                'COMMON_400', 'subjectType/subjectId/windowKind 不能为空', 400,
            )
        subject_type = body.subject_type.strip().upper()
        if subject_type not in SUBJECT_TYPES:
            raise PlatformError('QUOTA_SUBJECT_UNKNOWN', '未知配额对象类型', 400)
        window_kind = body.window_kind.strip().upper()
        if window_kind not in WINDOW_KINDS:
            raise PlatformError('QUOTA_WINDOW_UNKNOWN', '未知配额窗口', 400)
        action = (body.action or 'BLOCK').strip().upper()
        if action not in QUOTA_ACTIONS:
            raise PlatformError('QUOTA_ACTION_UNKNOWN', '未知配额动作', 400)
        if body.token_limit is None and body.cost_limit is None:
            raise PlatformError('QUOTA_LIMIT_REQUIRED', '至少需要 tokenLimit 或 costLimit', 400)
        row = Quota(
            organization_id=principal.organization_id,
            department_id=body.department_id,
            subject_type=subject_type,
            subject_id=body.subject_id,
            window_kind=window_kind,
            window_start=body.window_start,
            token_limit=body.token_limit,
            cost_limit=Decimal(str(body.cost_limit)) if body.cost_limit is not None else None,
            action=action,
            enabled=body.enabled if body.enabled is not None else True,
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        db.add(row)
        await db.flush()
        return quota_dto(row)

    async def update(
        self, db, principal: Principal, quota_id: str, body: QuotaInput,
    ) -> QuotaDTO:
        row = await db.scalar(select(Quota).where(
            Quota.id == quota_id,
            Quota.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '配额不存在', 404)
        if body.department_id is not None or 'department_id' in body.model_fields_set:
            row.department_id = body.department_id
        if body.token_limit is not None:
            row.token_limit = body.token_limit
        if body.cost_limit is not None:
            row.cost_limit = Decimal(str(body.cost_limit))
        if body.action is not None:
            action = body.action.strip().upper()
            if action not in QUOTA_ACTIONS:
                raise PlatformError('QUOTA_ACTION_UNKNOWN', '未知配额动作', 400)
            row.action = action
        if body.enabled is not None:
            row.enabled = body.enabled
        row.updater = principal.subject_id
        await db.flush()
        return quota_dto(row)

    async def delete(self, db, principal: Principal, quota_id: str) -> bool:
        row = await db.scalar(select(Quota).where(
            Quota.id == quota_id,
            Quota.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '配额不存在', 404)
        await db.delete(row)
        await db.flush()
        return True

    # -- reservation --------------------------------------------------------------

    async def _applicable(self, db, principal: Principal) -> list[Quota]:
        department_id = await principal_department(db, principal)
        scope = or_(Quota.subject_type == 'ORG',
                   (Quota.subject_id == principal.subject_id))
        dept = or_(Quota.department_id.is_(None), Quota.department_id == department_id)
        return list(await db.scalars(select(Quota).where(
            Quota.organization_id == principal.organization_id,
            Quota.enabled.is_(True),
            scope,
            dept,
        )))

    async def _committed(
        self, db, quota: Quota, start: int | None, end: int | None,
    ) -> tuple[int, Decimal]:
        query = select(
            func.coalesce(
                func.sum(func.coalesce(
                    QuotaReservation.actual_tokens, QuotaReservation.reserved_tokens,
                )), 0,
            ),
            func.coalesce(
                func.sum(func.coalesce(
                    QuotaReservation.actual_amount, QuotaReservation.reserved_amount,
                )), 0,
            ),
        ).where(
            QuotaReservation.quota_id == quota.id,
            QuotaReservation.status.in_(ACTIVE_STATUSES),
        )
        if start is not None:
            query = query.where(QuotaReservation.create_time >= start)
        if end is not None:
            query = query.where(QuotaReservation.create_time < end)
        tokens, amount = (await db.execute(query)).one()
        return int(tokens or 0), Decimal(str(amount or 0))

    async def reserve(
        self,
        db,
        principal: Principal,
        *,
        run_id: str,
        estimated_tokens: int,
        billing_type: str | None = None,
        input_price: Decimal | None = None,
        output_price: Decimal | None = None,
        times_price: Decimal | None = None,
    ) -> list[QuotaReservation]:
        now = now_ms()
        created: list[QuotaReservation] = []
        for quota in await self._applicable(db, principal):
            if quota.token_limit is None and quota.cost_limit is None:
                continue
            # Serialize reservation per quota (row lock on PG, write lock on SQLite).
            await db.execute(
                update(Quota).where(Quota.id == quota.id).values(update_time=now)
            )
            existing = await db.scalar(select(QuotaReservation).where(
                QuotaReservation.run_id == run_id,
                QuotaReservation.quota_id == quota.id,
            ))
            if existing is not None:
                created.append(existing)
                continue
            start, end = window_bounds(quota.window_kind, now)
            committed_tokens, committed_amount = await self._committed(db, quota, start, end)
            reserve_tokens = int(estimated_tokens) if quota.token_limit is not None else None
            reserve_amount: Decimal | None = None
            if quota.cost_limit is not None:
                reserve_amount = call_amount(
                    billing_type=billing_type,
                    input_price=input_price,
                    output_price=output_price,
                    times_price=times_price,
                    usage=Usage(
                        prompt_tokens=int(estimated_tokens),
                        completion_tokens=0,
                        total_tokens=int(estimated_tokens),
                    ),
                )
                if reserve_amount is None:
                    raise PlatformError(
                        'QUOTA_PRICE_UNKNOWN',
                        '成本配额需要可用的价格快照', 400,
                    )
            if (
                quota.token_limit is not None and reserve_tokens is not None
                and committed_tokens + reserve_tokens > quota.token_limit
            ):
                raise PlatformError('QUOTA_EXCEEDED', 'Token 配额不足', 400)
            if (
                quota.cost_limit is not None and reserve_amount is not None
                and committed_amount + reserve_amount > Decimal(str(quota.cost_limit))
            ):
                raise PlatformError('QUOTA_EXCEEDED', '成本配额不足', 400)
            row = QuotaReservation(
                organization_id=quota.organization_id,
                quota_id=quota.id,
                run_id=run_id,
                idempotency_key=f'{run_id}:{quota.id}',
                reserved_tokens=reserve_tokens,
                reserved_amount=reserve_amount,
                status='RESERVED',
                unknown_usage=False,
                create_time=now,
            )
            db.add(row)
            await db.flush()
            created.append(row)
        return created

    async def settle(
        self,
        db,
        *,
        run_id: str,
        usage: Usage | None,
        amount: Decimal | None,
    ) -> int:
        tokens = _usage_tokens(usage)
        rows = list(await db.scalars(select(QuotaReservation).where(
            QuotaReservation.run_id == run_id,
            QuotaReservation.status == 'RESERVED',
        )))
        settled = 0
        for reservation in rows:
            if tokens is None:
                values = {'status': 'UNKNOWN', 'unknown_usage': True}
            elif amount is None and reservation.reserved_amount is not None:
                # Cost could not be priced; do not fabricate a settled amount.
                values = {
                    'status': 'UNKNOWN', 'unknown_usage': True,
                    'actual_tokens': tokens,
                }
            else:
                values = {
                    'status': 'SETTLED', 'unknown_usage': False,
                    'actual_tokens': tokens, 'actual_amount': amount,
                }
            result = await db.execute(
                update(QuotaReservation)
                .where(
                    QuotaReservation.id == reservation.id,
                    QuotaReservation.status == 'RESERVED',
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            settled += result.rowcount or 0
        return settled

    async def release(self, db, *, run_id: str) -> int:
        """Release unstarted reservations (used when a run never reached a model call)."""
        result = await db.execute(
            update(QuotaReservation)
            .where(
                QuotaReservation.run_id == run_id,
                QuotaReservation.status == 'RESERVED',
            )
            .values(status='RELEASED')
            .execution_options(synchronize_session=False)
        )
        return result.rowcount or 0

    async def usage(self, db, principal: Principal) -> list[QuotaUsageDTO]:
        now = now_ms()
        result: list[QuotaUsageDTO] = []
        for quota in await self._applicable(db, principal):
            start, end = window_bounds(quota.window_kind, now)
            committed_tokens, committed_amount = await self._committed(db, quota, start, end)
            unknown = await db.scalar(select(func.count()).select_from(QuotaReservation).where(
                QuotaReservation.quota_id == quota.id,
                QuotaReservation.status == 'UNKNOWN',
            ))
            result.append(QuotaUsageDTO(
                quota_id=quota.id,
                subject_type=quota.subject_type,
                subject_id=quota.subject_id,
                window_kind=quota.window_kind,
                window_start=start,
                window_end=end,
                token_limit=quota.token_limit,
                cost_limit=_to_float(quota.cost_limit),
                used_tokens=committed_tokens,
                used_amount=float(committed_amount),
                reserved_tokens=committed_tokens,
                reserved_amount=float(committed_amount),
                unknown=bool(unknown),
                action=quota.action,
                enabled=quota.enabled,
            ))
        return result
