import asyncio
import hashlib
import secrets
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import Menu, Role, RoleMenu, Session, User, UserRole, now_ms
from app.auth.principal import Principal
from app.auth.schemas import LoginDTO, ProfileDTO
from app.settings import Settings

_password_hasher = PasswordHasher()
_dummy_hash = _password_hasher.hash(secrets.token_urlsafe(32))


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(encoded: str, password: str) -> bool:
    try:
        return _password_hasher.verify(encoded, password)
    except (VerificationError, InvalidHashError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Identity:
    principal: Principal
    profile: ProfileDTO
    session: Session | None
    menus: list[Menu]


async def identity(db: AsyncSession, user: User, session: Session | None = None) -> Identity:
    roles = list(await db.scalars(select(Role).join(UserRole, Role.id == UserRole.role_id).where(
        UserRole.user_id == user.id, Role.organization_id == user.organization_id,
    )))
    is_admin = any(role.id == 'role_admin' and role.code == 'ADMIN' for role in roles)
    menus = list(await db.scalars(select(Menu).where(Menu.organization_id == user.organization_id)))
    if is_admin:
        allowed_ids = {menu.id for menu in menus}
    else:
        allowed_ids = set(await db.scalars(select(RoleMenu.menu_id).where(
            RoleMenu.role_id.in_([role.id for role in roles]),
        )))
    menu_map = {menu.id: menu for menu in menus}

    def enabled(menu):
        visited = set()
        while menu:
            if menu.is_disabled or menu.id in visited:
                return False
            visited.add(menu.id)
            menu = menu_map.get(menu.parent_id)
        return True

    granted = [menu for menu in menus if menu.id in allowed_ids and enabled(menu)]
    permissions = frozenset(menu.perms for menu in granted if menu.perms)
    route_ids = {menu.id for menu in granted}
    for menu in granted:
        parent = menu_map.get(menu.parent_id)
        while parent and parent.id not in route_ids:
            route_ids.add(parent.id)
            parent = menu_map.get(parent.parent_id)
    profile = ProfileDTO(
        user_id=user.id, username=user.username, display_name=user.real_name or user.username,
        tenant_id=user.organization_id, roles=sorted(role.code for role in roles),
        permissions=sorted(permissions),
    )
    return Identity(
        Principal('USER', user.id, user.organization_id, user.id, permissions), profile, session,
        [menu for menu in menus if menu.id in route_ids and enabled(menu)],
    )


async def login(db: AsyncSession, settings: Settings, username: str, password: str) -> LoginDTO:
    user = await db.scalar(select(User).where(
        User.organization_id == settings.default_organization_id, User.username == username,
    ))
    valid = await asyncio.to_thread(
        verify_password, user.password_hash if user else _dummy_hash, password,
    )
    if not valid or user is None or user.status != 1:
        raise PlatformError('AUTH_1001', '用户名或密码错误', 401)
    if _password_hasher.check_needs_rehash(user.password_hash):
        user.password_hash = await asyncio.to_thread(hash_password, password)
    raw = secrets.token_urlsafe(32)
    session = Session(token_hash=token_hash(raw), user_id=user.id,
                      expires_at=now_ms() + settings.session_ttl_seconds * 1000)
    db.add(session)
    current = await identity(db, user, session)
    return LoginDTO(**current.profile.model_dump(), token_value=raw)


async def authenticate(db: AsyncSession, raw: str | None, settings: Settings) -> Identity:
    if not raw or len(raw) > 512:
        raise PlatformError('AUTH_401', '未登录或登录已过期', 401)
    result = (await db.execute(select(Session, User).join(User, Session.user_id == User.id).where(
        Session.token_hash == token_hash(raw), Session.revoked_at.is_(None),
        Session.expires_at > now_ms(), User.status == 1,
        User.organization_id == settings.default_organization_id,
    ))).first()
    if result is None:
        raise PlatformError('AUTH_401', '未登录或登录已过期', 401)
    return await identity(db, result[1], result[0])
