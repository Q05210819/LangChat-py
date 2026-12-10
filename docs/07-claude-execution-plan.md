# LangNexa Python 一期 Implementation Plan

> **For agentic workers / Claude Code：** 用户已指定 Claude Code 实施。按下列复选框逐项执行；若运行环境具备 superpowers，可使用 executing-plans 或 subagent-driven-development，否则采用相同的逐任务实施、验证和记录流程，不需要为此安装插件。本次方案会话不执行产品开发。

**Goal：** 保留原 Vue workspace，实现可部署、可验证的 Python 一期后端，并保留图二所需的实际扩展边界。

**Architecture：** FastAPI 模块化单体，LangGraph 标准 Agent，PostgreSQL/pgvector，Celery 单并发文档 worker。业务运行与平台 SSE、对外 Chat Completions 分离；权限检查覆盖文件、知识、后台任务和工具。

**Tech Stack：** Python 3.12、uv、FastAPI/Pydantic 2、SQLAlchemy 2/Alembic、LangGraph、Celery/Redis；原 Vue 3/TypeScript/pnpm。

**Spec：** [正式设计](./langnexa-python-design.md)、[决策](./01-design-decisions.md)、[契约](./04-frontend-contracts.md)、[容量](./03-local-capacity.md)。里程碑关系见 [06](./06-implementation-tasks.md)。

## 全局约束

- 上游 SHA 固定为 `2a6285a6b8c51d51cdc599771bb667a30bc03f5c`。`reference/langchat` 只作参考，实施位于新的 `backend/` 和完整 `frontend/` workspace；保留许可证及 NOTICE。
- 单组织、多用户、全新安装；资源默认 PRIVATE，显式 ORG 共享；会话个人私有。角色种子沿用 ADMIN/USER/OPS/ANALYST 及稳定字符串 ID。
- 平台 `/api/v1/...`、原 envelope、camelCase、字符串 ID、毫秒时间、原 SSE；对外 `/v1/chat/completions`。不把框架默认 DTO 直接暴露给前端。
- 默认云端/远程聊天及 embedding；模型、外部数据库凭据通过配置提供。没有外部密钥也能登录和管理；不自动下载模型或启用所有重组件。
- 基础平台 1 API worker、Celery concurrency=1/prefetch=1，容器预算约 3GiB。运行上限全局 5、每主体 2；同会话 1 个活跃写入运行。参数详见设计第 7–8 节。
- 对真实边界写先失败再通过的测试；文件复制、文档措辞等低风险任务以构建/人工检查验证即可，不为目录存在写空泛测试。
- 每个任务验证通过后提交一份可审阅的本地 commit；提交前检查未暂存密钥。跨会话只读进度表续做，不重新访谈已确认决策。

## 重点复核的五类情况

| 情况 | 预期 | 负责任务 |
| --- | --- | --- |
| 原前端的中文流被分在任意网络字节边界 | 文本不损坏，事件不丢不重，完成元数据可用 | T5 |
| 共享 KB 转为私有、索引期间编辑分段 | 不继续召回撤销内容，不混用新正文与旧向量 | T6/T7 |
| 断流、取消和完成同时发生 | 一次终态，额度/连接释放，无重复 assistant 消息 | T5 |
| 任务重复投递、旧 worker 恢复后提交 | 只有当前 attempt_token/代次可激活索引 | T7 |
| 同 API Key 并发且使用不同 messages | 各自上下文、用量、响应独立，不共用固定会话 | T11 |

## 文件与接口约定

以下是待创建路径，现阶段并不存在产品代码。每个领域包含必要的 `entities.py`（SQLAlchemy）、`schemas.py`（DTO）和 `service.py`，只有任务列明的实际职责才进一步拆文件。`app/models` 指 AI 模型领域，ORM 实体放各领域，避免形成同名含糊的大文件。

