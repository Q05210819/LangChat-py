# LangChat Python 后端（多租户 SaaS）

LangChat 的 Python 后端实现，按 `docs/` 中的设计决策与执行计划落地。目标是在保留原前端契约的前提下，提供可部署的模块化单体：身份与权限、模型/Agent、会话与流式运行、知识库与检索、技能与 MCP 工具、数据源问数、对外 OpenAI 兼容 API、Agent 市场与调用监控。

当前状态与逐任务证据见 [`docs/implementation-progress.md`](docs/implementation-progress.md)；外部连接的三栏状态见 [`docs/integration-matrix.md`](docs/integration-matrix.md)。**一期本地验收已完成（2026-12-02）**：容量、20k 分段、恢复演练、Playwright E2E 与 MinIO/Milvus/Docling/MySQL/Oracle 联调均有真实结果；真实模型供应商、SQL Server 与 LibreOffice 仍待配置，详见“当前限制”。

> **多租户 SaaS 现状（2026-12-06）**：在既有能力之上已实现并合并 SaaS 五波（PR #1–#6）：共享库 + 行级 `organization_id` 隔离（Wave 2 起 PostgreSQL RLS 强制执行、租户过滤 fail-closed）、自助注册（邮箱验证 + 邀请 + Turnstile + 试用）、套餐/用量/配额与唯一出口计量、计费与订阅生命周期、租户生命周期（停用/导出/擦除）与按租户可观测。迁移 HEAD 为 **`0036_content_check_keyver`**。**计费目前仅有 `fake` provider（确定性、不发真实支付请求；默认 `unset` 时 fail-closed 返回 503，真实支付未接）**；**邮件默认 `LOG`（log-only、不触网；SMTP 可配置但仓库不含真实凭据）**。

## 技术栈与目录

- Python 3.12、uv、FastAPI、Pydantic 2、SQLAlchemy 2 async、Alembic。
- LangGraph 运行图、Celery/Redis（可选，默认在 API 进程内以并发 2 执行索引任务，由 `LANGCHAT_JOB_INLINE_CONCURRENCY` 控制）。
- 模块化单体：`backend/app/` 下按 `auth`、`models`、`agents`、`runtime`、`knowledge`、`files`、`skills`、`mcp`、`analysis`、`observability` 等划分。
- 前端为固定上游提交的完整 workspace 副本，仅做记录在案的最小兼容改动（见 [`docs/frontend-changes.md`](docs/frontend-changes.md)）。

```
backend/        FastAPI 应用、迁移、测试
frontend/       原 langchat-ui workspace（上游固定提交）
deploy/         Nginx、备份恢复、可选服务说明
docs/           设计、任务、契约、进度、集成矩阵
compose.yaml    默认单机部署（PostgreSQL + Redis + API + Nginx）
```

## 快速启动（Docker Compose）

前置：Docker Desktop / Docker Engine 与 Compose v2。

```bash
cp .env.example .env
# 编辑 .env，至少设置：
#   POSTGRES_PASSWORD=<强密码>
#   LANGCHAT_ENCRYPTION_MASTER_KEY=<持久 Fernet 密钥>
#   LANGCHAT_BOOTSTRAP_ADMIN_PASSWORD=<至少 12 位>

# 先在宿主机构建前端 dist（不在 Docker 内构建，见“前端静态资源”一节）
cd frontend && pnpm install --frozen-lockfile && pnpm --filter @vben/web-naive build
cd .. && docker compose up -d --build
```

生成主密钥：

```bash
uv run --project backend python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

首次启动会依次执行迁移（`migrate`）和种子（`init`），随后启动 API 与 Nginx。访问 `http://localhost:8080`（端口由 `LANGCHAT_HTTP_PORT` 控制），使用 `LANGCHAT_BOOTSTRAP_ADMIN_USERNAME` / `LANGCHAT_BOOTSTRAP_ADMIN_PASSWORD` 登录。

> 主密钥用于加密供应商凭据与派生文件签名密钥。**必须持久保存并备份；重启时不要更换**，否则已保存的凭据无法解密。种子只在管理员缺失时创建账号，重复执行不会重置密码。

常用运维命令：

```bash
docker compose ps
docker compose logs -f api
docker compose exec api alembic upgrade head
docker compose down            # 保留卷
docker compose down -v         # 删除数据卷，仅用于隔离测试
```

