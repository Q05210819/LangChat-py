# LangChat Python 实施进度

更新时间：2026-12-02

## 当前状态

- 当前任务：T14 / M8 整体验收、资源与交付（2026-12-02 已完成真实容量测量、20k 分段/并行索引、备份恢复演练、Playwright E2E 与 5 项外部服务联调；真实模型供应商与 SQL Server/LibreOffice 仍待配置）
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

状态：代码实现、自动验证与 Docker 基础服务真实启动均已完成。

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

### 真实联调（已完成）

- `docker compose up -d --build`：PG16/pgvector、Redis 健康，`migrate` 从空卷执行 `0001→0002→0003` 成功，`init` 初始化管理员与菜单成功，`api` 通过健康检查，Nginx 在 `:8080` 代理 API。
- 通过 `http://localhost:8080` 使用 `.env` 引导管理员登录成功；上传 `smoke.txt` 后详情、列表与 `/content` 内容一致（经 Nginx 往返）。
- 未运行 `down -v`，业务卷保留；烟测数据已在同一轮内删除。
- 首次启动时 Docker Desktop Linux 引擎未运行导致镜像拉取超时，引擎启动后重试成功。

### 待真实联调

- Nginx 静态前端与 TLS 属于后续部署步骤；当前 Nginx 仅代理 API。

## T4 / M2：模型目录、凭据与 Agent 修订

状态：代码实现与自动验证完成；容器联调见下节。

### 代码实现

- `app/models/entities.py`：`aigc_model`（组织/创建者、类型、供应商、模型名、`config_json`、温度/TopP/超时、计费类型与价格、`context_window`）与 `aigc_knowledge`（作用域 PRIVATE/ORG、向量模型、检索参数）。
- `app/models/service.py`：模型类型 `CHAT|REASONING|EMBEDDINGS`（`EMBEDDING` 别名归一）；`EMBEDDINGS` 必须提供正整数维度（`MODEL_DIMENSION_REQUIRED`）；计费类型只接受 `TOKEN|TIMES`；价格单位统一为 **人民币（CNY）**，`TOKEN` 按每 1,000 tokens 计、`TIMES` 按次计；`context_window` 表示模型输入窗口（供 T5 预算裁剪使用），均写入模块文档。模型密钥以加密 JSON `{"apiKey","secretKey"}` 存入 `credentials` 表，用途 `model:{id}`；DTO 永远返回空字符串；更新时留空保留原密钥、传新值覆盖、删除模型同时删除凭据；解密失败按 `MODEL_CREDENTIAL_UNAVAILABLE` fail closed。
- `app/models/types.py` + `app/models/adapters.py`：规范化 `ModelRequest`/`ModelChunk(TEXT|TOOL_DELTA|USAGE|FINISH)`、`ModelConfig`、`create_adapter`；OpenAI 兼容适配器处理流式增量、工具调用增量、用量与结束事件，区分超时与传输错误。
- `app/models/router.py`：`/api/v1/aigc/models` 列表/详情（组织内成员可读，供 Agent 构建选择）；写操作要求 `aigc:model:list` 权限。
- `app/agents/entities.py`：`aigc_agent`（名称、状态、可见性、系统提示词、推理模型、知识库/技能/MCP ID JSON、模型参数覆盖、欢迎语与建议）与 `aigc_agent_revision`（`agent_id + revision_no` 唯一，保存不可变定义快照，随 Agent 级联删除）。
- `app/agents/service.py`：状态 `DRAFT|ENABLED|PUBLISHED|DISABLED`（`ARCHIVED→DISABLED` 别名），`PUBLISHED` 原样保留以兼容前端；可运行状态为 `ENABLED|PUBLISHED`，`DRAFT` 仅创建者可解析。资源策略注册 `agent`/`knowledge`：私有 Agent 仅创建者可见/可改，ORG Agent 组织内可读但仍仅创建者可改；Q13 约束：ORG 共享 Agent 只能引用 ORG 共享知识库，引用私有知识库返回 `AGENT_KB_SCOPE`；引用不存在的模型/知识库分别返回 `AGENT_MODEL_NOT_FOUND`/`AGENT_KB_NOT_FOUND`；模型类型必须为 `CHAT|REASONING`。每次创建/更新写入一份 `schema_version=1` 的 camelCase 定义快照；`resolve_agent` 供后续 T5 运行时按 revision 或最新修订解析。
- `app/agents/router.py`：`/api/v1/aigc/agents` 列表/详情/创建/更新/删除。
- `migrations/versions/0003_models_agents.py`：显式 DDL、索引、唯一约束与外键（`reasoning_model_id` 删除置空、修订随 Agent 级联），可 upgrade/downgrade；`migrations/env.py` 注册模型/知识库/Agent 实体。
- 运行依赖调整：`httpx` 从 dev 组移入运行时依赖（适配器在 API 进程内使用）。
- 前端最小改动（仅 `docs/frontend-changes.md` 允许范围）：`AigcAgent` 增加 `visibility` 字段；构建器保存时提交 `PRIVATE|ORG`；模型配置面板增加可见范围下拉；中英文文案补充。

### 自动验证

在 `backend/`：

- `uv run pytest -q`：36 passed, 1 warning
- `uv run ruff check .`：All checks passed
- 覆盖断言：模型类型/计费类型/向量维度校验；密钥加密落库、DTO 脱敏、留空保留与更新覆盖；私有 Agent 他人不可见/不可改、ORG Agent 他人可读不可改；非创建者列表不含私有 Agent；ORG 共享 Agent 引用私有知识库被拒绝；`DRAFT` 不可被非创建者解析、`DISABLED` 不可运行、`PUBLISHED` 保持原值；每次更新新增修订且 `agent_id + revision_no` 唯一；迁移 upgrade→downgrade→upgrade 可重复且与 ORM schema 一致。

### 真实联调（已完成）

- 重建镜像后 `docker compose up -d`：`migrate` 在 PostgreSQL 上应用 `0003_models_agents`（日志 `Running upgrade 0002_files -> 0003_models_agents`），`api` 健康。
- 新增 `backend/tests/manual/verify_catalog_services.py`，对运行中的 Nginx `:8080` 执行并通过：
  - 模型创建后 DTO `apiKey`/`secretKey` 均为空；不传密钥的更新保留原凭据；`EMBEDDINGS` 缺少维度返回 `MODEL_DIMENSION_REQUIRED`。
  - 管理员创建私有/组织共享 Agent，第二个 USER 角色成员列表中看不到私有 Agent，详情 403；组织共享 Agent 可读，但更新/删除均返回 `AUTH_403`。
  - PostgreSQL 中 `credentials.ciphertext` 不含明文标记，`key_version=v1`。
  - PostgreSQL 中同一 Agent 三次写入（创建 + 两次更新）得到 `revision_no=1/2/3`、`schema_version=1`，`systemPrompt` 分别为 `v1/v2/v3`；删除 Agent 后修订级联清空。
- 烟测创建的用户/模型/Agent/文件均已删除，数据库无 `smoke-*` 残留。

### 待真实联调

- 真实模型服务未配置：适配器以受控测试上游验证流式解析，真实供应商调用待配置 `base_url` 与密钥后验证。

## T5 / M2：会话、标准图与 SSE

状态：代码实现与自动验证完成；真实 PostgreSQL/Redis/真实模型服务联调待配置。

### 代码实现