| 路径 | 职责 |
| --- | --- |
| `backend/app/main.py`, `settings.py`, `db.py` | 生命周期、配置、连接池；不可在 import 时连接外部服务 |
| `backend/app/api/platform.py`, `errors.py`, `sse.py`, `openai.py` | 路由装配、平台错误、流转换、对外协议 |
| `backend/app/auth/` | 身份、角色/菜单、资源校验、凭据加密 |
| `backend/app/agents/`, `models/` | Agent 修订/密钥、模型配置与接入 |
| `backend/app/runtime/` | 输入/事件类型、标准图、运行服务、上下文预算与限额 |
| `backend/app/knowledge/`, `jobs/` | 文档/分段/检索、索引任务、领取与恢复 |
| `backend/app/files/`, `tools/`, `analysis/`, `observability/` | 文件授权、Skill/MCP/工具、问数、调用与聚合 |
| `backend/migrations/`, `backend/tests/` | 持续迁移与契约/集成测试 |
| `frontend/` | 原 `langchat-ui` 完整副本，不能只复制 `apps/langnexa` |
| `compose.yaml`, `deploy/`, `.env.example` | 本机与 Linux 一致的部署、代理与恢复说明 |
| `docs/implementation-progress.md` | 每任务实现/验证/待外部配置与最后验证时间 |

跨任务只固定必要接口，领域类型在所属任务定义；同名类型后续必须直接导入。路由 DTO 在 T1 对照前端生成；下列内部类型不要求前端改字段。签名中的 `AsyncSession` 为单次短事务，流式生命周期内不能一直持有事务。

## T1 / M0：上游、契约与可启动基线

**创建：** `backend/pyproject.toml`、`backend/uv.lock`、`backend/app/main.py`、`settings.py`、`db.py`、`backend/tests/contracts/test_envelope.py`、`docs/contracts/platform-api.md`、`docs/contracts/fixtures/`、`docs/implementation-progress.md`、`docs/upstream-baseline.md`；复制完整 `frontend/`。

**产出接口：** `create_app(settings: Settings) -> FastAPI`；`Settings` 至少覆盖数据库/Redis、加密主密钥、文件根、运行与文件限额；对未配置模型服务允许启动，不允许静默生成重启即丢失的加密密钥。

- [ ] 用固定 SHA、前端 `src/api`、Java Controller/DTO 对照 128 条静态映射，写出一期每条路由的方法、完整路径、请求/响应、角色及资源限制，补入会话 POST/PUT/DELETE。图片页标为后移；标注样例来自静态推导还是实际采样。
- [ ] 复制 workspace、原 lockfile 和许可文件；锁定 Python 3.12、pnpm 10.32.1、符合 upstream engines 的一个 Node 版本。锁文件更新必须有原因，不能先批量升级依赖。
- [ ] 在 envelope 测试中断言成功 code、字符串 ID/毫秒时间，以及校验错误仍是平台 envelope；先运行失败，再实现 `api/errors.py` 与请求 ID 中间件。
- [ ] 创建 `GET /health/live` 和 `GET /health/ready`；ready 验证数据库/Redis，模型未配不判为不健康。
- [ ] 在 backend 运行 `uv run pytest tests/contracts/test_envelope.py -q`；在 frontend 运行 `pnpm install --frozen-lockfile`、`pnpm --filter @vben/web-naive typecheck`、`pnpm --filter @vben/web-naive build`。预期通过；若原代码已有失败，先记录并定位修复，不宣称通过。
- [ ] 提交工程/契约基线；后续每任务均更新进度并提交，不把 128 条路由当作已验证 API 数量。

## T2 / M1：身份、菜单、资源与凭据

**创建：** `backend/app/auth/{entities,schemas,principal,policy,credentials,service,router,seed}.py`、首批 Alembic 迁移、`backend/tests/integration/test_auth_policy.py`、`test_credentials.py`。

**产出接口：**

