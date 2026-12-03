"""Idempotent first-install data for the auth domain."""

from __future__ import annotations

import asyncio
import sys

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import Menu, Organization, Role, RoleMenu, User, UserRole
from app.auth.service import hash_password
from app.db import Database
from app.settings import Settings

ADMIN_USER_ID = "user_admin"

_ROLE_DATA = (
    (
        "role_admin",
        "超级管理员",
        "ADMIN",
        "LangChat 系统内置管理员角色，拥有全部权限（内置角色，不可编辑/删除）",
    ),
    ("role_user", "普通用户", "USER", "业务使用者：可使用智能应用、知识库与智能问数"),
    ("role_ops", "运维管理员", "OPS", "负责模型、向量存储、技能、MCP 与数据源等基础能力运维"),
    ("role_analyst", "数据分析师", "ANALYST", "面向智能问数与数据洞察场景的分析角色"),
)

# Keep these IDs stable: clients and existing role grants refer to them.
_MENU_DATA = (
    ("menu_ai", "智能应用", None, "/ai", "langchat:ai:view", "CATALOG", 10, "lucide:layout-grid", "BasicLayout", False),
    ("menu_agents", "Agent管理", "menu_ai", "/agents", "aigc:agent:list", "MENU", 11, "lucide:bot-message-square", "/views/agents/index.vue", False),
    ("menu_prompts", "提示词管理", "menu_ai", "/prompts", "aigc:prompt:list", "MENU", 15, "lucide:message-square-text", "/views/prompts/index.vue", False),
    ("menu_knowledges", "知识库", "menu_ai", "/knowledges", "aigc:knowledge:list", "MENU", 12, "lucide:library-big", "/views/knowledges/index.vue", False),
    ("menu_data_analysis", "智能问数", "menu_ai", "/data-analysis", "aigc:data-analysis:use", "MENU", 13, "lucide:chart-no-axes-combined", "/views/data-analysis/index.vue", False),
    ("menu_data_analysis_review", "查询审核", "menu_data_analysis", "/data-analysis/reviews", "aigc:data-analysis:review", "MENU", 14, "lucide:shield-check", "/views/data-analysis/reviews.vue", False),
    ("menu_studio", "图片创作", None, "/studio", "aigc:studio:view", "CATALOG", 15, "lucide:sparkles", "BasicLayout", True),
    ("menu_studio_image", "图片生成", "menu_studio", "/studio/image-generation", "aigc:studio:image", "MENU", 14, "lucide:image-plus", "/views/studio/image-generation/index.vue", True),
    ("menu_studio_ocr", "图片识别", "menu_studio", "/studio/ocr", "aigc:studio:ocr", "MENU", 15, "lucide:scan-text", "/views/studio/ocr/index.vue", True),
    ("menu_model", "模型与能力", None, "/model", "langchat:model:view", "CATALOG", 20, "lucide:cpu", "BasicLayout", False),
    ("menu_models", "模型管理", "menu_model", "/models", "aigc:model:list", "MENU", 21, "lucide:brain-circuit", "/views/models/index.vue", False),
    ("menu_vector_stores", "向量存储", "menu_model", "/vector-stores", "aigc:vector-store:list", "MENU", 22, "lucide:database-zap", "/views/vector-stores/index.vue", False),
    ("menu_skills", "技能管理", "menu_model", "/skills", "aigc:skill:list", "MENU", 23, "lucide:wrench", "/views/skills/index.vue", False),
    ("menu_mcp", "MCP管理", "menu_model", "/mcp", "aigc:mcp:list", "MENU", 24, "lucide:plug-zap", "/views/mcp/index.vue", False),
    ("menu_datasources", "数据源", "menu_model", "/datasources", "aigc:datasource:list", "MENU", 25, "lucide:database", "/views/datasource/index.vue", False),
    ("menu_datasource_detail", "数据源详情", "menu_datasources", "/datasources/:id/detail", "aigc:datasource:list", "MENU", 27, "lucide:database", "/views/datasource/detail.vue", False),
    ("menu_model_monitor", "模型监控", "menu_model", "/model-monitor", "aigc:monitor:model-call", "MENU", 28, "lucide:activity", "/views/monitor/model-call/index.vue", False),
    ("menu_permissions", "系统管理", None, "/permissions", "langchat:permission:view", "CATALOG", 30, "lucide:settings", "BasicLayout", False),
    ("menu_users", "用户管理", "menu_permissions", "/permissions/users", "langchat:user:list", "MENU", 31, "lucide:users", "/views/users/index.vue", False),
    ("menu_roles", "角色管理", "menu_permissions", "/permissions/roles", "langchat:role:list", "MENU", 32, "lucide:shield", "/views/roles/index.vue", False),
    ("menu_permission_menus", "菜单管理", "menu_permissions", "/permissions/menus", "langchat:menu:list", "MENU", 33, "lucide:menu-square", "/views/menus/index.vue", False),
)