- `app/runtime/types.py`：`RunInput`、`RunContext`、`RunEvent(run_id/seq/type/schema_version/payload)`、`RunResult`、`RunCancelled`；`ModelChunk` 复用 T4 的规范增量。
- `app/runtime/context.py`：`merge_turns`（历史为前缀时以请求消息为准、只落库增量；否则历史 + 请求消息）与 `trim_messages`（按模型 `context_window` 与预留输出 token 从最旧消息裁剪，系统提示保留）。
- `app/runtime/admission.py`：进程内 `Admission` 信号量，全局与每主体两级；运行全程持有、`finally` 释放。
- `app/runtime/graph.py`：真实 LangGraph `StateGraph`（单节点模型调用，后续 T7/T9 接入检索/工具），以 `stream_mode='custom'` 输出规范 `ModelChunk`，递归上限取配置。
- `app/runtime/service.py`：`RunService.start/execute` 与 `RunHandle`（`events`/`collect`/`cancel`）。`start` 在单个短事务内解析 Agent 修订、校验推理模型类型、解析/创建会话、合并历史、裁剪上下文、写 `aigc_run(QUEUED)` 与用户/assistant 消息占位（`Message.seq` 单调）；`IntegrityError` 映射 `RUN_CONFLICT 409`。执行时条件 UPDATE `QUEUED→RUNNING`，180 秒总超时、模型空闲/工具/工具次数/图递归上限取自 Settings；超时、取消、模型错误、未知异常各自产生终态事件，并以 `WHERE status IN (QUEUED,RUNNING)` 条件更新保证只有一个终态胜出；胜出者写入 assistant 消息（含取消时的部分内容，只一条）、更新会话时间、持久化全部运行事件（payload 为已适配的 OpenAI chunk JSON）并记录 `aigc_model_call`。`interrupt_stale_runs` 把遗留 `QUEUED/RUNNING` 标记为 `INTERRUPTED`，不重放工具。
- `app/runtime/entities.py`：`aigc_conversation`、`aigc_message`、`aigc_run`、`aigc_run_event`、`aigc_model_call`；`aigc_run` 上 `(conversation_id) WHERE status IN ('QUEUED','RUNNING')` 部分唯一索引作为跨进程会话锁，无状态运行各自建会话因此不冲突。
- `app/api/sse.py`：`platform_sse` 只做协议转换，输出 `data: <JSON>\n\n` 与 `[DONE]`，不发送 `event:` 名称；`chunk_for_event` 把事件包装为原前端可解析的 `chat.completion.chunk`（日志/工具/RAG/完成嵌套在 `choices[0].delta.event`，文本在 `delta.content`，结束在 `finish_reason`），支持心跳注释。
- `app/agents/conversations.py`：会话/消息 DTO 与服务；会话私有，缺失或他人会话统一 `CONVERSATION_NOT_FOUND`；`ensure_for_run` 支持前端固定 `conversationId`（构建调试）与无状态自动建会话；事件回读按组织 + 主体过滤。
- `app/runtime/router.py`：`POST/GET/PUT/DELETE /api/v1/chat/conversations*`、`GET .../messages`、`POST /api/v1/chat/completions`（流式返回 `text/event-stream` 并关闭缓冲；非流式返回平台 envelope 与 camelCase usage）、`GET /api/v1/aigc/message-events`。认证使用短生命周期会话，SSE 生命周期内不持有事务。
- `app/observability/`：`aigc_model_call` 与 `record_model_call`/`usage_dict`，用量未知保持 null，不按 0 计费。
- `migrations/versions/0004_runtime.py`：显式 DDL、部分唯一索引（SQLite/PostgreSQL 双 `where`）、`(run_id, seq)` 唯一、外键与索引，可 upgrade/downgrade；`migrations/env.py` 注册运行时与可观测实体。
- `app/main.py`：lifespan 创建 `app.state.run_service` 并在 schema 就绪时中断遗留运行；挂载运行时路由。
- 运行依赖新增 `langgraph`（真实标准图）。

### 自动验证

在 `backend/`：

- `uv run pytest -q`：48 passed
- `uv run ruff check .`：All checks passed
- `uv run alembic upgrade head`（SQLite）与迁移测试：`0004_runtime` upgrade→downgrade→upgrade 可重复，与 ORM schema 一致，`alembic check` 通过；离线 PostgreSQL DDL 含部分唯一索引与命名约束。
- 覆盖断言（受控 httpx MockTransport 上游 + aiosqlite）：构建调试固定 `conversationId == agentId`；跨轮历史（system/user/assistant/user）回放；SSE 顺序与 `[DONE]`；事件持久化后按原 OpenAI chunk 回读；同会话并发第二个请求 `RUN_CONFLICT 409`，无状态运行不冲突；模型失败/取消/断开时准入名额释放；取消时仅保留一条部分 assistant 消息；非流式 envelope 的 camelCase usage；`interrupt_stale_runs` 终态。
- 修正了三处测试自身不一致的断言（登录返回元组、message-events 按增量拼接、准入测试需显式占满全局名额），均为测试缺陷而非放宽实现。

### 待真实联调

- 未在真实 PostgreSQL/Redis 容器上跑运行链路与部分唯一索引；未配置真实模型服务，流式解析以受控测试上游验证。
- 未在原前端调试页实际输入/停止/历史回读；Nginx 已配置 SSE 不缓冲，待浏览器联调确认。

## T6 / M3：文档、解析、分段及即时权限

状态：代码实现与自动验证完成；真实 PostgreSQL/Redis、向量化与浏览器联调待配置。

### 代码实现

- `app/knowledge/parsers.py`：内置解析器。TXT/MD/CSV 使用标准库；DOCX/XLSX/PPTX 用 `zipfile` + `ElementTree` 读取 OOXML；PDF 用 `pypdf`。每个块携带 `{'line'|'row'|'page'|'paragraph'|'sheet'+'row'|'slide'}` 来源。不支持格式返回 `DOC_PARSE_UNSUPPORTED`，损坏/加密文件返回 `DOC_PARSE_FAILED`，无文本（含扫描版 PDF）返回 `DOC_NO_TEXT`，不会产生“空但已索引”的文档。
- `app/knowledge/segments.py`：`TEXT` 滑动窗口、`MARKDOWN` 按标题分节、`QA` 按问答对；`SegmentSnapshot` 固定 `content_revision=1`，重叠被限制在 `[0, chunk_size-1]`。
- `app/knowledge/entities.py` + `migrations/versions/0005_knowledge.py`：`aigc_knowledge` 增加 `cover_url/tags/vector_store_id/vector_model_id/max_results/min_score`；新增 `aigc_docs`（文档与索引状态）与 `aigc_segment`（正文、位置、启用、`content_revision`、`index_hash`、来源）。外键按知识库/文档级联删除，显式命名约束与索引，upgrade/downgrade 可重复。
- `app/knowledge/service.py`：知识库、文档、分段 CRUD 全部经过 `authorize(ResourceRef('knowledge', id))`；列表用同一策略条件。上传文档走 `FileService.put`（purpose `KNOWLEDGE`）。索引接口同步完成真实解析与分段并落库，随后把文档标为 `pending`、`indexing_status=0`；解析失败标记 `failed` + `embed_error` 并计入 `failedCount`，不抛 500。编辑分段正文会 `content_revision+1`、清空 `index_hash`/`status` 并把文档重置为 `pending`；禁用分段、禁用/删除文档立即生效。
- `app/knowledge/router.py`：`/api/v1/aigc/knowledges|docs` 与 `/api/v1/core/knowledges/{id}/index|parse-preview|index-status|segments...`，multipart 字段使用前端实际的 `knowledgeId`/`ingestionConfig` 命名；`createCrudApi` 的详情/删除不强制携带 `knowledgeId`，服务端按文档归属反查并再次鉴权。
- `app/runtime/service.py`：`RunService.start` 在解析 Agent 后、检查模型配置前，对 `knowledgeIds` 逐个执行 `authorize('use')`；ORG→PRIVATE 变更后新运行立即返回 `AGENT_KB_DENIED 403`，创建者不受影响。
- 前端最小改动（已记录于 `docs/frontend-changes.md`）：`AigcKnowledge.visibility`、知识库编辑抽屉的可见范围 Select、zh-CN/en-US 文案。
- 运行依赖新增 `pypdf`。

### 自动验证

在 `backend/`：

- `uv run pytest -q`：59 passed
- `uv run ruff check .`：All checks passed
- `uv run pytest -q tests/knowledge tests/integration/test_knowledge_scope.py`：11 passed
- 解析单测使用真实生成的最小 PDF/DOCX/XLSX/PPTX/CSV/MD/TXT 字节：验证 parser 名称、块文本、来源定位、三种分段策略、损坏压缩包、未知扩展名、空文件与无文本 PDF 的错误码。
- 集成测试（aiosqlite + httpx ASGI）：私有 KB 对他人列表不可见、详情/修改/删除/上传/预览/分段/索引均 403；ORG KB 他人可读不可写；ORG→PRIVATE 后他人新运行 `AGENT_KB_DENIED`、创建者仍可运行；上传→索引产生真实分段，`pending` 状态诚实上报；直接写入旧 `index_hash` 后编辑分段得到 `contentRevision=2`、`indexHash=None`、`status=0`、文档回到 `pending`；禁用/删除文档后分段不可见；parse-preview 返回 parser 名称与分块；损坏 PDF 索引 `failedCount=1`、`embedStatus='failed'`、无分段残留。
- 迁移测试：`0005_knowledge` upgrade→downgrade→upgrade 与 ORM schema 一致，`alembic check` 通过；离线 PostgreSQL DDL 含 `aigc_docs`/`aigc_segment` 的命名外键、级联与索引。列比较改为按 `(name, type, nullable)` 排序，因为 SQLite batch ALTER 追加列且列顺序不属于 schema 契约。