- `Principal`：`kind: USER|API_KEY`、`subject_id: str`、`organization_id: str`、`user_id: str|None`、`permissions: frozenset[str]`；只从认证结果构造。
- `ResourceRef`：`kind`、`id`；`authorize(db: AsyncSession, principal: Principal, action: str, resource: ResourceRef) -> None` 读取当前资源后允许或抛领域权限错误，列表提供等价的查询条件而非逐行后过滤。
- `CredentialService.encrypt(value: str) -> EncryptedSecret`、`decrypt(secret: EncryptedSecret) -> str`；`EncryptedSecret` 含密文与密钥版本，明文不进入普通 DTO。

- [ ] 先写并运行失败测试：raw token 登录、退出失效、禁用账号后拒绝、角色改变影响服务端；伪造 owner/org 字段不能提权；管理员角色默认不读取他人私有会话。
- [ ] 实现唯一组织、四类角色/原菜单、随机 token 散列、Argon2id、登录/当前用户/路由和用户角色菜单 CRUD。保留 `tokenName=Authorization`；原 refresh 默认关闭。
- [ ] 先测加密往返、主密钥错误、留空保留和显式清除；实现凭据保存/更新与脱敏，主密钥由部署配置提供。
- [ ] 在 backend 运行 `uv run alembic upgrade head`、`uv run python -m app.auth.seed`，重复 seed 不重复数据；运行两个测试文件并从原登录页进入真实首页。
- [ ] 提交身份基线；`.env.example` 只含说明和占位，初始化密码不使用上游演示默认值。

## T3 / M1：文件与基础部署

**创建：** `backend/app/files/{entities,schemas,storage,service,router}.py`、`backend/tests/integration/test_file_access.py`、`backend/Dockerfile`、`deploy/nginx.conf`、`compose.yaml`、`.env.example`。

**产出接口：** `FileRef` 含 `id/object_key/media_type/size/sha256`；`FileService.put(principal: Principal, upload: AsyncIterator[bytes], metadata: UploadMetadata) -> FileRef`；`open(principal: Principal, file_id: str) -> AsyncIterator[bytes]`。`UploadMetadata` 包含用途、原文件名与关联资源；服务器决定归属。底层 `LocalStorage` 的 object key 只由服务端生成。

- [ ] 先测试用户 A/B 无法互读文件、路径穿越、超 20MiB 上传终止并清理临时文件、签名过期/撤销资源后不能下载；再实现默认本地卷与授权下载。
- [ ] 兼容原上传返回值和预览方式；URL-only 预览使用短期签名地址，不能直接公开整个上传目录。
- [ ] 配置 PG16/pgvector、Redis AOF/noeviction、Nginx、API、单 worker，以及一次性 migrate/init 服务；固定镜像版本或摘要。给各容器设置容量文档的内存限制与日志轮转。
- [ ] 运行 `uv run pytest tests/integration/test_file_access.py -q`、根目录 `docker compose config --quiet`；启动基础服务并在空卷完成初始化/登录/上传。不运行 `down -v` 删除已有业务卷来代替迁移。
- [ ] 提交文件/部署基线。S3 实现属于 T13，不用空成功响应占位。

## T4 / M2：模型与 Agent 修订

**创建：** `backend/app/models/{entities,schemas,types,adapters,service,router}.py`、`backend/app/agents/{entities,schemas,service,router}.py`、`backend/tests/integration/test_agent_scope.py`、`backend/tests/models/test_model_stream.py`。

**修改副本：** `frontend/apps/langnexa/src/api/aigc/{agent,knowledge}.ts`（knowledge 的落地在 T6）、`views/agents/components/agent-config-panel.vue`、`views/agents/builder-utils.ts`；可按原组件实际字段绑定位置作最小调整并列入变更清单。

**产出接口：**

