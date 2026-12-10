# LangChat → LangNexa 全量重命名说明

- 基线：`origin/main` @ `f4026f8`（含 PR #26）
- 分支：`rename/langnexa`
- 工作区：独立 worktree `D:\orca\LangChat-py\rename-langnexa`（未改动运行目录 `D:\python\LangChat-py` 的源码）
- 目标：代码层面统一为 `LangNexa` / `langnexa` / `LANGNEXA_`，同时保留会破坏既有数据、许可署名与上游溯源的标识符。

## 1. 盘点（变更前）

大小写不敏感检索 `langchat` / `LangChat` / `LANGCHAT`（排除 `.git`、`node_modules`、`dist`、`build`、`.local`、`__pycache__`、`.venv`）。按类别归纳：

| 类别 | 典型位置 | 处理 |
| --- | --- | --- |
| 展示文案 | 页面 `<title>`、favicon `aria-label`、PWA manifest `name`/`short_name`、登录页、侧边栏、关于页、`VITE_APP_TITLE`、FastAPI `title`、默认组织名/管理员昵称 | 全部改为 `LangNexa` |
| 代码标识 | 应用目录 `frontend/apps/langchat`、导入路径、`pnpm` workspace importer、`package.json` name、Dockerfile/CI/nginx 静态路径、Celery app/queue/task 名 | 改为 `langnexa`（目录用 `git mv` 保留历史） |
| 运行时配置 | 环境变量前缀 `LANGCHAT_*`、`localStorage`/`sessionStorage`/cookie key、`VITE_APP_NAMESPACE`/`VITE_APP_STORE_SECURE_KEY` | 改为 `LANGNEXA_*` / `langnexa-*`（登录态失效可接受） |
| 外部资源名 | 镜像 tag、测试 compose 服务/容器/卷、nginx upstream | 改为 `langnexa-*` |
| 文档 | README、CONTEXT、CLAUDE-*、`docs/**`、`deploy/**` | 随主体重命名 |
| **例外（保留）** | 见第 3 节 | 不改 |

说明：本仓库前端是 Vben Admin 的完整 workspace 副本，依赖作用域是 `@vben/*`，**不存在** `@langchat/*` 包作用域，因此该子项为空操作。`@vben/*` 一律保留。

## 2. 变更统计

- 变更路径 **413** 条（约 412 个文件）：重命名 **304**（其中 `frontend/apps/langchat` → `frontend/apps/langnexa` 共 303 个文件，`docs/langchat-python-design.md` → `docs/langnexa-python-design.md` 1 个），内容修改 **104**，新增 **4**（迁移 `0038`、`0039`，本说明 `docs/rename-langnexa.md`，以及因内容重写被识别为新增的 `product.ts`），删除 **1**（`product.ts` 旧路径；与上一条实为同一文件的移动）。
- 文本替换发生次数（diff 统计）：`LANGCHAT` 582、`LangChat` 80、`langchat` 299。
- 全仓库现存的 `langnexa` 标识：49 个文件含展示名 `LangNexa`，74 个文件含小写 `langnexa`，64 个文件含 `LANGNEXA_`；去重后 `LANGNEXA_*` 环境变量键 146 个。

主要落点：

- **展示**：`frontend/apps/langnexa/index.html`、`public/manifest.webmanifest`、`src/preferences.ts`（`app.name`）、`src/constants/product.ts`、关于页/架构图，`backend/app/main.py`（`FastAPI(title="LangNexa Python")`）、`backend/app/auth/seed.py`（默认组织/管理员）。
- **代码**：应用目录整体 `git mv`；`frontend/pnpm-lock.yaml` importer `apps/langnexa`；`backend/pyproject.toml` / `uv.lock` 包名 `langnexa-backend`；`backend/app/jobs/celery_app.py`（`Celery('langnexa')`、`task_default_queue='langnexa'`）；`deploy/nginx.conf` upstream `langnexa_api` 与静态目录。
- **运行时配置**：`backend/app/settings.py` 的 `env_prefix="LANGNEXA_"`；`.env.example` / `backend/.env.example` 全部键名；前端 `.env*` 的 `VITE_APP_TITLE`/`VITE_APP_NAMESPACE`/`VITE_APP_STORE_SECURE_KEY`。
- **外部资源名**：`compose.yaml` 镜像 `langnexa-backend:local`；`deploy/test-postgres.compose.yaml` 服务/容器/卷/账号全部 `langnexa-*`。
- **RBAC 权限码**：种子与接口校验统一为 `langnexa:<resource>:<action>`；因权限码持久化在 `menus.perms`，新增迁移 `0038_perm_prefix_rename`（见第 4 节）。