### 待真实联调

- 未在真实 PostgreSQL 16 + pgvector 上执行 `0005_knowledge`；SQLite 迁移测试不能替代真实数据库约束验证。
- 向量化与召回属于 T7：当前 `index` 只做解析/分段并如实标记 `pending`，不会伪造向量或 `completed`。
- 未在原前端页面上传/预览/编辑分段；前端 typecheck/build 尚未在本轮运行。

## T7 / M3：索引任务、向量化与检索

状态：代码实现与自动验证完成；真实 PostgreSQL+pgvector、Redis/Celery、真实模型服务与前端联调待配置。

### 代码实现

- `app/jobs/entities.py` + `migrations/versions/0006_jobs_vectors.py`：`aigc_job`（`kind/status/attempt/attempt_token/available_at/lease_expires_at/progress/payload/error`）与 `aigc_index_generation`（每文档一个索引版本：`fingerprint=PROVIDER:model`、`dimension`、`status=building|active|retired|superseded|failed`、`collection=idx_<uuid>`、`segment_count/activated_at`），显式 DDL、索引与命名约束，upgrade/downgrade 可重复。
- `app/jobs/leases.py`：所有状态迁移都是对 `(id, status, attempt_token)` 的条件 UPDATE 并按 rowcount 判定；`claim_job` 只领取 `queued` 或租约过期的 `running`，`heartbeat` 续租，`complete_job`/`fail_job` 以租约 token 围栏；`reconcile_jobs` 把过期租约重新入队，达到 `max_attempts` 时终态失败并写 `任务租约已过期，达到最大重试次数`。
- `app/knowledge/indexing.py`：`enqueue_index` 在一个事务内创建新 generation + queued job，并把同文档仍在 building 的旧 generation 标记 `superseded`；`IndexingService.run_job` 领取任务、心跳续租、按批（`index_embed_batch_size`）调用 embeddings 适配器；写入前校验 `model_fingerprint` 与 `dimension`，激活前重新读取分段 `content_revision` 并比对，变化则 `INDEX_SEGMENTS_CHANGED` 可重试；只有 `complete_job` 条件更新成功才把 generation 置 `active`、退役旧版本、更新文档 `embedStatus=completed`/`indexingStatus=1`，因此重复投递、迟到 worker 或已被接管的 worker 都无法覆盖当前索引。
- `app/knowledge/pgvector.py`：`VectorStore` 按 generation 独立集合写入。PostgreSQL 使用 `vector(N)` 表 + pgvector `<=>` 余弦距离；SQLite 使用 `aigc_segment_vector` 精确存储（JSON 向量），在 SQL 过滤后再计算余弦，保证测试与生产语义一致。
- `app/knowledge/retrieval.py`：`RetrievalRequest`/`KnowledgeHit`；检索在 SQL 中完成知识库状态、文档启用、分段启用与 `content_revision` 过滤，`score <= threshold` 直接排除，命中后逐条重新 `authorize` 再返回；显式传入的不可读知识库按 403（而非静默跳过）避免泄露；`KnowledgeHit.reference()` 输出前端 `rag.retrieved` 的 camelCase 引用字段。
- `app/runtime/graph.py`：标准图改为 `START → retrieve → model → END`；`retrieve` 仅在 `RunContext.retrieval` 与 `knowledgeIds` 同时存在时执行，查询取最后一条用户消息，403 映射为 `AGENT_KB_DENIED`，命中内容作为系统消息注入到 Agent 系统提示之后；`model` 节点照常流式输出。
- `app/runtime/service.py`：`RunService` 构造 `RetrievalService` 并注入 `RunContext`；自定义流中 `{'kind':'rag'}` 载荷映射为 `rag.retrieved` 事件 `{items, status:'completed', type:'rag'}`，由既有 SSE 适配器放入 `choices[0].delta.event`。
- `app/jobs/celery_app.py`、`app/jobs/tasks.py`：Celery 应用（broker/backend 复用 `redis_url`），`acks_late`、`reject_on_worker_lost`、`prefetch=1`、visibility timeout、软/硬时限；任务内自建 `Database`/`IndexingService` 并调用 `run_job`。
- `app/jobs/dispatch.py`：`JobDispatcher` 在事务提交后投递。`celery_enabled=True` 时发 Celery；本机默认 `celery_enabled=False` + `jobs_inline_worker=True`，在 API 进程内以并发 1 运行，符合“1 API worker / 1 文档并发”的预算。
- `app/jobs/reconcile.py`：`python -m app.jobs.reconcile` 运行对账循环（回收过期租约 + 运行到期任务），故意不在 API lifespan 自动启动。
- `app/knowledge/service.py` / `router.py`：配置了向量模型的知识库在 `index` 时入队持久任务；路由在 `db.commit()` 之后才调用 `schedule()`，因此任务行先落库、投递失败可由对账恢复；未配置向量模型的旧行为保持不变（只解析分段并如实 `PENDING`）。
- `app/settings.py`：新增 `celery_enabled`（默认 False）与既有租约/心跳/重试/时限/批大小配置。
- 修正：`IndexingService`/`RetrievalService` 的默认 `adapter_factory`（`ModelService.adapter`）是 async，此前仅在测试注入同步假适配器时通过；现在统一 `await`，并相应把测试工厂改为 async。

### 自动验证

在 `backend/`：

- `uv run pytest -q`：70 passed
- `uv run ruff check .`：All checks passed
- `uv run pytest -q tests/integration/test_index_recovery.py tests/integration/test_retrieval_scope.py tests/integration/test_rag_runtime.py tests/integration/test_migrations.py`：13 passed
- 覆盖断言：同一任务重复投递只成功一次；租约过期后旧 worker 的完成写入被围栏拒绝；达到最大次数终态失败且错误文案固定；新入队把旧 building 版本置 `superseded`；激活前后分段 `contentRevision` 变化返回可重试错误且不激活；检索的私有/组织共享可见性、显式越权 403、阈值过滤、命中后二次鉴权；`0006_jobs_vectors` upgrade→downgrade→upgrade 与 ORM schema 一致。
- 端到端 RAG（`tests/integration/test_rag_runtime.py`，单个受控 httpx 上游同时提供 `/embeddings` 与 `/chat/completions`）：上传文档 → 经 API 入队 → 内联 worker 向量化 → `index-status` 完成；运行 `/chat/completions` 后 SSE 恰好一条 `rag.retrieved`，`items[0]` 的 `knowledgeId/docsId/content/score/metadata.contentRevision` 正确，且模型实际收到的消息包含检索内容、运行期确实对查询做了向量化。

### 待真实联调

- 未在真实 PostgreSQL 16 + pgvector 上创建 `vector(N)` 表并执行 `<=>` 检索；SQLite 精确存储只验证了算法与过滤语义。
- 未启动 Redis/Celery 真实 worker，也未执行“运行中杀死 worker 后由对账恢复”的实机检查；当前仅用租约测试模拟过期与重复投递。
- 未配置真实 embeddings/chat 模型服务；受控上游验证了协议与链路，真实供应商的维度、限流与超时行为待配置后确认。
- 未在原前端页面走“上传 → 索引 → 提问 → 引用”全流程；前端 typecheck/build 仍未在本轮运行。

## T8 / M4：Skill 包与文档工具

状态：代码实现与自动验证完成；真实模型服务、真实 Skill 包与前端 Skill 页联调待配置。

### 代码实现