- `AgentRevision`：不可变 revision_id/agent_id/schema_version/definition；`resolve_agent(db, principal: Principal, agent_id: str, revision_id: str|None = None) -> AgentRevision` 校验当前状态与访问范围。
- `ModelRequest` 含 messages、tools、采样参数、输出 token 限额；`ModelChunk` 是 `TEXT|TOOL_DELTA|USAGE|FINISH` 的规范增量；`ModelAdapter.stream(request: ModelRequest) -> AsyncIterator[ModelChunk]`，`embed(texts: Sequence[str]) -> EmbeddingBatch`。`EmbeddingBatch` 记录模型指纹、维度、向量；不支持 embedding 时明确抛能力错误。

- [ ] 先测私有 Agent 不可见、启停与 visibility 独立、Agent 发布引用私有 KB 被拒绝；KB 检查复用 policy，T6 完成后补完整集成验证。
- [ ] 实现模型/Agent CRUD、修订快照、模型能力验证、凭据引用；先贯通一个可控 OpenAI 兼容模型，再实现 T13 供应商矩阵。
- [ ] 测模型流含文本、tool delta、usage 缺失、上游 429/异常断开；实现规范增量，未知 usage 内部为 null，禁止静默 fallback 到另一供应商。
- [ ] 跑本任务两个测试文件；用原 Agent 构建页面保存/回读，增加原样式的私人/组织共享控件，用户未提供真实模型时使用隔离测试服务。
- [ ] 提交模型与 Agent，记录价格单位/币种与模型窗口配置。

## T5 / M2：会话、标准图与 SSE

**创建：** `backend/app/runtime/{types,context,admission,graph,service}.py`、`backend/app/agents/conversations.py`、`backend/app/observability/{entities,usage}.py`、`backend/app/api/sse.py`、`backend/tests/integration/test_run_lifecycle.py`、`backend/tests/contracts/test_platform_sse.py`。

**产出接口：**

- `RunInput`：agent_id、可选 conversation_id、完整消息或平台输入、附件/变量、调用参数；两种入口由各适配器构造，不信任客户端主体。
- `RunContext`：run_id、principal、agent_revision_id、deadline、取消信号；`RunEvent`：run_id/seq/type/schema_version/payload。
- `RunService.start(principal: Principal, request: RunInput) -> RunHandle`；`RunHandle` 提供 run_id、`events: AsyncIterator[RunEvent]` 与 `cancel() -> Awaitable[None]`；`platform_sse(events: AsyncIterator[RunEvent]) -> AsyncIterator[bytes]` 只做协议转换。

- [ ] 先写测试覆盖会话新建/改名/删除/归属；同会话并发第二个请求返回冲突，无状态请求不占会话锁；running/queued 部分唯一索引生效。
- [ ] 实现业务 runs/messages/run_events/model_calls、上下文预算和真实 LangGraph 标准图；先模型路径，T7/T9 接入检索/工具。checkpointer 按 run 关联，历史仍从业务消息读取。
- [ ] 先测 5 个全局名额和每主体 2 个名额、模型失败/用户断开/取消竞争时名额均释放；实现共享 admission 与条件终态更新。进程重启将遗留运行标记中断，不盲目重放工具。
- [ ] 先测中文“你好世界”的 UTF-8 在每个字节位置分割、同包多事件、角色/内容/完成/finish_reason/[DONE] 顺序，以及工具和引用 event 的嵌套位置；实现原 SSE 格式并用原前端解析器实际消费。
- [ ] 设置 180 秒 run、60 秒模型空闲、30 秒单工具、8 次工具、图递归 32 的起点；超时/取消关闭上游、有界输出缓冲，部分内容只有一条 assistant 记录。
- [ ] 跑本任务两份测试，在原调试页面实际流式输入/停止/历史回读；关闭 Nginx SSE 缓冲。提交运行纵向链路。

## T6 / M3：文档、解析、分段及即时权限

**创建：** `backend/app/knowledge/{entities,schemas,parsers,segments,service,router}.py`、`backend/tests/knowledge/test_parse_formats.py`、`backend/tests/integration/test_knowledge_scope.py`、合法及损坏的小型文件样例。

**修改：** `frontend/apps/langnexa/src/views/knowledges/edit.vue`、`src/api/aigc/knowledge.ts` 的可见性字段。

