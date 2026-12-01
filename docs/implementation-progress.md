# LangChat Python 实施进度

更新时间：2026-12-01

## 当前状态

- 当前任务：T1 / M0 工程、契约与可启动基线
- 状态：部分完成；后端基线已实现并自动验证，前端与外部服务联调待继续
- 上游固定提交：`2a6285a6b8c51d51cdc599771bb667a30bc03f5c`

## 已实现

- `backend/` 使用 Python 3.12、uv、FastAPI、Pydantic、SQLAlchemy async。
- `backend/.python-version`、`backend/pyproject.toml`、`backend/uv.lock` 已提交到工作区；异步 SQLAlchemy 依赖显式包含 `sqlalchemy[asyncio]`，锁文件包含 `greenlet`。
- 平台响应 envelope、camelCase、字符串 ID、毫秒时间、请求/追踪 ID、校验错误和通用异常处理已实现。
- `GET /health/live` 已实现；`GET /health/ready` 检查数据库与 Redis，未配置模型不影响就绪检查。
- 完整 `frontend/` pnpm workspace 已从固定上游复制，包含 packages、internal、lockfile 和许可证文件。
- `reference/langchat` 当前 HEAD 已核验为固定 SHA。

## 自动验证

在 `backend/` 执行：

- `uv lock`：通过
- `uv sync --locked`：通过
- `uv run pytest -q`：通过，9 passed
- `uv run ruff check .`：通过

测试运行仅产生上游 Starlette/httpx 兼容性弃用警告；pytest 异步 fixture scope 已显式设置为 function。

## 待完成/待外部配置

- 需要继续把一期前端 API 与后端路由逐项落地，当前仅有 M0 envelope/health 基线。
- 未运行 PostgreSQL、Redis、Java 上游或真实模型服务；ready 和后续集成测试仍需服务配置。
- 前端 `pnpm install --frozen-lockfile`、typecheck、build 尚未在本次基线上运行。
- 前端目前与上游源码无业务差异；可见性控件和 API Key 专用复制接口属于后续对应任务（T4/T6/T11），不在 M0 伪造占位实现。

## 下一步

进入 T2/M1：先写认证、角色/菜单、资源权限和凭据加密的失败测试，再实现最小数据库迁移与登录链路；继续维护本文件并区分代码实现、自动验证和真实联调。