- `app/tools/types.py`：`ToolCall(id, name, arguments)`、`ToolResult(call_id, status, content, truncated)`（`failed` 为派生属性）、`ToolExecutor = (dict) -> Awaitable[str]`、`ToolDefinition(spec, executor)`；工具失败返回给模型而不是中断运行。
- `app/tools/registry.py`：`ToolRegistry` 只允许显式注册的工具；先解析 JSON 对象、再用 `jsonschema` 按声明的 JSON Schema 校验参数，之后才进入执行器；超时、`PlatformError`、结果截断（`tool_result_max_chars`）都转换为结构化失败/截断结果，未知工具与非法参数有固定中文错误。
- `app/skills/entities.py` + `migrations/versions/0007_skills.py`：`aigc_skill`（名称/标题/描述/版本/入口文件/许可证/标签/启停/可见性/当前版本/文件数/包大小/来源）与 `aigc_skill_version`（每技能单调递增的 `version_no`、不可变 `workspace_path`、入口、元数据快照、来源/文件数/包大小）；显式 DDL、索引、外键与 `(skill_id, version_no)` 唯一约束，upgrade/downgrade 可重复且与 ORM schema 一致。
- `app/skills/package.py`：zip/文件夹包读取。拒绝 `../`、绝对路径、盘符路径、符号链接、重复条目与 `SKILL.md` 不在根（或唯一顶层目录）的包；按声明大小与实际解压字节双重校验 `skill_unpacked_max_bytes`，另校验 `skill_archive_max_bytes` 与 `skill_max_files`；包内路径错误统一为 `SKILL_PACKAGE_INVALID`，API/工具路径错误为 `SKILL_PATH_INVALID`。YAML frontmatter 解析 `name`（必填）与 title/description/version/license/tags。
- `app/skills/service.py`：安装包/文件夹到版本工作区；每次编辑把完整文件集复制成**新版本**并写新 `aigc_skill_version`，旧版本目录只读不改；`read_skill_document(principal, version_id, path)` 供工具按不可变版本读取，返回入口正文时去掉 frontmatter；文件树/读/写/下载/启停/删除；PRIVATE 仅所有者可读写，ORG 可被组织成员读取/使用但只有所有者可写。
- `app/skills/router.py`（计划中写的是 `app/tools/router.py`，实际放在技能模块内）：`/api/v1/aigc/skills` 上传包、上传目录、列表/详情/更新/删除、文件树、单文件读/写、zip 下载；上传与目录读取都按字节上限流式计数，超限返回 `SKILL_PACKAGE_TOO_LARGE`。
- `app/tools/skills.py`：把技能版本注册为工具。工具名由技能 `name` 规范化（小写、非法字符转 `-`、重复名加 `-2` 后缀）；参数 schema 只接受可选 `path`；执行器校验 `path` 类型后按不可变版本读取文档，脚本永不执行。
- `app/runtime/graph.py`：标准图加入工具循环 `model → (tool_calls?) → tool → model`。模型节点累积 `TOOL_DELTA` 并按 index 组装 OpenAI 形状 `tool_calls`；工具节点受 `max_tool_calls` 限制（超限 `TOOL_LIMIT_EXCEEDED`），逐次发出 `tool.before`（`status=running`）与 `tool.executed`（`status=completed|failed`、`failed`、`result`、同一 `request_id`），并把 `role=tool` 消息回填给模型；工具失败不终止运行。
- `app/runtime/service.py` / `app/runtime/context.py` / `app/api/sse.py`：`RunService` 解析 Agent 定义的 `skillIds`，按运行者权限取技能版本并构建工具注册表注入 `RunContext`；自定义流把 `{'kind':'tool'}` 载荷映射为 `choices[0].delta.event` 的 `tool.before`/`tool.executed`，沿用既有 SSE 适配器。
- `app/agents/service.py`：创建/更新智能体时校验 `skillIds`：不存在 → `AGENT_SKILL_NOT_FOUND`，无 `use` 权限 → 403，ORG 可见智能体引用私有技能 → `AGENT_SKILL_SCOPE`。
- `app/settings.py`：新增 `skill_workspace_root`（默认 `file_root/skills`）、`skill_archive_max_bytes=20MiB`、`skill_unpacked_max_bytes=100MiB`、`skill_max_files=1000`、`tool_timeout_seconds=30`、`max_tool_calls=8`、`tool_result_max_chars`。
- `pyproject.toml`/`uv.lock`：新增 `jsonschema` 依赖用于工具参数校验。

### 自动验证

在 `backend/`：

- `uv run pytest -q`：77 passed
- `uv run ruff check app tests migrations`：All checks passed
- `uv run pytest -q tests/integration/test_skill_packages.py`：7 passed
- `uv run pytest -q tests/integration/test_migrations.py`：2 passed（`0007_skills` upgrade→downgrade→upgrade、`alembic check`、ORM schema 一致）
- 覆盖断言：zip 根目录/唯一顶层目录安装、元数据与标签、文件树完整路径、单文件读/写与 zip 下载；`../`、绝对路径、盘符、符号链接、缺少根 `SKILL.md` 均被拒；压缩包大小、解压总量、文件数三种上限分别触发对应错误码；私有技能对他人读/写/删均 403，改为 ORG 后他人可读但仍不可写；编辑生成新不可变版本且旧版本内容保持；工具注册表参数校验/超时/未知工具/读取入口与引用；端到端受控上游两轮对话中，模型首轮调用 `demo-skill` 读取 `references/guide.md`，SSE 恰好一对 `tool.before`/`tool.executed`（`request_id` 一致、结果含引用内容），工具结果回填为 `role=tool` 后模型继续输出回答。

### 待真实联调

- 未配置真实模型服务；受控 httpx 上游只验证了工具调用协议与事件线格式，真实供应商的并行工具调用、参数流式分片与错误码待配置后确认。
- 未用真实业务 Skill 包（含多级目录/大文件/非 UTF-8 文档）做安装与编辑回归；当前以构造 zip/文件夹覆盖安全与边界。
- 未在原前端 Skill 页面走“上传 → 浏览 → 编辑 → 启停 → 对话调用”全流程；前端 typecheck/build 仍未在本轮运行。
- 技能工具当前只有“读取文档”能力；计划中的 `file_refs` 未加入 `ToolResult`，因为前端 SSE 契约目前只消费 `tool.before`/`tool.executed` 的名称、参数、状态与文本结果，后续引入附件引用时再扩展。

## T9 / M4：MCP 网络与可信 STDIO

状态：代码实现与自动验证完成；真实远端 Docker Engine、真实 MCP 上游与原 MCP 页面联调待配置。

### 代码实现

- `app/mcp/entities.py` + `migrations/versions/0008_mcp.py`：`aigc_mcp`（组织、名称、描述、传输类型、端点、请求头、`mcpJson`、镜像、Docker host、站点/封面、标签、授权开关、超时）；显式 DDL、索引、外键，upgrade/downgrade 可重复且与 ORM schema 一致。
- `app/mcp/schemas.py` / `app/mcp/service.py` / `app/mcp/router.py`：`/api/v1/aigc/mcp` 的列表/详情/创建/更新/删除；传输类型限定 `HTTP|SSE|STDIO|DOCKER`，HTTP/SSE 必须有端点、STDIO/DOCKER 必须有镜像；请求头/`mcpJson`/标签在写入时规范化为 JSON 文本；创建/更新/删除需要 `aigc:mcp:list`，读取对已登录成员开放。`for_run` 每次运行重新读取数据库，按组织隔离、去重，停用服务跳过，缺失服务返回 `AGENT_MCP_NOT_FOUND`。
- `app/tools/mcp.py`：`McpManager.list_tools(server)` 与 `open_run(servers)`；用官方 SDK 的 `streamable_http_client` + `create_mcp_http_client` 建立 Streamable HTTP 会话，`ClientSession.initialize()` / `list_tools()` / `call_tool()` 全部受 `mcp_connect_timeout_seconds` / `mcp_tool_timeout_seconds` 约束。SDK 会把非 2xx 握手包装成通用错误并丢失状态码，因此 HTTP 客户端挂响应钩子记录 401/403，映射为 `MCP_AUTH_FAILED`；其余建连失败 `MCP_CONNECT_FAILED`，超时 `MCP_CONNECT_TIMEOUT`。工具名规范为 `<server>__<tool>`，冲突加数字后缀，按 `mcp_max_tools_per_server` 截断；工具超时/报错作为失败 `ToolResult` 回给模型，不自动重试。
- `app/tools/registry.py`：新增 `definitions()` 与 `merge_registries(...)`，把技能工具与 MCP 工具合并，重名工具加数字后缀，保持 `max_result_chars`。
- `app/runtime/context.py` / `app/runtime/service.py`：`RunContext` 增加 `mcp_servers` 与 `mcp_manager`；`start` 解析 Agent 的 `mcpIds` 并解析为本次运行的服务器；`execute` 在准入槽内打开 MCP 会话、合并注册表、替换 `context.tools`/`tool_specs`，`finally` 关闭会话与 HTTP 客户端。每个 run 独立建连，没有跨 run 缓存，因此配置轮换后下一次运行必然生效，不同授权上下文不会串用凭据。
- `app/tools/mcp_stdio.py`：可选远端 STDIO Engine。默认关闭；要求 `mcp_engine_enabled`、`tcp://` 或 `ssh://` 的远端 Docker host、非空镜像白名单，`tcp://` 还需有效证书目录，否则 `MCP_STDIO_NOT_CONFIGURED`；本地 socket 一律拒绝。启动命令固定为 `docker -H <host> run --rm -i --name ... --label langchat.mcp=1 --memory ... --cpus ... --pids-limit ... --security-opt no-new-privileges [-e ...] <image> [args...]`，不挂载卷；镜像不在白名单 → `MCP_ENGINE_IMAGE_DENIED`；并发信号量默认 1，超时 → `MCP_ENGINE_BUSY`；结束/异常/取消时先关会话再 `docker rm -f` 兜底清理。
- `app/agents/service.py`：创建/更新智能体时校验 `mcpIds`，缺失 → `AGENT_MCP_NOT_FOUND`。
- `app/settings.py`：新增 `mcp_connect_timeout_seconds=15`、`mcp_tool_timeout_seconds=30`、`mcp_max_tools_per_server=100`、`mcp_engine_enabled=False`、`mcp_engine_docker_host`、`mcp_engine_cert_path`、`mcp_engine_tls_verify`、`mcp_engine_allowed_images`、`mcp_engine_memory_limit`、`mcp_engine_cpus`、`mcp_engine_pids_limit`、`mcp_engine_concurrency=1`。
- `deploy/mcp-remote-engine.md`：远端 Engine 的配置、mTLS、白名单、资源上限、并发 1、清理、错误码，以及 `HTTP`/`SSE` 均映射 Streamable HTTP、未实现旧 SSE 双端点的诚实说明。
- 前端契约：`HTTP` 与 `SSE` 在后端都走 Streamable HTTP；本轮未改前端，MCP 页面沿用既有字段。