**产出接口：** `ParsedDocument` 含标准文本块、来源位置、parser_name/parser_version、warnings；`parse_document(source: Path, options: ParseOptions) -> ParsedDocument` 为同步函数，只在 worker/受限线程执行。`SegmentSnapshot` 含 id、document_id、content_revision、text、来源、enabled。

- [ ] 先测 TXT/MD/CSV、文本 PDF、DOCX/XLSX/PPTX 及 TEXT/MARKDOWN/QA；损坏文件失败、扫描 PDF 无文本时提示，不把空结果标成索引成功。大表逐行读取、无意义公式不执行。
- [ ] 实现文档上传/预览、配置与分段 CRUD；分段编辑递增 content_revision 并立即退出召回，文档停用/删除立即生效。
- [ ] 先测 A 的私有 KB 不可被 B 预览/分段下载/绑定；组织 Agent 只能绑定 ORG KB；ORG→PRIVATE 后新 run 拒绝，已运行后续检索也拒绝。引用返回前重新检查。
- [ ] 实现发布/绑定及运行时权限检查，使用同一个 policy 入口；不要自动把 KB 改成共享来使发布成功。
- [ ] 跑两份测试并在原文档页完成解析预览、分段编辑和共享控件操作；提交文档链路。

## T7 / M3：可恢复任务、pgvector 与 RAG

**创建：** `backend/app/jobs/{entities,celery_app,leases,reconcile,tasks}.py`、`backend/app/knowledge/{indexing,retrieval,pgvector}.py`、`backend/tests/integration/test_index_recovery.py`、`test_retrieval_scope.py`。

**产出接口：**

- `enqueue_index(db: AsyncSession, principal: Principal, document_id: str) -> JobRef`：事务创建事实，提交后投递；`JobRef` 含 job_id/generation_id。
- `claim_job(job_id: str, worker_id: str) -> JobLease|None`：原子领取，`JobLease` 含 job_id/attempt_token/lease_expires_at；所有后续写回检查该 token。
- `RetrievalRequest` 含 principal、agent_revision_id、KB 集合、query、top_k、min_score；`retrieve(request: RetrievalRequest) -> list[KnowledgeHit]`；`KnowledgeHit` 含 KB/文档/分段/revision/正文/来源/分数。

- [ ] 先测重复投递、worker 中断、新任务重建后旧任务完成、编辑分段时向量未完成：只有当前版本有效，无重复激活和越权召回。
- [ ] 实现 heartbeat=15s、lease=120s、最多 3 次、queued 60s 后对账、每 30s 扫描；soft/hard=540/600s、visibility=900s，按设计配置 late ack/AOF/prefetch。确定性解析错误不反复重试。
- [ ] 实现默认 pgvector 的维度/指纹约束、待建 generation、分批 embed（起点 16）、事务切换和延迟清理。维度不可混用；不采用全库固定一个 vector(1536) 假设。物理集合映射使用系统生成标识的固定维度表；默认先精确检索，高维 HNSW/halfvec 按正式设计的兼容限制验收。
- [ ] 先测权限和 enabled 条件进入向量查询，topK 不能先全局召回再过滤；验证 minScore 与实际距离关系；检索返回前复核权限/版本。
- [ ] 向 LangGraph 接入 retrieve，映射引用到原 rag.retrieved。运行两份测试、杀死实际 worker 做一次恢复检查，并从原页面上传到回答引用走通；提交 RAG 链路。

## T8 / M4：Skill 包与文档工具

**创建：** `backend/app/tools/{types,registry,skills,router}.py`、`backend/tests/integration/test_skill_packages.py`。

**产出接口：** `ToolCall` 含 call_id/name/arguments；`ToolResult` 含 call_id/status/content/file_refs/truncated；`ToolExecutor.execute(context: RunContext, call: ToolCall) -> ToolResult`；注册工具具有 JSON Schema 与权限标识。`read_skill_document(principal: Principal, skill_version_id: str, relative_path: str) -> str` 按不可变版本读取。