## 3. 必须保留的 `langchat` 命中（例外及理由）

最终检索（同样排除构建产物）剩余命中全部属于以下五类，均已逐条核对：

1. **既有数据/运行资源标识（改则丢数据）**
   - `compose.yaml`：`name: langchat`（Compose 项目名）、`POSTGRES_USER`/`POSTGRES_DB=langchat`、健康检查 `pg_isready -U langchat -d langchat`、`LANGNEXA_DATABASE_URL` 中的库名/用户名。
   - `backend/app/settings.py` 默认 DSN、`backend/app/backup/sources.py` 的 `COMPOSE_PROJECT_NAME or 'langchat'` 默认值、`backend/tests/unit/test_backup_sources.py` 与 `test_workflow_checkpoint_pool.py` 的测试夹具。
   - `.env.example`、`backend/.env.example`、`deploy/backup-restore.md`、`docs/restore-report.md`、`docs/capacity-report.md`、`README.md` 中的容器名 `langchat-postgres-1`、文件卷 `langchat_files`、网络 `langchat_default`。
   - 理由：Docker 卷名与 Postgres 数据库名一旦改变，现有本地数据卷将不被识别（等同空库），环境规则明确“数据卷永不触碰”。因此仅改引用它们的**变量名**，值保持原样。

2. **上游项目溯源（真实存在的第三方标识）**
   - `CLAUDE-HANDOFF.md`、`CLAUDE-IMPLEMENTATION-PROMPT.md`、`docs/00-source-audit.md`、`docs/01-design-decisions.md`、`docs/04-frontend-contracts.md`、`docs/06-implementation-tasks.md`、`docs/07-claude-execution-plan.md`、`docs/frontend-changes.md`、`docs/implementation-progress.md`、`docs/langnexa-python-design.md` 中的 `https://github.com/LangChat/langchat`、`reference/langchat`、`langchat-ui`、`langchat-auth`/`langchat-aigc`/`langchat-core`/`langchat-datasource`/`langchat-common`、固定提交 SHA。
   - `docs/05-upstream-route-index.md`、`docs/upstream-routes.json`：上游路由索引原始快照，整体保留。
   - 理由：这些是二次开发所依据的上游仓库/模块的真实名称与路径，改写会破坏溯源与获取指令的准确性。

3. **许可证与版权署名（法律要求）**
   - `frontend/LICENSE.upstream-apache-2.0`、`frontend/NOTICE.upstream`（`Copyright 2026 LangChat Team`、`langchat-ui`）。
   - 4 个源文件头部的 `© 2024-present LangChat团队. 版权所有.`（`LcCard/index.vue`、`shared/auth/manage-card.vue`、`layouts/auth.vue`、`layouts/auth-illustration.vue`）。
   - 理由：开源二次开发不得移除原始版权与归属声明。

4. **本次重命名迁移自身的字面量**
   - `backend/migrations/versions/0038_perm_prefix_rename.py` 中的 `'langchat:'` / `'langnexa:'`：迁移的输入/输出值，必然出现。
   - `backend/migrations/versions/0039_display_brand_rename.py` 中的 `admin@langchat.local`：迁移需要匹配的旧种子邮箱。
   - 本说明 `docs/rename-langnexa.md` 自身（55 处）：全文就是在列举被改/保留的标识符。

5. **冻结快照、仓库名与产物文件名**
   - `implementation/**`（含 `docs/05-upstream-route-index.md`、`docs/upstream-routes.json`、`MANIFEST.sha256` 等，共 14 个文件）：按约束保持原样的冻结快照，其 `MANIFEST.sha256` 校验冻结内容，改动即破坏快照完整性。
   - `deliverables/langchat-python-design-v1.0.zip.sha256`：产物压缩包的文件名与校验值，改则与实际 `.zip` 不匹配。
   - `docs/08-phase2-plan.md`、`docs/phase2-upgrade-runbook.md`、`README.md` 中的 `LangChat-py`：GitHub 仓库名，按约束不改。

仓库名 `LangChat-py`（GitHub）按约束不改，文档中出现的仓库名亦保留。

## 4. 数据兼容：权限码与展示名迁移

**`0038_perm_prefix_rename`**：`menus.perms` 存的是权限码字符串，接口用 `require_permission` 与用户权限集合比对；而 `app.auth.seed` 只在菜单缺失时插入、不会更新已有行。若仅改代码，已有数据库仍是 `langchat:*`，重新部署后鉴权会全部失败。