### 自动验证

在 `backend/`：

- `uv run pytest -q`：84 passed
- `uv run ruff check app tests migrations`：All checks passed
- `uv run pytest -q tests/integration/test_mcp_sessions.py`：7 passed
- `uv run pytest -q tests/integration/test_migrations.py`：2 passed（`0008_mcp` upgrade→downgrade→upgrade、`alembic check`、ORM schema 一致）
- 覆盖断言：用官方 SDK `MCPServer` + uvicorn 随机端口起真实 Streamable HTTP 服务，验证 MCP CRUD、请求头/标签规范化、工具发现（`echo`/`slow`/`fail`）、工具调用返回文本、鉴权失败 401→`MCP_AUTH_FAILED`、建连延迟→`MCP_CONNECT_TIMEOUT`、工具超时与工具报错→失败结果、每次运行独立会话且请求头随配置切换、停用服务跳过、未知服务→`AGENT_MCP_NOT_FOUND`；STDIO 未配置→`MCP_STDIO_NOT_CONFIGURED`、本地 socket 被拒、镜像白名单→`MCP_ENGINE_IMAGE_DENIED`、固定启动参数且无 `-v`/docker.sock；端到端受控上游两轮对话中，模型调用 `echo-server__echo`，SSE 恰好一对 `tool.before`/`tool.executed`（`request_id` 一致、结果为 `echo:你好`），工具结果回填后模型继续输出。

### 待真实联调

- 未连接真实远端 Docker daemon（`tcp://` + mTLS 或 `ssh://`），未实际创建/清理容器；容器资源上限、并发 1、取消后的孤儿清理只做了命令构造与门禁测试。
- 未配置真实 MCP 上游（含旧版 HTTP+SSE 双端点服务）；旧协议未实现，连接会失败并记录 `MCP_CONNECT_FAILED`，不以字段名宣称支持。
- 未在原前端 MCP 页面走“新增 → 编辑 → 删除 → Agent 绑定 → 对话调用”全流程；本轮未运行前端 typecheck/build。
- 未接入真实模型服务验证多工具并行调用与 MCP 工具结果对总工具上限的消耗；当前以受控上游验证单工具链路。

## T10 / M5：自然语言问数与图表

状态：代码实现与自动验证完成；真实 PostgreSQL 只读账号、MySQL/Oracle/SQL Server 驱动与真实模型服务联调待配置。

### 代码实现

- `app/analysis/entities.py` + `migrations/versions/0009_datasource.py`：`aigc_datasource`（组织、名称、类型、主机/端口/库名/URL、用户名、凭据引用、schema、语义结构 JSON、备注、启停、审计列）；显式 DDL、组织索引、凭据外键 `ON DELETE SET NULL`，upgrade/downgrade 可重复且与 ORM schema 一致。
- `app/analysis/datasources.py`：`/api/v1/datasources` 的列表/详情/创建/更新/删除、连接测试、内省、语义结构读写与目录。密码写入即 Fernet 加密并单独存 `credentials`（用途 `datasource:<id>`），任何响应 `password` 恒为空；更新时省略密码保留旧密文、显式传入则轮换；删除数据源同时删除其凭据。所有读写按 `organization_id` 隔离；写入/测试/内省/结构保存要求 `aigc:datasource:list`，读取与目录对已登录成员开放。`dbType` 仅接受 `MYSQL|POSTGRESQL|ORACLE|SQLSERVER`，结构 JSON 写入前校验形状。
- `app/analysis/catalog.py` / `structure.py`：语义结构（表/列业务名、注释、导入与启用标记）解析；目录只返回“启用数据源 + 至少一张已导入且启用表”，每表给出列数，供前端选择问数范围。
- `app/analysis/sql_policy.py`：`sqlglot` AST 遍历 + 真实表映射。只允许单条 `SELECT`/`WITH`；拒绝写语句、写 CTE、`SELECT INTO`、行锁、多语句、系统 schema、未授权表/函数、表函数与 `EXPLAIN`；方言按数据源类型解析，四种方言各有合法/非法样例。拒绝码 `ANALYSIS_SQL_REJECTED`。
- `app/analysis/executor.py`：每次查询新建 `NullPool` 引擎，PostgreSQL 使用 `SET TRANSACTION READ ONLY` + `SET LOCAL statement_timeout`，SQLite（仅测试）使用 `PRAGMA query_only=ON`；行数上限默认 1,000 并返回 `truncated`；结果做 JSON 安全转换；错误映射为 `ANALYSIS_CONNECT_FAILED`/`ANALYSIS_INTROSPECT_FAILED`/`ANALYSIS_QUERY_TIMEOUT`/`ANALYSIS_QUERY_FAILED`，日志与响应均不含 SQL 或驱动原文。平台主库连接不复用为问数凭据。
- `app/analysis/service.py`：`/api/v1/core/data-analysis/chat/stream` 的自然语言链路。先做请求校验（数据源/问题/表名非空、数据源存在且启用、所选表全部已导入且启用），再解析模型（指定 `modelId` 或最早 `CHAT|REASONING`）并构建数据源连接；SSE 先发 `message.start` 与 `log.delta(analysis.schema.loaded)`，随后是受控工具循环：`query_data`（只读 SQL）、`inspect_selected_tables`、`get_current_time`。每次 SQL 都先过 AST 策略再进只读事务；成功查询发出 `analysis.table` 与服务端生成的 `analysis.echart`（模型不编写图表配置，不 eval JS/formatter），工具失败作为结果回填模型而非中断。工具总数受 `max_tool_calls` 约束；结尾发 `message.completed`（会话/消息 ID、usage、小写 finish_reason）与 `message.stop`，异常统一发 `error` 事件。
- `app/analysis/router.py`：数据源路由与问数路由；流式入口使用短会话完成准备，SSE 期间不持有数据库事务，响应头禁用缓冲。
- `app/settings.py`：新增 `analysis_query_timeout_seconds=30`、`analysis_connect_timeout_seconds=5`、`analysis_max_rows=1000`。
- `deploy/analysis-demo.sql`：PostgreSQL 演示 schema/数据与 `langchat_reader` 只读账号（`USAGE`+`SELECT`、`default_transaction_read_only=on`），附三条应以权限错误失败的写入验收命令；本机无 PostgreSQL，未执行。
- 前端：本轮未修改。现有数据源/问数页面消费的 envelope、camelCase 字段与 SSE 事件名沿用既有契约。