## 前端静态资源（预构建 dist）

前端为 `frontend/` 下的完整 vben workspace，应用为 `@vben/web-naive`（`frontend/apps/langchat`）。**本项目不在 Docker 内构建前端**：先在本机构建出 `frontend/apps/langchat/dist`，再由 nginx 服务把它以只读方式挂载到容器内的 `/usr/share/nginx/html` 提供静态资源（`compose.yaml` 的 `nginx` 服务已配置该 bind mount）。

构建与环境变量无关（hash 路由、`VITE_BASE=/`、API base `/api`），因此 `/api/...` 请求仍回到同一个 nginx 再转发给 `api:8000`。构建步骤：

```bash
cd frontend && pnpm install --frozen-lockfile && pnpm --filter @vben/web-naive build
cd .. && docker compose up -d --build
```

- 构建完成后 UI 通过 `http://localhost:<LANGCHAT_HTTP_PORT>`（默认 `8080`）访问，与 API 同源。
- `/api/` 与 `/health/` 路由保持不变，仍反代到 `api:8000`。
- 若 `dist` 尚未构建（目录缺失或为空），nginx 仍会正常启动，只是 `/` 返回 404（不会崩溃或重启循环）。因此部署顺序必须是“先构建、后 `compose up`”。
- 说明见 [`deploy/web-static.md`](deploy/web-static.md)。

## 本地开发（不使用 Docker）

需要可用的 PostgreSQL（建议带 pgvector）与 Redis；测试套件默认使用 SQLite，不需要这些服务。

```bash
cd backend
cp .env.example .env           # 填写数据库、Redis、主密钥
uv sync --frozen
uv run alembic upgrade head
uv run python -m app.auth.seed
uv run uvicorn app.main:app --reload --port 8000
```

健康检查：`GET /health/live`（进程存活）、`GET /health/ready`（数据库与 Redis；未配置模型不影响就绪）。

## 配置

所有配置使用 `LANGCHAT_` 前缀的环境变量，完整示例见 [`.env.example`](.env.example) 与 [`backend/.env.example`](backend/.env.example)。常用项：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `LANGCHAT_DATABASE_URL` | `postgresql+psycopg://langchat@localhost:5432/langchat` | 业务数据库 |
| `LANGCHAT_REDIS_URL` | `redis://localhost:6379/0` | 会话、准入与可选 Celery broker |
| `LANGCHAT_ENCRYPTION_MASTER_KEY` | 无 | 旧版单密钥 Fernet 主密钥；未配置且未配置 `LANGCHAT_ENCRYPTION_KEYS` 时凭据保存失败（fail closed） |
| `LANGCHAT_ENCRYPTION_KEYS` / `LANGCHAT_ENCRYPTION_ACTIVE_VERSION` | 无 | 多版本密钥环（`v1:<key>,v2:<key>`）与当前加密版本；轮换见 `docs/phase2-upgrade-runbook.md` §4.1 |
| `LANGCHAT_BOOTSTRAP_ADMIN_USERNAME/PASSWORD` | `admin` / 无 | 仅用于创建缺失的管理员 |
| `LANGCHAT_FILE_ROOT` | `data/files` | 本地文件卷 |
| `LANGCHAT_MAX_FILE_BYTES` | 20 MiB | 单文件上限 |
| `LANGCHAT_GLOBAL_RUN_LIMIT` / `LANGCHAT_PRINCIPAL_RUN_LIMIT` | 5 / 2 | 全局与单主体并发运行上限 |
| `LANGCHAT_RUN_TIMEOUT_SECONDS` | 180 | 单次运行上限 |
| `LANGCHAT_CELERY_ENABLED` | `false`（开发/测试）；compose 生产默认 `true` | 开启后索引 / reparse / 媒体 / 沙箱等重任务投递到 Celery/Redis，由独立 `worker` 执行；关闭时在 API 进程内联执行 |
| `LANGCHAT_RETENTION_ENABLED` | `false`（开发/测试）；compose 生产默认 `true` | 开启后 Celery beat 每日执行保留期物理硬删除；关闭时清理任务空转 |
| `LANGCHAT_RETENTION_DRY_RUN` | `false` | `true` 时只统计过期候选，不删除任何行或对象字节 |
| `LANGCHAT_JOBS_INLINE_WORKER` | `true` | 未启用 Celery 时在 API 进程内执行任务（含重任务） |