- [ ] 先测正常入口/引用读取、`../`/绝对路径/链接路径拒绝、压缩炸弹和文件数限制、非授权用户拒绝；解压前后总大小/单文件/总文件数参数加入 Settings（起点 20MiB/100MiB/1,000 文件）。
- [ ] 实现原 Skill 上传包/目录、元数据、文件树/编辑/下载/启停；内容编辑创建新 skill version。读取入口只返回文档，不执行脚本。
- [ ] 实现已注册工具参数校验、上下文和脱敏前后事件；用模型测试工具调用读入口及引用，再继续回答。
- [ ] 跑本任务测试并操作原 Skill 页；提交 Skill 工具链路。

## T9 / M4：MCP 网络与可信 STDIO

**创建：** `backend/app/tools/{mcp,mcp_stdio}.py`、`backend/tests/integration/test_mcp_sessions.py`、`deploy/mcp-remote-engine.md`。

**使用：** T8 ToolCall/ToolResult/ToolExecutor 和 T5 RunContext。`McpManager.list_tools(principal: Principal, server_id: str) -> list[ToolDefinition]`，`call(context: RunContext, server_id: str, call: ToolCall) -> ToolResult`；ToolDefinition 在 `tools/types.py` 定义 name/JSON Schema/授权标识。

- [ ] 启动测试用网络 MCP，先测发现/调用、鉴权失败、超时、服务停用/凭据轮换后会话失效；同一 server 的不同授权上下文不能串凭据。
- [ ] 使用官方 Python SDK 实现 Streamable HTTP；前端 SSE/HTTP 映射如实说明。若实现旧 SSE，另加真实握手测试，不凭字段名宣称支持。
- [ ] 接入工具循环，工具结果返回模型并计入总工具上限；有副作用工具出错不自动重试。
- [ ] 实现可选远端 Engine mTLS + Docker CLI + SDK stdio；固定运维端点、镜像/参数白名单、容器资源上限、取消/孤儿容器清理、并发 1。不得挂本机 socket；不写独立 runner 服务。未配返回 MCP_STDIO_NOT_CONFIGURED。
- [ ] 跑网络测试及未配置路径测试；远端实测另记在连接矩阵。原 MCP 页面真实增删改和一次工具对话通过后提交。

## T10 / M5：自然语言问数与图表

**创建：** `backend/app/analysis/{entities,schemas,datasources,catalog,sql_policy,executor,service,router}.py`、`backend/tests/analysis/test_sql_policy.py`、`backend/tests/integration/test_analysis_readonly.py`、`deploy/analysis-demo.sql`。

**产出接口：** `generate_sql(principal: Principal, request: AnalysisInput) -> SQLCandidate`；`validate_sql(principal: Principal, datasource_id: str, candidate: SQLCandidate) -> ValidatedQuery`；`execute_query(principal: Principal, query: ValidatedQuery) -> QueryResult`。AnalysisInput 含数据源/提问，SQLCandidate 含 SQL/方言，ValidatedQuery 含校验后的 SQL/真实表范围/限额；QueryResult 含列、行、truncated、耗时。执行前再次校验当前权限。

- [ ] 先建独立只读 PostgreSQL 演示账号与分析数据，证明账号没有写权限；平台主库连接不复用为用户问数凭据。
- [ ] 先测多语句、写 CTE、SELECT INTO、锁表、越权表/函数被拒，合法 CTE/JOIN/聚合可执行；四种方言分别有语法样例。
- [ ] 实现原数据源 CRUD、连接测试、内省、导入/自定义语义及目录；sqlglot AST 遍历 + 真实表映射检查 + 只读数据库/事务，查询 30 秒、最多 1,000 行并标明截断。
- [ ] 实现自然语言到受限查询到表格/ECharts JSON 配置；模型纠错最多 1 次，每次完整校验。图表只接受支持类型/JSON 数据，不 eval JS/formatter。
- [ ] 跑两份测试并用原数据源/问数页面操作；大结果/超时/无权限有清楚提示。提交问数纵向链路，其他驱动实测列 T13。