### 自动验证

在 `backend/`：

- `uv run pytest -q tests/analysis tests/integration/test_datasource_analysis.py tests/integration/test_migrations.py`：64 passed
- `uv run pytest -q`：146 passed，1 warning（技能包 zip 重名，与本任务无关）
- `uv run ruff check app tests migrations`：All checks passed
- 覆盖断言：数据源 CRUD 与组织隔离、密码密文往返/省略保留/显式轮换/删除清理、写操作 RBAC（普通成员 403、分析师允许）与读操作开放；结构 JSON 非法形状拒绝、结构往返、停用表/停用数据源后目录不再出现；非 PostgreSQL/非 SQLite 驱动连接测试如实返回 `ANALYSIS_DRIVER_UNSUPPORTED`；SQL 策略覆盖多语句、写语句/写 CTE、`SELECT INTO`、锁表、系统 schema、未授权表/函数、表函数与 `EXPLAIN`，并放行合法 CTE/JOIN/聚合/UNION/派生表；执行器对真实 SQLite 文件执行查询、聚合/JOIN、行数上限与截断标记、查询错误不泄漏细节、超时映射、内省主键与可空标记、连接成功/失败映射；端到端受控模型上游两轮对话中，首轮返回 `query_data` 工具调用，真实执行 SQL 并产生 `analysis.table`（3 行、列/标题/SQL 正确）与 `analysis.echart`（bar、x 轴与数值正确），工具结果以 `role=tool` 回填后模型输出总结；选择未导入表或停用数据源在开流前以 400 明确拒绝。

### 待真实联调

- 未运行 PostgreSQL，`deploy/analysis-demo.sql` 未执行，“只读账号写入被拒”的数据库侧证据待补；当前只读保证由 AST 策略 + 事务只读 + 测试库 `PRAGMA query_only` 共同验证。
- MySQL/Oracle/SQL Server 驱动未接入，按设计返回 `ANALYSIS_DRIVER_UNSUPPORTED`；真实驱动、方言差异与连接矩阵列入 T13。
- 未配置真实模型服务；受控 httpx 上游只验证工具调用协议、SQL 执行与事件线格式，真实供应商的 SQL 纠错、并行工具调用与长结果表现待配置后确认。计划中的“纠错最多 1 次”当前以“错误回填 + 总工具上限 8 次”实现，没有单独的纠错计数器，联调时按真实模型行为再决定是否收紧。
- 未在原数据源/问数页面走“建数据源 → 测试连接 → 导入语义 → 选择表 → 对话出表/图”全流程；前端 typecheck/build 仍未在本轮运行。

## T11 / M6：应用 API Key 与对外兼容

状态：代码实现与自动验证完成；真实 SDK/curl 对真实 PostgreSQL/Redis/模型服务的联调待配置。

### 代码实现

- `app/agents/api_keys.py`：`authenticate_agent_key(raw_key) -> Principal` 以 SHA-256 散列查找 `aigc_agent_api_key`，禁用/删除的密钥、创建者账号被禁用或缺失返回 `AUTH_401`；密钥原文用 `CredentialService`（Fernet）加密写入 `credentials`（用途 `agent-api-key:<id>`），列表只返回 `mask_key(raw)` 脱敏提示，专用 `secret()` 才解密原文。`AgentApiKeyService` 的增删改查都经 `agents.load_owned`，非创建者 403；`definition_grants(agent_id, definition)` 由实际运行的不可变修订生成 `agent:run:<id>`、`knowledge:*:<id>` 等显式授权；`bound_agent_id(principal)` 从授权中取回唯一绑定的 Agent。`_stats` 按 `Run.api_key_id` 联表 `ModelCall` 汇总每个 key 的调用次数与输入/输出 token。
- `app/agents/router.py`：`GET/POST /api/v1/aigc/agents/{agent_id}/api-keys`、`PUT/DELETE /api/v1/aigc/agents/api-keys/{id}`、`GET .../{id}/secret`（返回平台 envelope `data.apiKey` 原文）、`GET .../{id}/messages`。创建响应仅此一次带原文；列表永远脱敏。
- `app/api/openai.py`：`ChatCompletionRequest` 仅接受核心字段（`model/messages/stream/stream_options/temperature/top_p/max_tokens/max_completion_tokens/user/conversation_id`），`extra='forbid'` 显式拒绝 `tools`、`n` 等未支持字段，`max_tokens` 与 `max_completion_tokens` 同时出现即 400。`to_run_input` 做字段映射；`POST /v1/chat/completions` 用 `Bearer` 密钥认证，路由到密钥绑定的 Agent（`model` 只作为别名回显），流式 `openai_sse` 只投影 `role/content/finish_reason` 与可选 usage chunk，其它内部事件（`log.delta`、`rag.retrieved`、`tool.*`、`message.completed` 的会话/消息 ID）全部丢弃；非流式返回标准 `chat.completion`，失败时以 502 OpenAI 错误对象返回。
- `app/api/errors.py`：新增 `is_external_path('/v1/')` 与 `openai_error()`；三个异常处理器与 `RequestTraceMiddleware` 对 `/v1/` 路径统一输出 OpenAI `{"error":{message,type,param,code}}`，不泄漏平台 envelope；状态码映射 401→`authentication_error`、403→`permission_error`、429→`rate_limit_error`、其余→`invalid_request_error`/`api_error`。
- `app/runtime/service.py`：`start` 仅接受 `USER|API_KEY`；API_KEY 主体的 grants 在执行前由 `resolved.definition` 重新生成（不信任请求载荷）；`Run.api_key_id` 记录密钥 ID，准入键沿用组织+主体，因此同一密钥共享一个准入桶。`app/knowledge/retrieval.py`：API_KEY 没有环境作用域，只允许显式授权（`knowledge:read:<id>`）的知识库，否则返回空。
- `app/main.py`：挂载 `openai_router`。
- 前端最小改动（记录于 `docs/frontend-changes.md`）：`agent-api-key.ts` 新增 `getAgentApiKeySecretApi`；`agent-api-key-panel.vue` 的复制按钮改为按需调用 secret 接口，`maskKey` 对已含 `****` 的列表值不再二次脱敏。

### 自动验证

在 `backend/`：

- `uv run pytest -q tests/contracts/test_openai_api.py`：7 passed
- `uv run pytest -q tests/integration/test_api_key_isolation.py`：6 passed
- `uv run pytest -q`：159 passed，1 warning（技能包 zip 重名，与本任务无关）
- `uv run ruff check app tests migrations`：All checks passed
- 覆盖断言：非流式响应为标准 OpenAI 形状（无 `code/data/requestId`、`id` 以 `chatcmpl-` 开头、`model` 回显请求别名、usage 计数正确）；流式只含 role/content/finish 与可选 usage，绝不出现 `log.delta`/`rag.retrieved`/`tool.*`/`message.completed` 的 `conversation_id` 或 trace；`tools`、`n`、缺失 `model`、双 token 上限均返回 OpenAI `invalid_request_error`；`Authorization` 缺失/错误为 `authentication_error`；`model` 别名路由到上游系统提示对应的 Agent。密钥管理：列表脱敏、非创建者 403、secret 仅创建者可读、禁用/删除生效、删除后 404。禁用密钥/禁用账号 401、禁用 Agent 403 `permission_error`。同一密钥两个并发无状态请求各自建会话、各自 usage（callCount 2、input 16/output 9）、无交叉历史；显式 `conversation_id` 不能读取他人会话（404），创建者可续聊，用户创建的会话密钥不可访问。完整 messages 上下文按 `system/user/assistant/user` 顺序转发；统计与消息日志按 `api_key_id` 归集。

### 待真实联调

- 未用真实兼容 SDK（openai-python）或 curl 对运行中的 PostgreSQL/Redis/真实模型服务验证流式与非流式；当前以 `httpx` ASGI + 受控上游覆盖协议形状与隔离语义。
- “复制出的密钥确实可用”与“日志中无密钥明文”在当前环境以自动化断言（secret 接口往返、`credentials` 只存密文、请求日志不含原文）验证，尚无生产日志落盘检查，待部署环境确认。
- 未在原前端 API Key 面板验证“创建 → 复制 → 调 OpenAI 接口”全流程；前端 typecheck/build 仍未在本轮运行。

## T12 / M6：Agent 市场与可观测隐私