_ROLE_MENUS = {
    "role_user": (
        "menu_ai", "menu_agents", "menu_prompts", "menu_knowledges",
        "menu_data_analysis",
    ),
    "role_ops": (
        "menu_model",
        "menu_models",
        "menu_vector_stores",
        "menu_skills",
        "menu_mcp",
        "menu_datasources",
        "menu_datasource_detail",
        "menu_model_monitor",
        "menu_data_analysis_review",
    ),
    "role_analyst": (
        "menu_ai",
        "menu_data_analysis",
        "menu_datasources",
        "menu_datasource_detail",
    ),
}


async def _get(db: AsyncSession, model: type, object_id: str):
    return await db.scalar(select(model).where(model.id == object_id))


async def seed(db: AsyncSession, settings: Settings) -> None:
    """Create missing bootstrap rows without changing rows already owned by an operator."""
    password_secret = settings.bootstrap_admin_password
    if password_secret is not None:
        password = password_secret.get_secret_value()
        if "<" in password or ">" in password:
            raise ValueError("bootstrap admin password must not be a placeholder")
        if len(password) < 12:
            raise ValueError("bootstrap admin password must be at least 12 characters")

    organization_id = settings.default_organization_id
    organization = await _get(db, Organization, organization_id)
    if organization is None:
        db.add(Organization(id=organization_id, name="LangChat"))
        await db.flush()

    created_roles: set[str] = set()
    for role_id, name, code, description in _ROLE_DATA:
        role = await _get(db, Role, role_id)
        if role is None:
            db.add(
                Role(
                    id=role_id,
                    organization_id=organization_id,
                    name=name,
                    code=code,
                    description=description,
                    builtin=True,
                    creator="system",
                    updater="system",
                )
            )
            created_roles.add(role_id)
    if created_roles:
        await db.flush()

    created_menus: set[str] = set()
    for (
        menu_id,
        name,
        parent_id,
        path,
        perms,
        menu_type,
        order_no,
        icon,
        component,
        disabled,
    ) in _MENU_DATA:
        menu = await _get(db, Menu, menu_id)
        if menu is None:
            db.add(
                Menu(
                    id=menu_id,
                    organization_id=organization_id,
                    name=name,
                    parent_id=parent_id,
                    path=path,
                    perms=perms,
                    type=menu_type,
                    order_no=order_no,
                    icon=icon,
                    component=component,
                    is_disabled=disabled,
                    is_ext=False,
                    is_keepalive=menu_id != "menu_datasource_detail",
                    is_show=menu_id != "menu_datasource_detail",
                    creator="system",
                    updater="system",
                )
            )
            created_menus.add(menu_id)
    if created_menus:
        await db.flush()

    # Only newly created roles get the initial grant set; reruns preserve revocations/additions.
    for role_id in created_roles:
        for menu_id in _ROLE_MENUS.get(role_id, ()):
            db.add(RoleMenu(role_id=role_id, menu_id=menu_id))

    password_secret = settings.bootstrap_admin_password
    if password_secret is None:
        return
    password = password_secret.get_secret_value()

    admin = await _get(db, User, ADMIN_USER_ID)
    if admin is None:
        db.add(
            User(
                id=ADMIN_USER_ID,
                organization_id=organization_id,
                username=settings.bootstrap_admin_username,
                password_hash=hash_password(password),
                real_name="LangChat 管理员",
                sex="UNKNOWN",
                phone="13800138000",
                email="admin@langchat.local",
                avatar="https://api.dicebear.com/9.x/glass/svg?seed=LangChat",
                status=1,
                creator="system",
                updater="system",
            )
        )
        await db.flush()
        if await db.scalar(
            select(UserRole).where(
                UserRole.user_id == ADMIN_USER_ID,
                UserRole.role_id == "role_admin",
            )
        ) is None:
            db.add(UserRole(user_id=ADMIN_USER_ID, role_id="role_admin"))


async def run() -> None:
    settings = Settings()
    database = Database(settings)
    session = database.sessions()
    try:
        async with session.begin():
            await seed(session, settings)
    finally:
        await session.close()
        await database.close()


if __name__ == "__main__":
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(run(), loop_factory=loop_factory)
