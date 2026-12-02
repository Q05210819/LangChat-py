# LangChat Python 后端（一期）

LangChat 的 Python 后端实现，按 `docs/` 中的设计决策与执行计划落地。目标是在保留原前端契约的前提下，提供可部署的模块化单体：身份与权限、模型/Agent、会话与流式运行、知识库与检索、技能与 MCP 工具、数据源问数、对外 OpenAI 兼容 API、Agent 市场与调用监控。

当前状态与逐任务证据见 [`docs/implementation-progress.md`](docs/implementation-progress.md)；外部连接的三栏状态见 [`docs/integration-matrix.md`](docs/integration-matrix.md)。**一期本地验收已完成（2026-12-02）**：容量、20k 分段、恢复演练、Playwright E2E 与 MinIO/Milvus/Docling/MySQL/Oracle 联调均有真实结果；真实模型供应商、SQL Server 与 LibreOffice 仍待配置，详见“当前限制”。

## 技术栈与目录

- Python 3.12、uv、FastAPI、Pydantic 2、SQLAlchemy 2 async、Alembic。
- LangGraph 运行图、Celery/Redis（可选，默认在 API 进程内以并发 1 执行索引任务）。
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
docker compose up -d --build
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
| `LANGCHAT_ENCRYPTION_MASTER_KEY` | 无 | Fernet 主密钥；未配置时凭据保存失败（fail closed） |
| `LANGCHAT_BOOTSTRAP_ADMIN_USERNAME/PASSWORD` | `admin` / 无 | 仅用于创建缺失的管理员 |
| `LANGCHAT_FILE_ROOT` | `data/files` | 本地文件卷 |
| `LANGCHAT_MAX_FILE_BYTES` | 20 MiB | 单文件上限 |
| `LANGCHAT_GLOBAL_RUN_LIMIT` / `LANGCHAT_PRINCIPAL_RUN_LIMIT` | 5 / 2 | 全局与单主体并发运行上限 |
| `LANGCHAT_RUN_TIMEOUT_SECONDS` | 180 | 单次运行上限 |
| `LANGCHAT_CELERY_ENABLED` | `false` | 开启后索引任务投递到 Celery/Redis |
| `LANGCHAT_JOBS_INLINE_WORKER` | `true` | 未启用 Celery 时在 API 进程内执行索引任务 |

可选连接（默认全部关闭或本地）：`LANGCHAT_VECTOR_BACKEND`（`PGVECTOR`/`MILVUS`）、`LANGCHAT_FILE_STORAGE`（`LOCAL`/`S3`）、`LANGCHAT_DOCUMENT_PARSER`（`BUILTIN`/`DOCLING`/`AUTO`）、`LANGCHAT_OFFICE_CONVERTER_COMMAND`。启用步骤见 [`deploy/optional-services.md`](deploy/optional-services.md)。

## 模型与 Agent

- 支持的供应商：OpenAI、OpenAI 兼容、DeepSeek、DashScope、智谱、火山引擎、MiniMax、Ollama、Gemini。每个供应商有显式端点与能力声明；未实现的供应商（如 Azure OpenAI、Anthropic）返回明确错误，不会回退到其他供应商。
- embedding 能力按供应商单独声明：DeepSeek/MiniMax 不提供 embedding，调用会在发往上游前被拒绝；Ollama 不自动拉取模型。
- 模型凭据通过平台接口保存，使用主密钥加密；列表不返回明文。
- Agent 修订不可变；私有/组织共享由 `PRIVATE`/`ORG` 控制，发布引用私有知识库会被拒绝。

## 权限与数据可见性

- 单组织、多用户；内置 `ADMIN`、`USER`、`OPS`、`ANALYST` 角色，权限在服务端判定。
- 资源可见性为 `PRIVATE`（仅所有者）或 `ORG`（组织内可见）；会话默认私有，管理员没有读取他人私有会话的旁路。
- 运营/监控权限只允许聚合数据，不自动获得他人消息正文或密钥明文。
- 对外 `/v1/chat/completions` 使用 Agent API Key，错误对象为 OpenAI 形状，不包平台 envelope。

## 扩展连接

Milvus、S3/MinIO、Docling、LibreOffice 旧版 Office 转换与 MySQL/Oracle/SQL Server 驱动均为按需启用，默认部署不启动这些服务。配置、验证命令与待联调条件见 [`deploy/optional-services.md`](deploy/optional-services.md) 和 [`docs/integration-matrix.md`](docs/integration-matrix.md)。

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
- 监控聚合在 10 万行下冷查询 8.52 s、热查询中位数 2.32 s，属已知性能缺口；pgvector 当前无 ANN 索引，检索为精确扫描。
- 前端 typecheck、production build 与 Playwright E2E（11 passed）已通过；S3 预览、Docling 进度、Milvus 检索等外部服务页面未做浏览器验证。
- 一期本地验收已完成；生产部署仍需补真实模型联调、SQL Server/LibreOffice（如需要）与监控查询优化。

## 故障处理

- **启动即失败**：检查 `.env` 是否存在、`POSTGRES_PASSWORD` 与主密钥是否设置；`docker compose logs migrate api`。
- **登录后接口 401**：确认会话未过期、账号未被禁用；角色/菜单变更即时生效。
- **上传失败 500/503**：本地存储检查 `LANGCHAT_FILE_ROOT` 可写与签名密钥；S3 检查四项配置是否齐全。
- **索引一直排队**：默认在 API 进程内执行，检查 API 日志与 `LANGCHAT_JOBS_INLINE_WORKER`；启用 Celery 时确认 Redis 与 worker。
- **模型 502/429**：检查供应商端点、Key 与配额；平台不会静默切换供应商。
- **知识检索为空**：确认文档已启用、索引任务成功、向量后端一致（切换 Milvus 后需重建索引）。