状态：代码实现与自动验证完成；真实 PostgreSQL/Redis/模型服务联调与前端页面实测待配置。

### 代码实现

- `app/observability/entities.py`：`ModelCall` 新增可追溯维度与计费快照 `model_id`（索引，无外键，模型删除后报表仍可读）、`model_name`、`call_type`、`scene`、`billing_type`、`input_price/output_price/times_price`、`amount`；状态语义改为 `SUCCESS/ERROR`。
- `app/observability/usage.py`：`record_model_call` 在调用发生时快照模型 ID/名称、调用类型、场景、计费方式与三项单价，并按 `TOKEN`（输入/输出 token × 单价 ÷ 1000，`ROUND_HALF_UP` 到 6 位）或 `TIMES` 计算 `amount`；缺失 usage 或单价时 `amount` 为 `NULL`，绝不以 0 冒充未知消耗。`total_amount` 统一三条规则：窗口无调用为 0，全部可计价为求和，存在调用但均不可计价为 `NULL`。
- `app/runtime/service.py`：`_finalize` 只在模型确实被调用时写入一行 `ModelCall`，传入模型快照与价格，成功写 `SUCCESS`、失败写 `ERROR`（错误码保留 `MODEL_UPSTREAM_ERROR` 等）。
- `app/observability/service.py`：`GET /api/v1/monitor/model-calls/overview` 的聚合逻辑。窗口 null/≤0 回退 7 天、上限 90 天；四张指标卡为调用总量/Token 消耗/平均耗时/调用成功率，成功率 `%.1f%%`（无调用为 `100.0%`）；趋势按本地日零填充；provider/callType/scene 分布空值归“未标注”；Top 模型按 token 降序取 8；最近调用取 10 条且只含元数据；`unknownUsageCount` 明确统计 usage 缺失的调用。`GET /api/v1/explore/overview` 只用本组织真实 `aigc_message`/`users`/`aigc_agent` 数据：消息数/Token 消耗/新增用户与“前 7 天”比较（持平或 `±N`），应用数含草稿与发布并提示已发布数；三条趋势零填充，治理/文档/供应商/最近活动为空列表，不生成演示数字。
- `app/observability/router.py`：监控总览要求权限 `aigc:monitor:model-call`（`role_ops` 与管理员具备，普通成员 403）；Explore 对所有已登录成员开放。两者均按主体组织隔离。
- `app/agents/market.py`：`GET /api/v1/market/agents` 只返回 `PUBLISHED` 且通过 `resource_predicate(..., 'use', kind='agent')` 的 Agent，因此私有智能体不会进入他人市场，组织共享仍受“可见即可用”规则约束；`GET /api/v1/market/agents/{id}/stats` 仅所有者可读，按 `Run.api_key_id` 给出整体与每个 API Key 的调用数、输入/输出/总 token、未知 usage 数、失败数、平均耗时、快照金额与最后调用时间，不返回任何消息正文、提示词或密钥。
- `migrations/versions/0011_observability.py`：新增上述列与 `ix_aigc_model_call_model_id`；`call_type/scene` 用 server default 兼容存量行，并把历史 `COMPLETED/FAILED` 归一为 `SUCCESS/ERROR`。`tests/integration/test_migrations.py` 的 HEAD、离线段落与 ORM 精确比对同步更新。
- `app/main.py` 挂载 market/monitor/explore 路由。未改前端：监控页、Explore 页与市场页的现有 API 客户端可直接消费对应契约，本轮无必须的最小前端改动，故 `docs/frontend-changes.md` 未变。

### 自动验证

在 `backend/`：

- `uv run pytest -q tests/integration/test_monitor_privacy.py`：6 passed（先以 404 失败确认接口不存在，再实现转绿）
- `uv run pytest -q tests/integration/test_migrations.py`：2 passed（SQLite 全量升降级 + `alembic check` 与 ORM 精确一致，PostgreSQL 离线 DDL 含新索引）
- `uv run pytest -q`：165 passed，1 warning（技能包 zip 重名，与本任务无关）
- `uv run ruff check app tests migrations`：All checks passed
- 覆盖断言：私有已发布 Agent 不出现在他人管理列表/市场且直接调用 403；改为组织共享后进入两者并可运行；草稿组织共享可管理但不上市场；禁用后移出市场且调用 403；空窗口为真实零态（四项指标文案/色调、7 个零趋势点、金额 0）；0→7、500→90 的窗口回退与截断；成功+失败调用的聚合（2 次、11 token、成功率 50.0%、失败 1 次、error 色调、金额 0.0095 CNY、分布与 Top 模型/最近调用）；数据库行快照 modelId/modelName/callType/scene/计费方式/单价/金额，失败行金额与 token 均为 `NULL`；无 usage 的成功调用以 `totalToken=null`、`unknownUsageCount=1`、`totalAmount=null` 呈现；运维角色可读聚合但不能读他人密钥列表/明文/消息正文、不能改他人 Agent、市场中看不到私有 Agent；所有者可按 Key 查看聚合且无正文；Explore 使用真实用户数/消息数/Token 数与前 7 天对比，四种角色均可访问。

### 待真实联调

- 未在 PostgreSQL 上验证 0011 的批处理 ALTER 与大数据量聚合性能；当前 SQLite 迁移/ORM 精确比对与 PostgreSQL 离线 DDL 通过。
- 未对运行中的前端执行监控页、Explore 页、市场页的浏览器联调与 typecheck/build；接口契约已由集成测试覆盖。
- 未接真实模型服务，Token 与延迟为受控上游数据；计费金额仅验证 TOKEN 场景与未知 usage 语义，TIMES 计价有单元级实现但未纳入本任务集成断言。
- 未验证跨时区部署下“本地日”趋势分桶；当前以服务进程本地时区切日，待部署配置确认。

## T13 / M7：外部连接与集成矩阵

状态：代码实现与受控上游自动验证完成；2026-12-02 已完成真实 MinIO/Milvus/Docling/MySQL/Oracle 联调（5 passed），SQL Server 与 LibreOffice 明确跳过。真实模型供应商无凭据，保持待配置。逐项三栏状态见 `docs/integration-matrix.md`，启用步骤见 `deploy/optional-services.md`。

### 代码实现

- `app/models/adapters.py`：显式 `ProviderProfile` 矩阵（OpenAI/OPENAI_COMPATIBLE/DeepSeek/DashScope/智谱/火山/MiniMax/Ollama/Gemini），各自声明默认端点、协议、embedding 能力、是否支持流式 usage 与是否需要 API Key。未知供应商 `MODEL_PROVIDER_UNSUPPORTED`（400），`OPENAI_COMPATIBLE` 缺 `base_url` 为 `MODEL_CONFIG_INVALID`（400），绝不回退到其他供应商。DeepSeek/MiniMax 在发请求前拒绝 embedding；Ollama 不要求 Key 且不自动拉模型；Gemini 实现原生 `v1beta`（`contents/parts`、`x-goog-api-key`、SSE、`batchEmbedContents`、内容拦截 `MODEL_CONTENT_BLOCKED`）。
- `app/knowledge/milvus.py` + `app/knowledge/vectorstore.py`：Milvus REST v2 向量存储（无 SDK），按索引代际建集合（维度 + COSINE + AUTOINDEX），检索按 `knowledge_id` 过滤后回 SQL 校验启用状态与 `content_revision`；`LANGCHAT_VECTOR_BACKEND=PGVECTOR|MILVUS`，未知值失败。
- `app/files/s3.py` + `app/files/factory.py`：标准库 SigV4 签名、路径/虚拟主机风格、写入/分块读取/存在/删除与错误映射；`LANGCHAT_FILE_STORAGE=LOCAL|S3`，S3 配置不完整时 `FILE_STORAGE_NOT_CONFIGURED`（503），不回退本地卷。`LocalStorage` 增加 `platform='LOCAL'`，文件记录按实际后端写入平台字段。
- `app/knowledge/docling.py`：`BUILTIN|DOCLING|AUTO` 解析；Docling HTTP `/v1/convert/file`、`X-Api-Key`、`md_content` 分块；`AUTO` 仅在未配置/不可达/超时时回退并写 `DOCLING_FALLBACK:` warning，认证/限流/格式/空文档不回退；远程对象按原文件名落地临时目录；旧版 `.doc/.xls/.ppt` 经 LibreOffice 命令转换，未配置为 `DOC_CONVERTER_UNAVAILABLE`（503）。
- `app/analysis/{drivers,executor,datasources}.py`：`POSTGRESQL/MYSQL/ORACLE/SQLSERVER/SQLITE` 的 URL 构建与方言只读守卫；MySQL/Oracle/SQL Server 驱动按需安装，缺失时 `ANALYSIS_DRIVER_UNAVAILABLE`（503），未知类型 `ANALYSIS_DRIVER_UNSUPPORTED`（400）。
- `app/settings.py`、`backend/pyproject.toml`（新增 `external_service` 标记）、根与 backend `.env.example`（新增全部可选连接配置，默认全部注释/本地）。
- 文档：`docs/integration-matrix.md`（逐项实现/自动验证/真实联调）、`deploy/optional-services.md`（Milvus/S3/Docling/LibreOffice/驱动启用步骤与待联调条件）。