可选连接（默认全部关闭或本地）：`LANGCHAT_VECTOR_BACKEND`（`PGVECTOR`/`MILVUS`）、`LANGCHAT_FILE_STORAGE`（`LOCAL`/`S3`）、`LANGCHAT_DOCUMENT_PARSER`（`BUILTIN`/`DOCLING`/`AUTO`）、`LANGCHAT_OFFICE_CONVERTER_COMMAND`。启用步骤见 [`deploy/optional-services.md`](deploy/optional-services.md)。

## 独立 worker（Celery 重任务隔离，A5）

索引 / reparse / 媒体生成 / 沙箱执行此前与 API 同进程内联执行，压低 API 吞吐。A5 把它们搬到独立 Celery worker：**开启时 API 只 `apply_async` 入队并立即返回任务 id，由 `worker` 服务领取执行；关闭时保持原有内联行为不变。**

- **开关**：`LANGCHAT_CELERY_ENABLED`。代码默认 `false`（测试/本地开发内联、无需 broker）；compose 生产模板默认 `true`（`${LANGCHAT_CELERY_ENABLED:-true}`）。
- **Broker / result backend**：复用 `LANGCHAT_REDIS_URL`，无需单独配置 broker URL。投递安全：`task_acks_late=True`、`task_reject_on_worker_lost=True`、`worker_prefetch_multiplier=1`，叠加 Job 行的租约与 `attempt_token` 围栏，重投递/晚到消息只会丢失领取，不会重复执行。
- **任务**（Celery 任务名，见 `celery_app.tasks`）：`langchat.index_document`、`langchat.reparse_document`、`langchat.generate_media`、`langchat.run_sandbox`。工作流 run 等仍由 `reconciler` 服务执行，不进入 Celery。
- **运行**：compose 已含 `worker` 服务（`celery -A app.jobs.celery_app:celery_app worker -Q langchat`）。不经 Docker 时手动启动：

  ```bash
  cd backend
  LANGCHAT_CELERY_ENABLED=true uv run celery -A app.jobs.celery_app:celery_app worker --loglevel=INFO --concurrency=2 -Q langchat
  ```

- **不启动 worker 时**：`LANGCHAT_CELERY_ENABLED=false` 让重任务回到 API 内联执行；若开启 Celery 却没启动 `worker`，重任务会停留在队列中，直到 `worker` 上线或 `reconciler` 兜底领取。重试与周期对账仍在 `reconciler` 服务；A2 的保留清理由独立的 `beat` 服务驱动（见下节）。

## 数据保留与定期清理（A2）

`docs/08-phase2-plan.md` §5 的保留矩阵在代码中落为**物理硬删除**：到期数据不仅不可检索，行与对象字节都会被真正删除。

- **总开关**：`LANGCHAT_RETENTION_ENABLED`。代码默认 `false`（测试/本地不会隐式删除数据）；compose 生产模板默认 `true`（`${LANGCHAT_RETENTION_ENABLED:-true}`）。**dry-run**：`LANGCHAT_RETENTION_DRY_RUN` 默认 `false`，设为 `true` 时只统计候选，不删除任何行或对象字节。
- **调度**：Celery beat 服务 `beat` 每日 `LANGCHAT_RETENTION_CLEANUP_HOUR_UTC`（默认 3 点 UTC）把 `langchat.retention_cleanup` 投递到 `langchat` 队列，由同一 `worker` 执行。开关关闭时任务直接返回 `disabled`，因此调度可常开。
- **保留矩阵（天）**：memory 180；terminal checkpoint（含 LangGraph saver 表与 thread 映射）7；terminal run_event 90；model_call / security_event 365；workspace / media / OSS 对象 90；backup 30。可按 `LANGCHAT_RETENTION_*_DAYS` 覆盖。
- **执行方式**：每类按 `LANGCHAT_RETENTION_BATCH_SIZE`（默认 200）分页、每批一个短事务，`FOR UPDATE SKIP LOCKED` 支持多副本并发；删除顺序子表先于父表，checkpoint ref 之前先删 LangGraph saver 行。
- **例外**：`ORG` 共享记忆永不周期性删除（文档规定的组织共享例外，仅计数告警）；外部对象存储未配置时跳过 OSS 行与字节并告警（不新造 provider）；backup 无本地制品表，`tenant_backup` 只是流式导出，旧备份的物理消失由外部基础设施轮转负责，不承诺即时回删。

