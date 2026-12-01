# LangChat Python 实施进度

更新时间：2026-12-01

## 当前状态

- 当前任务：T2 / M1 身份、菜单、资源与凭据（代码与自动验证完成），下一项 T3 / M1 文件与基础部署
- 上游固定提交：`2a6285a6b8c51d51cdc599771bb667a30bc03f5c`
- 版本控制：本目录已 `git init`（main），基线已提交，之后每任务一份本地提交；未推送

## T1 / M0：工程、契约与可启动基线

状态：已完成（envelope/health 基线），契约文档 `docs/contracts/platform-api.md` 仍在补充，不阻塞后续任务。

### 已实现

- `backend/` 使用 Python 3.12、uv、FastAPI、Pydantic、SQLAlchemy async；`backend/.python-version`、`pyproject.toml`、`uv.lock` 纳入版本控制。
- 平台响应 envelope、camelCase、字符串 ID、毫秒时间、请求/追踪 ID、校验错误和通用异常处理。
- `GET /health/live`；`GET /health/ready` 检查数据库与 Redis，未配置模型不影响就绪。
- 完整 `frontend/` pnpm workspace 已复制；`reference/langchat` HEAD 为固定 SHA。

### 自动验证

- `uv run pytest -q`：通过（含 T2 共 20 passed）
- `uv run ruff check .`：通过

## T2 / M1：身份、菜单、资源与凭据

状态：代码实现与自动验证完成；真实 PostgreSQL/Redis 与浏览器联调待配置。

### 代码实现

- `app/auth/principal.py`：`Principal(kind, subject_id, organization_id, user_id, permissions)` 冻结数据类，仅由认证结果构造。
- `app/auth/policy.py`：`ResourceRef`、`register_resource`、`resource_predicate`、`authorize`。列表使用同一查询条件，不做逐行后过滤；未知资源类型/动作 fail closed；管理员没有读取他人私有会话的旁路。
- `app/auth/credentials.py`：Fernet 加密 `EncryptedSecret(ciphertext, key_version)`；留空保留、显式清除、密钥版本不符拒绝；`CredentialService.save` 限定组织范围与用途。
- `app/auth/service.py`：Argon2id 密码、随机 256-bit token、数据库仅存 SHA-256 查找散列、会话过期/撤销、禁用账号与角色变更即时生效。
- `app/auth/router.py`：`/api/v1/auth/login|me|logout|access-routes|menus/tree`，用户/角色/菜单 CRUD、用户角色与角色菜单关系；`tokenName=Authorization`；未实现 refresh（前端默认关闭）。
- `app/auth/seed.py`：单组织、ADMIN/USER/OPS/ANALYST 四角色、19 条原菜单与初始授权；重复执行不重复数据，不覆盖运维已修改的行。
- `migrations/versions/0001_auth_initial.py`：显式 DDL，可重复 upgrade、可 downgrade，ORM 与迁移 schema 一致。

### 自动验证

在 `backend/`：

- `uv run pytest tests/integration/test_auth_policy.py tests/integration/test_credentials.py tests/integration/test_migrations.py -q`：11 passed
- `uv run pytest -q`：20 passed
- `uv run ruff check .`：All checks passed
- `LANGCHAT_DATABASE_URL=sqlite+aiosqlite:///./.tmp-t2/t.db uv run alembic upgrade head`：成功
- 连续两次 `uv run python -m app.auth.seed`：users=1, roles=4, menus=19, user_roles=1，无重复
- 覆盖断言：raw token 原样放入 Authorization；`Bearer ` 前缀被拒绝；退出后 401；禁用账号后既有会话 401；角色授予/撤销即时影响服务端；伪造 owner/organization 字段不提权；管理员不能读取他人私有会话；跨组织角色绑定 404；菜单循环与危险外链被拒绝；凭据往返/错误主密钥/留空保留/显式清除。

### 待真实联调

- 未运行 PostgreSQL/Redis 容器与真实浏览器登录；`uv run python -m tests.manual.verify_identity_services` 需要本机 Docker 可用时执行。
- 前端 `pnpm install --frozen-lockfile`、typecheck、build 尚未在本轮运行。

## 下一步

T3 / M1：文件实体/本地存储/授权下载与短期签名 URL，先写 A/B 隔离、路径穿越、超限清理、签名过期测试；再补 Dockerfile、compose、Nginx 与 `.env.example`。随后进入 T4/T5。