### 自动验证

在 `backend/`：

- `uv run pytest tests/connectors -q`：80 passed，6 skipped
- `uv run pytest -q`：245 passed，6 skipped，1 warning（技能包 zip 重名，与本任务无关）
- `uv run ruff check app tests migrations`：All checks passed
- 覆盖断言：各供应商默认端点/鉴权/`stream_options`/embedding 能力；DeepSeek/MiniMax embedding 提前拒绝；Ollama 无 Key 不带 `Authorization`；Gemini 请求体、SSE、finish reason、拦截错误；未知供应商与 `AZURE_OPENAI` 失败。Milvus 建集合/加载/插入/过滤/水合/维度不一致/HTTP 与逻辑错误/超时/未配置。S3 SigV4 已知答案、写读存删、空文件/超限、认证/限流/超时/缺失、工厂默认与缺项。Docling 三模式、回退边界、空文档、旧 Office argv/输出/超时/缺命令、远程落地清理。数据库 URL/缺驱动/方言只读守卫/SQL 策略/未知类型。
- 6 个跳过项为 `tests/connectors/test_real_services.py` 的 `external_service` 测试，未设置环境变量时以中文原因跳过，不冒充通过。

### 真实联调结果（2026-12-02）

- **通过**：MinIO（S3 写读存删）、Milvus standalone v2.5.4（REST 集合列表 + 应用存储写 2 段读回 2 行）、Docling serve（健康检查 + 应用解析 3 块）、MySQL 8.4（只读 `SELECT 1`）、Oracle XE 21c（`SELECT 1 FROM dual`）。
- 执行 `uv run pytest tests/connectors/test_real_services.py -q -m external_service -rs`：**5 passed，1 skipped**。
- **跳过（不计通过）**：SQL Server（无 `aioodbc`/ODBC Driver 18）、LibreOffice（无 `soffice`）。
- 测试修正：Oracle 的 `SELECT 1` 改为 `SELECT 1 FROM dual`，其余方言不变。
- 仍在待配置：真实模型供应商 Key；真实 S3 + Docling 串联；浏览器端 S3 预览/Docling 进度/Milvus 检索页面。

## T14 / M8：整体验收、资源与交付（部分完成）

状态：一期验收已完成（2026-12-02）。真实容量测量、20,000 分段/并行索引、取消名额复用、备份恢复演练、Playwright E2E 与前端 typecheck/build 均已完成；真实模型供应商、SQL Server、LibreOffice 明确待配置/跳过，不冒充通过。

### 代码实现

- `backend/tests/load/scenarios.py`：OpenAI 兼容入口的受控负载驱动，支持 1/3/5 路并发、指定时长、1 秒采样，输出请求数、成功率、错误码、总延迟与 TTFT 的 p50/p95/p99/max 及逐秒快照；后端不可达或鉴权失败按错误记录，不伪造成功。
- `backend/tests/load/test_scenarios.py`：以 `httpx.MockTransport` 验证分位数、汇总、请求形状、SSE TTFT 识别、OpenAI 错误码映射与多 worker 采集（6 passed）。
- `README.md`：依赖、Compose/本地启动、关键配置、模型与权限、扩展连接、测试命令、备份恢复、前端许可与当前限制、故障处理。
- `deploy/backup-restore.md`：数据库/文件卷/主密钥的备份与隔离恢复步骤、验证清单与风险。
- `docs/capacity-report.md`、`docs/restore-report.md`：测量/演练方法、待填结果与已完成的替代验证。
- `docs/frontend-changes.md`：记录 T13 无前端改动；T14 E2E **已创建** `frontend/tests/e2e/phase1.spec.ts`（含 `auth.setup.ts`/`playwright.config.ts`），2026-12-02 在真实前后端链路执行 **11 passed（43.9 s）**，详见 `docs/frontend-changes.md`。

### 自动验证（2026-12-02 最终）

在 `backend/`：

- `uv run pytest -q`：**251 passed，6 skipped，1 warning**（warning 为技能包 zip 重名，与本任务无关；6 skipped 为未设置环境变量的 `external_service` 测试）
- `uv run ruff check app tests migrations`：**All checks passed**
- `uv run pytest tests/load -q`：6 passed
- `pnpm --filter @vben/web-naive typecheck`：通过
- `pnpm --filter @vben/web-naive build`：通过（10.72s，产物 `apps/langchat/dist` 未入库）
- Playwright：`frontend/tests/e2e/phase1.spec.ts` **11 passed（43.9 s）**，Chromium，真实 Vite 5888 + Docker PG/Redis/API/Nginx + 受控上游

### 真实验收证据

- **容量**：1/3/5 路 × 600 s，28,107 请求 0 失败；首事件 p95 61.5/122.1/370.5 ms；吞吐 10.00/20.05/16.80 rps。详见 `docs/capacity-report.md`。
- **20,000 分段**：0 失败，服务端 embedding 12.75 s，向量表 4,920 kB；并行索引期间聊天 0 失败但吞吐降至 9.34 rps。
- **取消**：10/10 断开成功，后续请求 200，名额可复用。
- **监控 10 万行**：冷 8.52 s / 热中位数 2.32 s，记录为性能缺口。
- **恢复演练**：dump 114,765 B → `langchat_restore` 约 1 s，32 表、`0011_observability`、登录/对话/文档/凭据/API Key/知识检索校验通过；详见 `docs/restore-report.md`。
- **外部服务**：5 passed（MinIO/Milvus/Docling/MySQL/Oracle），1 skipped（SQL Server）；LibreOffice 跳过。
- **前端**：typecheck/build 通过；E2E 11 passed。

### 未完成项与原因

- **真实模型供应商**：无任何真实 Key，按约束不询问、不伪造；受控 stub 数字已单独标注，不能当作真实模型延迟。
- **SQL Server**：未安装 `aioodbc` 与 ODBC Driver 18，镜像虽已拉取但无法连接；明确跳过，不计通过。
- **LibreOffice**：本机无 `soffice`，旧 Office 转换仅有自动测试（注入 runner），真实转换未执行。
- **监控聚合性能**：10 万行冷 8.52 s / 热 2.32 s，测量时未建 `create_time` 索引，本期只测量未优化。后续 `0034`（2026-12-06）已补 `aigc_model_call(create_time)` 索引，但概览全窗口聚合无 LIMIT，100k/1M 抽样实测未复现正向收益，优化仍待办。
- **并发扩展性**：单 API Key 的 principal 上限为 2，3/5 路未形成真正并行；更高并发需多 Key/多主体。
- **pgvector ANN**：测量时仅主键 btree，检索为精确扫描；`0035`（2026-12-06）已为现有 collection 建 HNSW 余弦索引（20000×32d 抽样：3.64 ms vs 精确 8.07 ms，recall@10≈0.89），更大规模与真实模型维度待复测。
- **浏览器外部服务页面**：S3 预览、Docling 进度、Milvus 检索页面未在浏览器验证。

## 下一步

1. 有真实模型凭据时，按供应商分别补测首 token/总延迟、限流与配额；保持与受控 stub 数字分开记录。
2. 为 `aigc_model_call.create_time` 评估索引或预聚合，目标把 10 万行监控查询降到 1 s 内；先出执行计划再改表。
3. 安装 `aioodbc` + ODBC Driver 18 后补 SQL Server 联调；安装 LibreOffice 后补真实旧 Office 转换。
4. 用多把 Agent API Key/多个 principal 重跑 5 路并发，验证 principal 上限解除后的真实扩展性。
5. pgvector 引入 HNSW/IVF 前先做检索延迟基线；当前精确扫描结论不外推到更大数据集。