- `UPDATE menus SET perms = replace(perms, 'langchat:', 'langnexa:') WHERE perms LIKE 'langchat:%'`；
- `menus` 为 FORCE RLS 表，PostgreSQL 下先 `SELECT set_config('app.tenant_bypass', 'on', true)`（与 `0036` 一致），SQLite 跳过；
- `downgrade` 反向替换；
- 全新部署时 `migrate` 先于 `init`/seed，`menus` 尚未写入，语句为空操作，seed 直接插入 `langnexa:*`。

**`0039_display_brand_rename`**：seed 还把品牌字符串写进了数据列（内置管理员昵称/邮箱/头像 seed、默认组织名、内置角色描述），侧边栏与个人资料会直接显示。迁移仅更新字面包含 `LangChat` 的既有行：

- `users.real_name`、`users.avatar`：`LangChat` → `LangNexa`；
- `users.email`：仅把种子地址 `admin@langchat.local` 换成 `admin@langnexa.local`，不动用户自有邮箱；
- `organizations.name`、`roles.description`：`LangChat` → `LangNexa`；
- `users`/`roles` 为 FORCE RLS 表，PostgreSQL 下设置同一 bypass GUC；`downgrade` 反向。

## 5. 未触碰范围

- `implementation/**`（冻结快照，含 `MANIFEST.sha256`）与 `deliverables/langchat-python-design-v1.0.zip(+.sha256)` 保持原样。
- 未改名 Docker 卷、未执行 `down -v` / `volume rm|prune` / `system prune`，未改动其他工作区与 git 历史。
- 运行目录 `.env`（未跟踪、含真实值）只改**键名**，未打印、未提交其值。

## 6. 验证记录

**静态检查**

- `ruff check`：后端变更的 61 个 Python 文件全部通过。
- `vue-tsc --noEmit`：前端应用类型检查通过。
- `vite build`（production）：构建成功，产物 `index.html` 的 `<title>` 为 `LangNexa`，`dist/` 中 `langchat` 命中 0 个文件、`LangNexa` 命中 23 个文件。
- ESLint（变更的 15 个 ts/vue/mjs 文件）：仅 12 条**改动前已存在**的风格问题（import 排序、`process` 全局、`assert()` 写法），已逐条对照基线 `f4026f8` 确认与本次重命名无关，未做无关改动。

**测试**

- `pytest tests/integration/test_auth_policy.py tests/integration/test_tenant_isolation.py tests/unit/test_backup_sources.py`：29 passed。
- `pytest tests/integration/test_migrations.py::test_sqlite_upgrade_is_repeatable_matches_orm_and_downgrades`：1 passed（含新 HEAD）。
- SQLite 上对 `0038`/`0039` 执行 `upgrade head → downgrade -1 → upgrade head` 均成功。

**构建与运行**

- `docker compose build api` 成功，镜像 `langnexa-backend:local`；从 worktree 以同一 Compose 项目 `langchat` 运行，复用原有数据卷。
- `alembic upgrade` 实际在既有 PostgreSQL 上执行：`0037 → 0038 → 0039`。
- `up -d --force-recreate api worker beat reconciler` + 重建 nginx（bind 路径已变更，restart 不足以换挂载）后，7 个容器均 Up/healthy；`http://localhost:18080/`、`/health/ready`、`/health/live` 均 200。

**数据完好**

| 指标 | 迁移前 | 迁移后 |
| --- | --- | --- |
| `accounts` | 5 | 5 |
| `organizations` | 3 | 3 |
| `menus` | 102 | 102 |
| `menus.perms` 为 `langchat:%` | 21 | 0 |
| `menus.perms` 为 `langnexa:%` | 0 | 21 |
| 用户/组织/角色中的 `LangChat` 展示串 | 存在 | 0 |

未执行 `down -v`、`volume rm/prune`、`system prune`；卷 `langchat_pgdata`、`langchat_redisdata`、`langchat_files` 原样保留。运行目录 `.env` 仅改键名前缀，值未打印、未提交。

**界面（Playwright，localhost:18080）**

- 登录页：`<title>` = `登录 - LangNexa`，DOM 中 `langchat` 命中 0，含 `LangNexa`。
- 登录后概览页：`<title>` = `概览 - LangNexa`，侧边栏/用户卡片显示 `LangNexa`，DOM `langchat` 命中 0，`LangNexa 管理员` 正常显示。
- 用户管理页：DOM `langchat` 命中 0。
- 浏览器 `pageerror` 为空。
- 截图：`frontend/.local/rename-verify/login.png`、`home.png`、`users.png`（`.local` 已忽略，不入库）。
- PWA manifest：生产构建 `VITE_PWA=false`，不产出 manifest；其 `name`/`short_name` 由 `VITE_APP_TITLE` 生成，已为 `LangNexa`。