## 模型与 Agent

- 支持的供应商：OpenAI、OpenAI 兼容、DeepSeek、DashScope、智谱、火山引擎、MiniMax、Ollama、Gemini。每个供应商有显式端点与能力声明；未实现的供应商（如 Azure OpenAI、Anthropic）返回明确错误，不会回退到其他供应商。
- embedding 能力按供应商单独声明：DeepSeek/MiniMax 不提供 embedding，调用会在发往上游前被拒绝；Ollama 不自动拉取模型。
- 模型凭据通过平台接口保存，使用主密钥加密；列表不返回明文。
- Agent 修订不可变；私有/组织共享由 `PRIVATE`/`ORG` 控制，发布引用私有知识库会被拒绝。

## 权限、多租户与数据可见性

- **多租户 SaaS**：单库多组织，所有租户表带 `organization_id` 行级隔离；Wave 2 起在 PostgreSQL 上由 RLS + fail-closed 租户过滤强制执行，缺少租户上下文的租户查询会被拒绝（仅 auth 引导/迁移/平台管理等显式 `tenant_bypass` 例外）。
- 账号（`accounts`）为全局身份，可属于多个组织（`user_organizations`），每组织独立角色；内置 `ADMIN`、`USER`、`OPS`、`ANALYST` 角色，权限在服务端判定。
- 资源可见性为 `PRIVATE`（仅所有者）或 `ORG`（组织内可见）；会话默认私有，管理员没有读取他人私有会话的旁路。
- 运营/监控权限只允许聚合数据（按租户的低基数指标），不自动获得他人消息正文或密钥明文。
- 对外 `/v1/chat/completions` 使用 Agent API Key，错误对象为 OpenAI 形状，不包平台 envelope。

## 扩展连接

Milvus、S3/MinIO、Docling、LibreOffice 旧版 Office 转换与 MySQL/Oracle/SQL Server 驱动均为按需启用，默认部署不启动这些服务。配置、验证命令与待联调条件见 [`deploy/optional-services.md`](deploy/optional-services.md) 和 [`docs/integration-matrix.md`](docs/integration-matrix.md)。

## 自助注册、套餐与计费（SaaS）

- **自助注册与试用（Wave 1-G）**：`/api/v1/auth/signup` 等接口支持访客注册 → 邮箱验证 → 建组织成为 owner/admin；含组织 slug 校验、邀请、每账号一次性试用（`account_trial_grants` 的 `(account_id, plan_code)` 唯一约束防重复发放）、注册频控、登录锁定与可选 Cloudflare Turnstile 服务端校验。
- **套餐 / 用量 / 配额（Wave 3，迁移 0031）**：`plans / plan_quotas / subscriptions / usage_counters / usage_events`；所有供应商出口经唯一计量适配器（chat/workflow/OCR/图像/视频/embedding/rerank）reserve-before / settle-after 计量，超限在 run/存储/席位/API Key/Job 并发处返回 `QUOTA_EXCEEDED`。
- **计费与订阅生命周期（Wave 4，迁移 0032）**：订阅状态机 trial→active→past_due→suspended→canceled，durable tick 驱动、幂等；`SUSPENDED` 可读不可消费；发票对账与 `/billing/usage`、`/billing/subscription` 页面。**计费 provider 现状：`LANGCHAT_BILLING_PROVIDER` 仅支持 `unset`（默认，全部调用 fail-closed 返回 `BILLING_PROVIDER_UNCONFIGURED`/503）与 `fake`（确定性开发桩，不发真实支付请求）；真实支付服务商（Stripe/Paddle 等）尚未接入。**

## 邮件与验证码（SaaS）

- 邮件通过 `Mailer` 抽象发送：默认 `LANGCHAT_MAIL_BACKEND=LOG`，**仅写日志、不触网（log-only）**；设为 `SMTP` 时使用 `LANGCHAT_SMTP_*` 投递，**仓库不提供真实 SMTP 凭据，需部署方自行配置**。
- Cloudflare Turnstile 为服务器端校验；`LANGCHAT_TURNSTILE_SECRET` 为空时仅在本地开发使用 dev-permissive 模式，生产必须配置真实 secret。

## 租户生命周期与可观测（Wave 5，迁移 0033）

