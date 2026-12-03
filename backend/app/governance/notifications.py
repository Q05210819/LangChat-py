"""In-app notifications with recipient-scoped read access.

A notification may only be listed or marked read by its recipient, or by a user holding the
explicit notification-admin permission. There is no external delivery: when mail/IM is not
configured nothing is sent, and the in-app row is the system of record.
"""

from __future__ import annotations

from sqlalchemy import and_, or_, select

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.auth.policy import require_permission
from app.auth.principal import Principal
from app.governance.access import require_user
from app.governance.entities import Notification
from app.governance.schemas import NotificationDTO, NotificationListDTO

NOTIFICATION_ADMIN_PERMISSION = 'aigc:governance:notification:admin'


def notification_dto(row: Notification) -> NotificationDTO:
    return NotificationDTO(
        id=row.id,
        category=row.category,
        title=row.title,
        redacted_body=row.redacted_body,
        resource_kind=row.resource_kind,
        resource_id=row.resource_id,
        read_at=row.read_at,
        create_time=row.create_time,
        expires_at=row.expires_at,
    )


def _decode_cursor(cursor: str | None) -> tuple[int, str] | None:
    if not cursor:
        return None
    try:
        created, _, ident = cursor.partition(':')
        return int(created), ident
    except (TypeError, ValueError):
        return None


class NotificationService:
    def __init__(self, settings=None, database=None):
        self.settings = settings
        self.database = database

    def _is_admin(self, principal: Principal) -> bool:
        return principal.kind == 'USER' and (
            NOTIFICATION_ADMIN_PERMISSION in principal.permissions
        )

    async def list_notifications(
        self,
        db,
        principal: Principal,
        *,
        unread_only: bool = False,
        after: str | None = None,
        limit: int = 20,
        recipient_user_id: str | None = None,
    ) -> NotificationListDTO:
        user_id = require_user(principal)
        target = recipient_user_id or user_id
        if target != user_id and not self._is_admin(principal):
            raise PlatformError('AUTH_403', '无权限访问', 403)
        query = select(Notification).where(
            Notification.organization_id == principal.organization_id,
            Notification.recipient_user_id == target,
        )
        if unread_only:
            query = query.where(Notification.read_at.is_(None))
        decoded = _decode_cursor(after)
        if decoded is not None:
            created, ident = decoded
            query = query.where(or_(
                Notification.create_time < created,
                and_(Notification.create_time == created, Notification.id < ident),
            ))
        limit = max(1, min(int(limit), 100))
        rows = list(await db.scalars(
            query.order_by(Notification.create_time.desc(), Notification.id.desc())
            .limit(limit + 1)
        ))
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = f'{last.create_time}:{last.id}'
        return NotificationListDTO(
            items=[notification_dto(row) for row in rows],
            next_cursor=next_cursor,
        )

    async def mark_read(self, db, principal: Principal, notification_id: str) -> bool:
        user_id = require_user(principal)
        row = await db.scalar(select(Notification).where(
            Notification.id == notification_id,
            Notification.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '通知不存在', 404)
        if row.recipient_user_id != user_id:
            require_permission(principal, NOTIFICATION_ADMIN_PERMISSION)
        if row.read_at is None:
            row.read_at = now_ms()
            await db.flush()
        return True