## T11 / M6：应用 API Key 与对外兼容

**创建：** `backend/app/agents/api_keys.py`、`backend/app/api/openai.py`、`backend/tests/contracts/test_openai_api.py`、`backend/tests/integration/test_api_key_isolation.py`。

**修改：** `frontend/apps/langnexa/src/api/aigc/agent-api-key.ts`、`views/agents/components/agent-api-key-panel.vue`。

**产出接口：** `authenticate_agent_key(raw_key: str) -> Principal`；`to_run_input(request: ChatCompletionRequest) -> RunInput`。ChatCompletionRequest 按已支持核心字段定义；密钥 secret 接口返回平台 envelope，data.apiKey 为真实值。外部错误用 OpenAI error 对象，不能包平台 envelope。

- [ ] 先测完整 messages 包含 system/user/assistant，上下文保留；同 key 两次并发无状态请求没有交叉历史/用量；显式会话扩展不能访问别人的会话。
- [ ] 实现密钥散列查询+加密原文、创建/更新/撤销；新增 `GET /api/v1/aigc/agents/api-keys/{id}/secret` 专用读取操作，列表掩码，原复制按钮调用该接口。创建者或专用权限可读，普通成员不可读。
- [ ] 实现 Bearer key 入口、stream/non-stream、model 的兼容取值规则（按原客户端示例与 Agent 绑定映射记录），运行接 T5 同一 admission；不支持的功能字段明确拒绝/说明，不能静默假装执行。
- [ ] 先测对外 SSE 仅公开文本/正常协议元数据，不泄露平台日志、RAG 正文、内部工具结果；token usage 按本次 run_id。停用 key/账号/Agent 阻断新请求。
- [ ] 跑两份测试，用标准兼容 SDK/curl 调通流式与非流式；复制所得密钥实际可用且日志不含原文。提交对外 API。

## T12 / M6：市场、统计与运营权限

**创建：** `backend/app/agents/market.py`、`backend/app/observability/{service,router}.py`、`backend/tests/integration/test_monitor_privacy.py`。

**使用：** T2 Principal/policy、T4 可见性和 T5 model_calls，所有金额使用 Decimal/调用时价格快照。

- [ ] 先测私有 Agent 不进入他人市场、组织共享受 USE 权限限制；统计可聚合但其他人正文日志不可因 OPS 权限自动读取。
- [ ] 实现原市场/概览/模型调用报表与 Agent/API Key 调用统计；unknown usage 不当零消费，时延/错误/模型维度来自真实 model_calls。
- [ ] 跑本任务测试并打开原市场/监控页；无数据时真实空态而非演示数值。提交运营页面。

## T13 / M7：一期其余连接与可选部署

**创建：** `backend/app/knowledge/milvus.py`、`backend/app/files/s3.py`、`backend/app/knowledge/docling.py`、按需的旧 Office 转换适配；修改 models/adapters、analysis/datasources；`backend/tests/connectors/`、`docs/integration-matrix.md`、`deploy/optional-services.md`。

**使用：** T4 ModelAdapter、T6 ParsedDocument、T7 KnowledgeHit、T3 FileService、T10 QueryResult。适配器复用同样的权限/状态流程，不能旁路成独立无权限接口。

