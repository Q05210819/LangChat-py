# LangChat Python 实施进度

更新时间：2026-12-01

## 当前状态

- 当前任务：T3 / M1 文件与基础部署（代码与自动验证完成），下一项 T4 / M2 模型与 Agent 修订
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

- `uv run pytest -q`：通过（T1 契约测试包含在后续全量结果中）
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

## T3 / M1：文件与基础部署

状态：代码实现与自动验证完成；Docker 基础服务真实启动待本机 Docker 引擎/镜像拉取可用后执行。

### 代码实现

- `app/files/entities.py`：`aigc_oss` 表记录组织/所有者、用途、服务端生成的 `object_key`、原文件名、媒体类型、字节数、SHA-256、扩展名、平台、可选关联资源与撤销时间。
- `app/files/storage.py`：`LocalStorage` 只接受服务端生成的 object key；拒绝分隔符、绝对路径、`.`/`..` 与越出根目录的路径；流式写入临时文件，超限或异常时关闭并删除临时文件，成功后原子替换；提供分块读取与删除。
- `app/files/service.py`：`FileRef(id/object_key/media_type/size/sha256)`、`UploadMetadata`、`FileService.put/open/list_owned/load/load_signed/revoke`；上传时由认证主体决定组织与所有者；读取统一走 `register_resource('file', StoredFile)` 的 owner/组织策略；HMAC 短期签名 URL，过期、篡改、已撤销文件均拒绝；未配置签名密钥时上传在写盘前失败（fail closed）。
- `app/files/router.py`：`POST /api/v1/aigc/oss/upload`（字段名 `file`，返回值兼容原 `AigcOss`）、列表、详情、删除、带鉴权的 `/content` 与不带平台 token 的短期签名 `/content?expires=&signature=`；预览使用 `inline`，不公开上传目录。
- `migrations/versions/0002_files.py`：显式 DDL、索引、唯一 object key 与外键，可 upgrade/downgrade；`migrations/env.py` 注册文件实体供 `alembic check` 使用。
- 部署基线：`backend/Dockerfile`（Python 3.12、uv 锁定依赖、非 root、1 worker）、`deploy/nginx.conf`（21MiB 上限、SSE 不缓冲、仅代理 API）、`compose.yaml`（PG16/pgvector、Redis AOF+noeviction、一次性 migrate/init、API、Nginx、内存限制与日志轮转）、根 `.env.example`、`backend/.env.example` 补充文件配置。
- 新增运行依赖 `python-multipart`（multipart 上传必需）。

### 自动验证

在 `backend/`：

- `uv run pytest tests/integration/test_file_access.py -q`：5 passed
- `uv run pytest tests/integration/test_migrations.py -q`：2 passed
- `uv run pytest -q`：25 passed
- `uv run ruff check .`：All checks passed
- 根目录 `docker compose config --quiet`：通过
- 覆盖断言：A 上传后 B 的详情/内容/列表均不可见；签名地址无平台 token 可预览且为 `inline`；过期/篡改签名 403；删除后行保留 `revoked_at`、内容与签名地址 404；超限上传 413 且不残留临时文件、不写数据库；空文件 400；`../../escape.txt` 仅保留 basename，object key 无路径分隔符；`LocalStorage.path_for` 拒绝 `../outside`、`a/b`、`a\b`、空串、`.`、`..`；未配置签名密钥时上传 500 且不落盘。

### 待真实联调

- 首次执行 `docker compose up -d --build` 时 Docker Desktop 的 Linux 引擎未运行；启动引擎后镜像拉取未在观察窗口内完成，未完成“空卷初始化/登录/上传”的容器联调。需在 Docker 引擎就绪、可拉取固定镜像后重试；不运行 `down -v` 删除业务卷。
- Nginx 静态前端与 TLS 属于后续部署步骤；当前 Nginx 仅代理 API。

## 下一步

T4 / M2：模型与 Agent 修订，先写模型流式适配与 Agent 可见性/权限测试，再实现模型/Agent 实体、适配器与路由；随后 T5 会话与 LangGraph 标准图。