- 租户停用/删除：软删除在 `LANGCHAT_TENANT_DELETION_GRACE_DAYS` 宽限期内可取消，物理清除为可恢复的分步异步 Job；提供 DSAR 导出与擦除接口；每租户备份/恢复/导出 CLI（原子目录 + 哈希清单）。
- 按租户可观测：ContextVar 注入日志/Celery/子进程，低基数租户指标；管理员可查看每租户指标与运行聚合。

## 测试与检查

在 `backend/`：

```bash
uv run pytest -q                              # 全量
uv run pytest tests/connectors -q             # 外部连接契约测试
uv run pytest tests/connectors/test_real_services.py -q -m external_service  # 需真实服务
uv run ruff check app tests migrations
```

外部服务测试未设置环境变量时会以中文原因跳过；**跳过不等于通过**。前端（在 `frontend/`）：

```bash
pnpm install --frozen-lockfile
pnpm --filter @vben/web-naive typecheck
pnpm --filter @vben/web-naive build
```

## 备份与恢复

数据库、文件卷与加密主密钥必须一起备份；只恢复其中一部分会导致凭据无法解密或文件 404。步骤与演练检查表见 [`deploy/backup-restore.md`](deploy/backup-restore.md)。

## 前端与许可

`frontend/` 来自固定上游提交，保留上游 `LICENSE`、`NOTICE` 与 Apache-2.0 许可文件。对上游的改动仅限 [`docs/frontend-changes.md`](docs/frontend-changes.md) 记录的最小兼容项（知识库可见性、API Key 明文按需读取）。未在本仓库重新分发模型或第三方数据。

## 当前限制

- 容量、恢复与浏览器 E2E 已在真实 PostgreSQL/Redis 栈上完成，数字与限制见 [`docs/capacity-report.md`](docs/capacity-report.md) 与 [`docs/restore-report.md`](docs/restore-report.md)。测量使用受控 OpenAI 兼容 stub，**不是真实模型**；真实供应商 Key 仍待配置。
- MinIO、Milvus、Docling、MySQL、Oracle 已完成真实联调（5 passed）；SQL Server 缺 `aioodbc`/ODBC Driver 18、LibreOffice 缺 `soffice`，均明确跳过，不计通过。
- 单 Agent API Key 的 principal 并发上限为 2，3/5 路压测实际只有 2 路并行；更高并发需多把 Key/多个主体。
- 监控聚合在 10 万行下冷查询 8.52 s、热查询中位数 2.32 s，属已知性能缺口；`0034` 已补 `aigc_model_call(create_time)` 索引，但概览全窗口聚合无 LIMIT，索引不保证消除序扫（100k/1M 抽样实测未复现正向收益），热查询优化仍待办。pgvector 已有 HNSW 余弦索引（`0035`），可用 `LANGCHAT_KNOWLEDGE_VECTOR_HNSW_ENABLED=False` 回退精确扫描；超 2000 维仍为精确扫描。
- 前端 typecheck、production build 与 Playwright E2E（11 passed）已通过；S3 预览、Docling 进度、Milvus 检索等外部服务页面未做浏览器验证。
- 一期本地验收已完成；生产部署仍需补真实模型联调、SQL Server/LibreOffice（如需要）与监控查询优化。
- **SaaS 计费仍为 `fake` provider（默认 `unset` 时 fail-closed），未接真实支付服务商；邮件默认 `LOG`（log-only），未接真实 SMTP。** 上线前需由 owner 提供支付/邮件凭据并接入真实 provider。

## 故障处理

- **启动即失败**：检查 `.env` 是否存在、`POSTGRES_PASSWORD` 与主密钥是否设置；`docker compose logs migrate api`。
- **登录后接口 401**：确认会话未过期、账号未被禁用；角色/菜单变更即时生效。
- **上传失败 500/503**：本地存储检查 `LANGCHAT_FILE_ROOT` 可写与签名密钥；S3 检查四项配置是否齐全。
- **索引一直排队**：默认在 API 进程内执行，检查 API 日志与 `LANGCHAT_JOBS_INLINE_WORKER`；启用 Celery 时确认 Redis 与 worker。
- **模型 502/429**：检查供应商端点、Key 与配额；平台不会静默切换供应商。
- **知识检索为空**：确认文档已启用、索引任务成功、向量后端一致（切换 Milvus 后需重建索引）。