- [ ] 分别补齐 OpenAI/兼容/DeepSeek/DashScope/智谱/Gemini/火山/MiniMax/Ollama 的实际协议和文本能力；embedding 单独按真实能力配置。Azure/Anthropic 是后续可选增强。
- [ ] 为每个适配器先写可控服务的请求/分片/认证失败/错误映射测试，再实现参数转换；DeepSeek 等不声明没有的 embedding 能力，Ollama 不自动拉模型。
- [ ] 实现并测试 Milvus 的权限过滤/维度、S3 签名与授权、Docling BUILTIN/DOCLING/AUTO、旧 Office 按需转换；失败不静默生成空内容。
- [ ] 完成 MYSQL/POSTGRESQL/ORACLE/SQLSERVER 驱动及方言差异；按需安装相应驱动，提供环境要求和真实连接步骤。
- [ ] 在 backend 运行 `uv run pytest tests/connectors -q`；依赖外部配置的测试显式标记并报告跳过原因。连接矩阵逐项记录实现/自动验证/真实联调三栏，未实测不能写通过。
- [ ] 确认可选服务默认不全启动；提交连接实现、条件及剩余联调项。

## T14 / M8：整体验收、资源与交付

**创建：** `backend/tests/load/scenarios.py`、`frontend/tests/e2e/phase1.spec.ts`、`frontend/playwright.config.ts`（可复用既有配置）、`docs/capacity-report.md`、`docs/restore-report.md`、`docs/frontend-changes.md`、`README.md`、`deploy/backup-restore.md`。

- [ ] 关键 E2E 使用真实后端/数据库、隔离模型/MCP 测试服务：登录/角色、Agent 调试、文件/知识索引、Skill/MCP、问数图表、市场/密钥/监控。不得通过拦截所有 API 返回静态 mock 来验收。
- [ ] 运行 `uv run pytest`；frontend 的 app typecheck/build 和 `pnpm exec playwright test -c playwright.config.ts`。保留测试结果，修复回归后才交付。
- [ ] 使用受控模型上游按 1/3/5 路、每档 10 分钟、1 秒采样测试平台；装载 20,000 分段并同时跑一个索引任务，记录 CPU/RAM/延迟/错误/取消释放/数据库索引大小。5 路失败则调整公布目标，不硬写通过。
- [ ] 基础负载通过起点：无 OOM/丢失事件/越权；平台自身错误率 <1%；受控本机模型上游下首事件额外延迟 p95 <500ms；取消后 2 秒内额度可复用。真实模型延迟独立记录，超出目标时定位并写修正后的基线。
- [ ] 限定少量真实聊天+embedding 请求验证端到端；无凭据则在矩阵写明待联调。单路 Ollama 另测，不与云端容量混写。
- [ ] 杀 worker/重启 Redis/API 验证任务恢复、run 终态与不可重放工具；对全新隔离卷恢复数据库/文件/主密钥，证明聊天、知识引用与凭据仍可用。不可在业务卷做破坏性演练。
- [ ] README 包含依赖、配置、首次启动、模型配置、权限、扩展连接、备份/恢复和故障处理；列全前端最小差异/许可/未完成项，更新进度表。
- [ ] 最终报告明确“实现完成”“已自动验证”“真实服务待联调”，列实测容量。M0–M8 和需要外部服务的验收证据齐全后，才能称一期完整验收通过。

## 常用验证命令的工作目录

| 工作目录 | 命令 | 通过含义 |
| --- | --- | --- |
| `backend/` | `uv sync --frozen` | 依赖可按锁文件重建 |
| `backend/` | `uv run alembic upgrade head` | 当前迁移执行成功；仍须空库/已有库分别验证 |
| `backend/` | `uv run pytest` | 当前测试集通过，跳过项单独列明 |
| `frontend/` | `pnpm --filter @vben/web-naive typecheck` | 原 app 类型检查通过 |
| `frontend/` | `pnpm --filter @vben/web-naive build` | 原 app 及其依赖构建成功，不要求构建整个无关 monorepo |
| `frontend/` | `pnpm exec playwright test -c playwright.config.ts` | T14 配置的端到端测试通过 |
| 根目录 | `docker compose config --quiet` | Compose 配置有效，不代表服务已联调 |

这些命令属于未来实施验证，本方案会话没有运行产品或上述测试。开发者应使用当前环境合适的 shell，不照抄不适用的目录分隔符或依赖本机绝对路径。
