# LangChat-py 二期（图二）实施方案

> **现状更新（2026-12-06）**：本文件是二期规划历史草案。其后二期 M1–M8 已合并（`7fdb2b7`），并在其上完成 SaaS 五波（PR #1–#6：多租户 SaaS，共享库 + 行级 `organization_id`、自助注册、套餐/用量/计费、租户生命周期），当前迁移 HEAD 为 **`0035_knowledge_hnsw_index`**。文中「尚未实施」「单组织」「不扩为多租户」「HEAD=0021」等均为规划期陈述，已被上述实现取代；`0022_federated_identity` 亦为规划期假设，实际 `0022` 是 `0022_accounts_membership`，**SSO / 联邦身份未实现**。实际以代码与 `alembic heads` 为准。计费仍为 `fake` provider（真实支付未接），邮件默认 `LOG`（log-only）。

> 状态：实施计划，尚未实施业务代码。基线为 main/e7cc4b2393719b710e2da7cde968d4e63b239d5c；方案以当前代码与迁移为准，目标文件、表、路由均标为“待新增”。
> 自我拷问方式：本会话没有可用的 grill-me 技能，按任务要求逐项区分代码事实、工程决策和 owner 决策，并在文末记录证据与替代方案。

## 0. 范围与代码复核结论

二期按 12 个工作流交付，不重做一期多模型、Agent/对话、知识索引代际、MCP/Skills、问数、API Key 与基础 RBAC。扩展现有 Agent、Run、Job、Credential、OSS 和 DataSource 域；所有路径标为目标的模块或页面均需新建。

| 图二范围 | 工作流 |
|---|---|
| A 应用与智能体 | WS1 应用广场与提示词资产；WS3 工作流与 Agentic 编排；WS9 智能问数增强；WS7 会话工作空间与产物 |
| B 知识与数据 | WS5 知识解析与检索增强；WS6 长期记忆与摘要；WS9 数据源/语义层 |
| C 内容与扩展 | WS4 图像、OCR、视频与文本创作；WS2 A2A、OpenAPI、定制工具；WS1 提示词资产 |
| D 平台与治理 | WS8 模型、成本与内容安全；WS10 部门、数据范围与身份；WS11 页面；WS12 联调、品牌、培训与维护 |

### 0.1 已核实的修正

1. 市场页 views/market/index.vue:45-68 调用 agentApi.list()；该客户端在 api/aigc/agent.ts:29 指向 /v1/aigc/agents，再由前端 /api baseURL 形成 /api/v1/aigc/agents。页面本地过滤 PUBLISHED。后端另有 /api/v1/market/agents（backend/app/agents/market.py:25,132-136），但当前市场页没有使用专用市场 API。改造时新增专用市场 API 客户端，避免把管理列表误当市场契约。
2. /v1/image/generate 与 /v1/image/recognition 是前端 requestClient 的相对路径（frontend/apps/langchat/src/api/aigc/image.ts:39-44）；开发/生产配置 VITE_GLOB_API_URL=/api（frontend/apps/langchat/.env.development:7、.env.production:4），因此实际请求路径为 /api/v1/image/generate 与 /api/v1/image/recognition。后端应挂载这两个实际 HTTP 路径，前端相对路径保持不变；禁止 OpenAI 风格复数路径 /v1/images/generations。
3. 图像/OCR 页源码存在，但按 docs/01-design-decisions.md:55、docs/02-extension-boundaries.md:24、docs/04-frontend-contracts.md:100 的一期边界，一期未暴露、未交付；二期复用现有源码并首次接入页面/菜单和后端。OCR 页发送 image data URL（views/studio/ocr/index.vue:38-51,72-76），不是服务端可访问的浏览器临时 URL。后端需解码并限制大小，不应抓取任意 URL。
4. 索引代际按文档创建：enqueue_index 接受一个 document_id、创建该文档的新代际并 fence 同文档仍在 building 的代际（backend/app/knowledge/indexing.py:76-150）。二期只补解析/embedding 变更检测与自动调度，完成解析后调用原函数；不改代际激活、退役和 fence 算法。
5. ToolDefinition 仅含 schema 与 executor（backend/app/tools/types.py:37-40），没有主体/权限上下文；工具注册器做 JSON Schema、超时、结果截断（backend/app/tools/registry.py:22-74），但不能据此声称新连接器已具备完整授权。二期须补带 Principal 的执行上下文、资源校验、出站策略和审计。
6. 迁移 HEAD 是 0011。现有 Job 有租约与围栏，但部署默认 celery_enabled=False、jobs_inline_worker=True；当前 JobDispatcher 只执行索引任务，并为每个 job_id 分别 create_task，代码没有并发上限（backend/app/settings.py:37-47、backend/app/jobs/dispatch.py:30-54）。dispatch.py 模块注释声称并发为 1，与实现不符；本计划按实际代码行为处理，二期必须增加受配置控制的队列/worker 并发边界。
7. users.dept_id 已存在（backend/app/auth/entities.py:30-42），但没有部门表、部门树或多部门成员；二期不得再加同义用户列，需把旧值迁入部门成员关系。
8. frontend/apps/langchat/src/api/aigc/chat.ts 是聊天 API 和事件解析文件；底稿写的 src/api/chat.ts 与当前目录不符。新事件应扩展这个已存在的文件。
9. backend/app/workflows/、a2a/、workspace/、memory/、prompts/、sandbox/、media/ 和独立 semantic/ 目录当前均不存在；analysis/ 域存在但 analysis/semantic.py 不存在。前端视频页面目录也不存在。以下均以待新建目标处理。
10. 内容安全草案中的 REWRITE 动作没有对应的返回内容/二次审核契约；首版只支持 BLOCK/FLAG。若要 REWRITE，必须另行实现可验证的变换结果与复检，不能用“策略命中”冒充已完成改写。

## 1. 全局工程约束

### 1.1 代码结构与依赖

- 后端当前为 Python 3.12、uv、FastAPI、Pydantic v2、SQLAlchemy async、Alembic；版本约束以 backend/pyproject.toml:1-24 和 uv.lock 为准，不从旧文档抄过时版本。新增依赖先证明对应能力确实使用；更新 uv.lock。
- 后端域遵循 backend/app/<domain>/{entities,schemas,service,router}.py，复杂域按已有 runtime/、knowledge/ 拆分；ORM 表由 Identity、Audit mixin 起步（backend/app/auth/entities.py:14-22）。AI 域表以 aigc_ 开头。
- 配置放 backend/app/settings.py，使用 LANGCHAT_ 前缀和 SecretStr（backend/app/settings.py:8-20）；凭据统一通过 CredentialService，连接器表只存 credential ID（backend/app/auth/credentials.py:17-31,52-76）。
- 不新增通用微服务、插件市场框架或空适配层。新抽象必须被至少一个具体业务端点/执行器实际调用。

### 1.2 API、认证与流式协议

- 平台内部 FastAPI 路径以 /api/v1/... 为准；前端 requestClient 配置 baseURL /api，请求模块传 /v1/... 相对路径（frontend/apps/langchat/src/api/request.ts:21,142 及环境文件）。除专门标出的媒体路径外，新平台端点遵循此约定。
- 平台响应使用 {code,message,data,requestId}；成功 code 为 SUCCESS，DTO 走 PlatformDTO/camelCase/字符串 ID/毫秒时间；集合返回数组，除非既有端点已经定义分页（backend/app/api/errors.py:19-25,47-57）。前端拦截器解 envelope，页面拿到 data。
- 平台会话头是 Authorization: <opaque-session-token>，不加 Bearer；只有外部 /v1/chat/completions OpenAI 兼容入口使用 Bearer API Key，不能混用（frontend/apps/langchat/src/api/request.ts:22,25-54、backend/app/api/openai.py:157-160）。
- Run 内部事件必须使用 RunEvent，再由 platform_sse/chunk_for_event 适配；线格式为 data: <JSON>\n\n、[DONE] 和 SSE comment heartbeat（backend/app/api/sse.py:22-54,93）。持久化事件需版本化，不能让页面各自解析另一套流。
- 新资源必须注册资源类型并把权限谓词放入 SQL 查询；未知资源、未知 action、无 user_id 或空 API Key grants 都拒绝（backend/app/auth/policy.py:20-53,56-72）。不能在列表取回之后逐行过滤。

### 1.3 数据库、任务与 Run

- 当前 Alembic 版本为 0001–0011；二期从 0012 连续单链迁移。新 ORM entities 要加入 backend/migrations/env.py:17-27 的注册导入；迁移文件显式 DDL，禁止应用启动时 metadata.create_all。SQLite 改列用 op.batch_alter_table，同步维护 backend/tests/integration/test_migrations.py（backend/migrations/env.py:36-40、test_migrations.py:115-159）。
- ORM/迁移模型保持一致；每迁移检查空库 upgrade、已有数据升级、离线 SQL、可逆 DDL downgrade。含用户数据的 downgrade 不得承诺无损：通过备份恢复/前向修复处理不可逆数据变更。
- 复用 aigc_job 的 at-least-once、租约、attempt token、重试与 reconciler；handler 必须幂等并检查当前 attempt token。新增 `backend/app/jobs/registry.py`（目标文件，待新增）：`register(kind: str, handler: JobHandler)` 映射 kind 到 `async handle(JobContext(job_id,organization_id,payload,attempt_token,deadline), database)->JobResult`；registry 初始化时重复 kind 立即启动失败，`schedule(job_ids)` 按 DB 中 Job.kind 派发到确切 handler。payload 带 schemaVersion 且先过该 kind schema；handler 只有持有当前 attempt token 才能写 progress/result。未知 kind 转终态 FAILED、error_code=`JOB_KIND_UNSUPPORTED`、不重试并写 security_event/metric，绝不 silent no-op 或按 index handler 猜测。
- 当前已注册 kind 仅 `knowledge.index`（backend/app/knowledge/indexing.py:42）；二期计划注册完整集合：`run.execute`（WS3）、`knowledge.index`（既有）、`knowledge.reparse`（WS5）、`memory.extract`/`memory.embed`/`memory.cleanup`（WS6）、`sandbox.exec`（WS7）、`media.generate`（WS4）、`governance.cost_alert.evaluate`/`governance.retention.cleanup`（WS8）。M1–M8 未列出的 kind 不是可接受输入，新增 kind 必须先有 payload schema、owner scope resolver、幂等键策略、失败分类和验收用例。
- 现有 JobDispatcher 对每个 id 直接 asyncio.create_task，没有并发上限（jobs/dispatch.py:30-54），尽管模块注释写了 concurrency one。二期通过 `LANGCHAT_JOB_INLINE_CONCURRENCY` semaphore 限定轻量开发模式的 inline 并发；生产长任务推荐独立 worker profile，API 只提交任务。是否启用独立 worker 进入 owner 决策；未决时不把当前 inline dispatcher 用于 sandbox/media/reparse，只允许运行期短 Job，并将重任务保持 QUEUED/显式未启用。
- 长 Run 目前由请求进程创建 asyncio task，Graph 每次 build 使用 InMemorySaver，RunEventRow 在终结阶段写入；这些是进程内短运行模式，不满足重启后恢复（backend/app/runtime/service.py:319-369,467-480、backend/app/runtime/graph.py:14,210-218）。WS3 要在保留现有 SSE 接口的同时引入 durable job、持久化 checkpoint 与可回放事件。
- Redis/Celery 包虽在依赖中，但线上 compose 默认服务是单 API worker，Celery 开关默认关闭（backend/pyproject.toml:5-23、compose.yaml:4,30-72,109-128、settings.py:46-47）。部署是否改成 worker 服务需在容量/成本决策中明确；不能靠同步阻塞或进程内回调掩盖长任务失败。

### 1.4 安全边界

- D“安全策略”分三层，不能用内容审核代替访问控制或沙箱：
  1. 数据与身份安全：租户/部门/资源谓词、凭据加密、字段权限、审计、留存与擦除（WS8、WS9、WS10）。
  2. 模型输入输出安全：输入/输出/检索内容/工具参数的策略判定与注入防护（WS8）。检索片段和远端工具结果永远视为不可信数据，不得覆盖 system policy；模型给出的工具参数仍做 schema 与资源授权。
  3. 执行沙箱安全：代码、文件、进程、网络、资源和容器逃逸隔离（WS7）。内容审核不能作为允许执行代码或出站网络的依据。
- 默认不记录完整 prompt、凭据、查询结果或媒体原文；安全与内容审计记录 actor、run/request、策略版本、动作、类别、哈希或脱敏摘要。Settings 默认保留：memory 180 天（自动抽取默认关闭）；workspace/media/OSS artifacts 90 天；terminal run_event 90 天；terminal checkpoint 7 天；model_call 与 security_event 365 天；backup 30 天。未配置时使用这些默认值；周期 `governance.retention.cleanup` 先逻辑 tombstone、立即停止访问，再清理数据库/向量/OSS/cache；备份副本在 backup retention 到期轮转删除，不能承诺备份上的即时物理擦除。保留期内 security_event 只追加，清理 job 到期后才删。

## 2. 工作流实施方案

## WS1 应用广场、三类应用与提示词资产

### 目标
扩展同一 Agent 目录为 CHAT、WORKFLOW、AGENTIC 三类应用；按分类发现、创建、复用提示词模板和上架。可见性与市场上架保持独立。

### 一期接入点
- backend/app/agents/entities.py:10-34,65-81：单一 Agent 与只追加 revision 快照。
- backend/app/agents/service.py:30-34,163-190,269-283：已有 DRAFT/ENABLED/PUBLISHED/DISABLED 和 PRIVATE/ORG 两轴。
- backend/app/agents/market.py:25,77-86,132-136：专用市场 API 仅筛 PUBLISHED 并按资源谓词收窄。
- frontend/apps/langchat/src/views/market/index.vue:45-84,183-218 与 src/api/aigc/agent.ts:8-29：目前取 Agent 管理列表、前端筛 PUBLISHED、没有三类 tab 或按类型创建入口。

### 新增内容与目标目录
- 修改 Agent API/DTO/entity/service，在 Agent 与每个 revision snapshot 中保存 appType 和 workflowRevisionId。
- 新增 backend/app/prompts/（目标目录，待创建）：模板实体、schema、service、router。前端新建 frontend/apps/langchat/src/api/aigc/prompt.ts 与 views/prompts/index.vue（待新增）。
- 改造现有 views/market/index.vue：CHAT/WORKFLOW/AGENTIC tabs、类型筛选、创建按钮、上架卡片与空态；增加“从模板创建”入口。
- 一期 M1 仅允许创建 CHAT；WORKFLOW/AGENTIC 类型在 schema 中可表达，但 POST 创建、模板实例化、发布和市场上架一律要求 WS3 的已发布 workflow revision，WS3 M2 完成前返回 `WORKFLOW_REVISION_REQUIRED`，不得创建空壳应用。

### 数据模型与迁移
- 0013 aigc_agent.app_type，数据库约束只允许 CHAT/WORKFLOW/AGENTIC；历史行回填 CHAT。新 revision definition 写入 appType、workflowRevisionId、模板 ID/版本和实际提示词内容快照。`Agent.app_type` 是当前版本的查询投影，运行/发布的真源是指定 `AgentRevision.definition.appType`；编辑 appType 必须追加 revision 并同步更新投影，不能原地改历史 revision。
- 历史 Agent revision 缺少 appType 时只按 CHAT 解释；migration 不改写 append-only revision 内容。若历史 Agent 行字段空值，0013 回填 CHAT；API DTO 对旧 revision 也返回 CHAT。
- 0013 新增 aigc_prompt_template：id/org/owner/name/category/visibility/status/current_revision_id/audit；aigc_prompt_template_revision：id/template_id/revision_no/schema_version/content/variables_json/creator/time，唯一约束 template_id+revision_no，只追加版本。
- `aigc_prompt_template_revision.variables_json` 为数组，每项 `{name,type,required,default?,enum?}`；name 匹配 `^[A-Za-z][A-Za-z0-9_]{0,63}$`，type 仅 STRING/INTEGER/NUMBER/BOOLEAN/ENUM，ENUM 必须给非空 enum；required=true 时不可给 null 默认值，默认值必须符合 type。插值语法只接受 `{{variableName}}`，变量名必须在 schema 中且出现于 content；不支持表达式、循环、include、过滤器或任意模板执行。实例化时拒绝缺少必填值、未知输入、类型不符；只对纯文本做一次替换，不递归展开插值结果。
- owner-scoped `aigc_prompt_template` 增 `department_id`；revision 是其子资源，沿用父模板的 org/owner/department 授权谓词。
- 保持 PRIVATE/ORG 可见性和 DRAFT/ENABLED/PUBLISHED/DISABLED 状态两轴；只有明确 PUBLISHED 且可见的应用进入市场。

### 接口契约
| 方法与路径 | 入参 | 成功 data |
|---|---|---|
| GET /api/v1/market/agents?appType=CHAT | 可选 appType；省略时三类 | AgentDTO 数组，新增 appType |
| POST/GET/PUT/DELETE /api/v1/aigc/prompts | name/category/visibility/content/variables；更新创建新版本 | 模板 DTO / 数组 / true |
| GET /api/v1/aigc/prompts/{id}/revisions | id | revision 数组 |
| POST /api/v1/aigc/agents | 在现有 AgentInput 加 appType、workflowRevisionId、templateRevisionId | 保持既有 true；后续 GET 可见；M1 仅 CHAT 可创建 |
| PUT /api/v1/aigc/agents/{id} | 现有 AgentInput，status=`PUBLISHED` 上架、`DRAFT` 下架；owner only | true；服务追加 AgentRevision，不能直接改旧 revision |
| POST /api/v1/aigc/prompts/{id}/instantiate | 可选变量值、名称、appType | 创建应用 DTO；值经模板变量 schema 校验 |

平台端点使用统一 envelope。前端新增 market API 调用专用市场路由；不再请求通用 Agent 管理列表充当 market。

### 关键设计决策
- 推荐：复用 Agent 表并加判别列。它复用身份、市场、API Key、运行和资源授权；alternative 是三类应用分表，会复制列表/权限/市场统计与迁移逻辑。
- 推荐：市场 API 带 appType 查询，返回兼容数组。页面 tab 按需请求/过滤；alternative 是新增三套市场路由，会让客户端重复契约。
- 推荐：提示词模板只作为可复用资产，创建/发布时把内容和版本冻结进 AgentRevision。上游模板修改不改运行提示；alternative 是运行时动态引用模板，会让旧 revision 的行为随模板更新漂移。
- 推荐：status 与 visibility 独立，延续现状；alternative 单一状态会把组织共享误作市场上架。

### 失败语义
非法 appType/变量拒绝；模板/Agent 无权限返回 403 或统一隐藏式 404；未知 workflow revision 拒绝创建。M1 对 WORKFLOW/AGENTIC 创建与发布返回 `WORKFLOW_REVISION_REQUIRED`，不生成空壳；market 只返回可见 PUBLISHED 资源。模板不可用不回退到默认系统提示词。

### 依赖
M1 仅依赖 WS10 权限底座；CHAT 与提示词模板在 M1 独立上线，WORKFLOW/AGENTIC 按明确规则等 WS3 的已发布 revision（M2）后解锁；WS11 前端持续接入。

### 验收标准
- CHAT 历史 Agent 回填且行为不变；缺 appType 的旧 revision 被解释为 CHAT 且未被改写；新类型 revision 可还原原始提示词与类型。M1 对未有 workflow revision 的 WORKFLOW/AGENTIC 创建与发布返回明确错误，M2 后可用已发布 revision 创建。
- 市场三个 tab 只出现授权可见的 PUBLISHED 项；DRAFT、PRIVATE、跨组织对象不可枚举。
- 模板变量缺失、额外变量、类型不符、非法插值语法、模板越权用例均拒绝；改模板不改变历史 revision。
- owner 通过现有 PUT status=PUBLISHED 发布、status=DRAFT 下架；市场即时显隐，非 owner 的状态变更拒绝；发布/下架均追加 revision，验证历史 revision 不变。
- 前端提供三类按类型创建入口（M1 CHAT 可创建，其他类型在 M2 后启用）、模板实例化路径和 owner 发布/下架动作；空市场可按当前 tab 创建。

## WS2 扩展：A2A、HTTP/OpenAPI、定制技能与工具

### 目标
复用 ToolRegistry/RunEvent 边界，引入受控 A2A、HTTP/OpenAPI 与用户自定义 HTTP 工具。WS2 是模型调用动作工具；它不承担 WS9 的受限数据查询。

### 一期接入点
- backend/app/tools/types.py:16-40、registry.py:22-95：ToolCall、ToolResult、ToolDefinition、JSON Schema、超时、结果截断、冲突后缀。
- backend/app/tools/mcp.py:121-248：MCP 每 run session 与远端失败处理；runtime/service.py:325-340 每 run 打开/关闭。
- backend/app/runtime/graph.py:166-205：调用前后事件；工具失败成为模型可见的失败消息，不直接终止全 run。
- backend/app/auth/credentials.py:17-76：组织隔离、Fernet、key version 和留空保留凭据值。
- A2A 模块和 OpenAPI/custom connector 均不存在。

### 新增内容与目标目录
- 新增 backend/app/a2a/（目标目录，待创建）：Agent Card parser、A2A v1.0 HTTP+JSON client、协议错误映射。
- 在现有 backend/app/tools/ 待新增 HTTP/OpenAPI 适配器、执行上下文、凭据解析和 SSRF guard；在 backend/app/skills/ 扩展版本化 action 定义，执行时仍生成 ToolDefinition。
- MCP 服务配置/CRUD 是一期已存在的 `aigc_mcp` 与 `/api/v1/aigc/mcp`，二期不重写其后端和表；WS11 增 connector center 的 MCP 服务列表/创建/编辑/删除、连通性状态和引用 Agent 的配置入口，复用现有 `aigc:mcp:list` 写权限。MCP 每 run 会话和调用复用现有 `McpManager`；A2A/OpenAPI/custom action 是本期新增。
- connector base_url 与 OpenAPI spec 必须由用户显式登记；存规范快照，运行时不信任远端临时变更的 schema。
- 远端动作默认禁用副作用 operation；启用写入操作须单独权限、审批属性和审计，不能只凭“已安装 connector”自动授权。
- A2A 只实现 pinned HTTP+JSON binding 和必要的 card/message/task 操作，不宣称支持所有 transports/extensions。A2A v1.0 协议说明 Agent Card、版本头、HTTP task 路径，需按其当前 schema 解析（[官方 specification](https://a2a-protocol.org/latest/specification/)）。

### 数据模型与迁移
- 0015 aigc_openapi_connector：org/owner/department_id/name/base_url/spec_json/spec_hash/credential_id/timeout/enabled/status/audit。operation allowlist 改为 `aigc_openapi_operation` 子表：connector_id/operation_key/operation_id/http_method/path/tool_name/schema_hash/enabled/side_effect_class(READ|WRITE)/approval_required；每项单独确认和授权，不能只在 connector 级设置审批。
- 0015 aigc_custom_tool：org/owner/department_id/name/description/http_method/url_template/parameters_json/header_credential_refs_json/timeout/approval_required/enabled/audit。`header_credential_refs_json` 精确定义为 `{headerName: credentialId}` 映射；headerName 只允许经 allowlist 校验的非 hop-by-hop 字段，credentialId 由 CredentialService 按 `connector:{id}` purpose 解析；数据库、DTO、事件均不保存/返回 header 值或明文 token。
- 0015 aigc_a2a_peer：org/owner/department_id/name/card_url/card_hash/protocol_version/interface_url/credential_id/allowed_skills_json/timeout/enabled/status/audit。
- 0015 给现有 `aigc_skill_version` 增加 nullable `actions_json`（旧版本按 `[]` 解释）；动作只允许 `{name,description,inputSchema,toolRef,approvalRequired}`，`toolRef` 必须指向同一组织且已授权的注册工具，不执行包内任意 Python/JS。SkillVersion 不可变：编辑 action 通过新建 SkillVersion 追加快照，不更新旧行。
- 每个 owner-scoped connector/peer/custom_tool 表有 department_id；OpenAPI operation 与 SkillVersion action 是父资源子行，授权继承父 connector/skill。
- 工具名稳定算法：canonical key=`UPPER(method) + " " + normalizedPath + "#" + operationId-or-empty`；slug 取 operationId（缺省取 method+path），非 `[A-Za-z0-9_]` 替换为 `_`，连字符折叠，首字符不合法则加 `op_`；name=`conn__{截断slug}__{sha256(canonicalKey)前10位}`，总长限制 64。slug 截断后保留完整 hash；唯一冲突时拒绝导入并要求显式改名，不随机追加后缀。
- connector discovery 或 OpenAPI schema 更新先显示 diff 并由用户确认新的 allowlist；不得自动扩大 operation 权限。
- Credential purpose 按 connector ID 绑定；删除 connector 时吊销/清理对应 credential。

### 接口契约
| 方法与路径 | 请求 | 成功 data |
|---|---|---|
| GET/POST /api/v1/aigc/connectors/openapi | baseUrl/spec、认证引用、operation allowlist | connector DTO / 数组 |
| POST /api/v1/aigc/connectors/openapi/{id}/discover | 无；只读取已配置 URL | operation schema 列表 |
| POST /api/v1/aigc/connectors/openapi/{id}/test | 可选 operationId | 可达性与安全摘要，不返回密钥 |
| PUT /api/v1/aigc/connectors/openapi/{id}/operations/{operationKey} | enabled/approvalRequired/sideEffectClass；单 operation 审批 | operation DTO |
| GET/POST/PUT/DELETE /api/v1/aigc/custom-tools | method/url/parameters/credential refs/approvalRequired | DTO / 数组 / true |
| GET/POST/DELETE /api/v1/aigc/a2a/peers | cardUrl、认证引用、允许 skill | peer DTO / 数组 / true |
| POST /api/v1/aigc/a2a/peers/{id}/discover | 无 | Agent Card 摘要与 tool schema |
| POST /api/v1/aigc/skills/{id}/versions | action definitions + existing skill-version content metadata | 新 append-only SkillVersion DTO |
| GET /api/v1/aigc/skills/{id}/versions/{versionNo}/actions | versionNo | actions 数组 |
| GET/POST/PUT/DELETE /api/v1/aigc/mcp | 现有 McpInput | 现有 DTO/数组/true；WS11 只接入此既有 API |

运行期所有 connector 都经 ToolExecutionContext（runId、Principal、工具 ID、审批状态、超时与 requestId）；每次调用重新校验资源授权。A2A HTTP 请求带 A2A-Version: 1.0，对非终态任务在预算内轮询；超时返回明确失败，不报告成功。默认不实现 push webhook。

### 关键设计决策
- 推荐：独立 a2a 域输出 ToolDefinition；alternative 放入 tools/a2a.py，文件少但会混淆协议解析、配置和执行生命周期。
- 推荐：按 operation 生成 schema、仅暴露显式 allowlist；alternative 是整份 OpenAPI 全开放，易暴露管理/写操作。
- 推荐：CredentialService 存密钥引用；alternative connector 内联加密字段，会绕开统一 key rotation 和凭据删除语义。
- 推荐：统一工具调用上下文。当前 ToolDefinition 没 Principal；若只让路由鉴权，运行内工具执行可能绕过当前资源授权。alternative 是每个 connector 自己注入身份检查，遗漏概率高、审计不一致。
- 推荐：远端单工具失败转 failed ToolResult 并继续对话，配置初始化失败记录 connector 失败；alternative 整个 Run 失败，降低可用性但适用于明确声明的 required tool。required 工具必须在 workflow 发布校验中标出。

### 失败语义
无效 schema、未授权 operation、DNS/IP 命中私网或回环地址、redirect 超出白名单、无凭据、TLS 失败均拒绝调用；不自动重定向、不退化到任意 URL。未显式启用的 operation、未审批的副作用 operation 在执行前拒绝；Skill action 引用已删除/失权工具时拒绝而不跳过。单个 optional tool 超时记录脱敏 tool.executed failed 事件；required tool 不可用则运行失败。输出 body 限长，异常不得回显 credential。

### 依赖
连接器管理/schema discovery 不依赖 WS3/WS8；工具实际运行接入需 M2 的 ToolExecutionContext/RunEvent，策略审计在 M5 接 WS8。WS10 权限和出口 allowlist 始终前置；业务数据只读接入归 WS9。

### 验收标准
- OpenAPI 仅注册允许 operation，重复工具通过稳定命名解决；schema 参数错误在网络请求前拒绝。
- 覆盖 SSRF 私网/重定向/DNS 重绑、防止凭据泄露、TLS 错误、超时、大响应和重复调用。
- operation 级 approvalRequired 写入及变更均能独立审计；WRITE operation 未获该 operation 的显式审批时不出网。
- action 编辑会产生新 SkillVersion；旧 revision/action snapshot 保持不变，错误 toolRef、越权工具和 schema 无效均在保存/发布前拒绝。
- 两次相同 OpenAPI discovery 得到相同 tool name；operationId 缺失、超长和哈希冲突均有确定行为。
- A2A Agent Card 无效/版本不支持/鉴权失败/任务未终态都有确定失败，不出现空成功结果。
- 每次工具调用含调用 ID、principal、tool ID 与 before/executed 事件；资源被撤销后下一次调用立即拒绝。

## WS3 工作流定义、Agentic、多 Agent 与持久恢复

### 目标
提供可版本化 DAG、发布前结构校验、可执行图、受预算约束的 Agentic loop、多 Agent 委派、人工中断/恢复和可靠 SSE 回放。

### 一期接入点
- backend/app/runtime/graph.py:14-16,80-218：retrieve→model→tool 单图，当前 InMemorySaver。
- backend/app/runtime/service.py:134-157,319-369,467-480：准入、请求进程内执行、终态写入、终结时落 RunEventRow。
- backend/app/runtime/entities.py:75-131：Run/RunEventRow；backend/app/jobs/entities.py:10-33：有租约的 Job。
- Agent revision 位于 backend/app/agents/entities.py:65-81；当前 backend/app/main.py:61-88 启停任务和打断 stale runs。

### 新增内容与目标目录
- 新增 backend/app/workflows/（目标目录，待创建）：entities/schemas/纯函数 validator/service/router/compiler。
- 工作流 JSON schema v1：顶层 `{schemaVersion:1,variables,nodes,edges}`；node 为 `{id,type,label?,config}`，edge 为 `{id,from:{nodeId,port},to:{nodeId,port}}`。首版节点字段固定如下：start `{}`；end `{inputBinding}`；model `{routeScene,prompt,inputBindings,outputSchema?}`；retrieve `{knowledgeIds,queryBinding,topK,retrievalProfile?}`；tool `{toolId,inputBindings,required,approvalRequired}`；condition `{expression}`；subAgent `{agentRevisionId,inputBindings,maxSteps}`；approval `{title,instructions,inputSchema,timeoutSeconds}`。所有 ID 在单 workflow 内唯一，未知字段拒绝；node/edge 数、最大深度和总步数设 Settings 硬上限。
- 端口类型 v1 固定为 STRING、INTEGER、NUMBER、BOOLEAN、OBJECT、ARRAY、FILE_REF、NULL。start 的 `main` 输出 OBJECT(variables)；model `result` 输出声明 outputSchema 的 OBJECT 或未声明时 STRING；retrieve `hits` 输出 ARRAY(OBJECT)；tool `result` 输出声明 schema 的 OBJECT；condition 输入任意已绑定值并输出 `true`/`false` 两个 BOOLEAN 控制端口；subAgent `result` 输出 OBJECT；approval `approved` 输出其 inputSchema OBJECT、`rejected` 输出 BOOLEAN；end 只接受任意单值。edge 端口必须存在、数据类型必须相同或符合唯一允许的 INTEGER→NUMBER widening；不隐式字符串化，不允许 OBJECT/ARRAY→scalar。
- expression 文法只允许 `and:[expr,...]`、`or:[expr,...]`、`not:expr` 和 leaf `{path,op,value?}`；op 白名单为 `eq,ne,gt,gte,lt,lte,in,not_in,contains,is_null`。path 只能引用当前 run 的变量或上游节点输出；比较类型相同，gt/gte/lt/lte 仅 INTEGER/NUMBER/STRING(字典序禁用，仅数字/日期时间)；contains 仅 ARRAY/STRING，in/not_in 只接受同类型常量数组，is_null 不得带 value；禁止函数、属性访问、正则、SQL/Python、任意网络引用、隐式类型转换。表达式深度≤8、每节点操作数≤32，超限校验失败。
- 人工审批 resume payload 固定为 `{approvalId,idempotencyKey,decision:"APPROVE"|"REJECT",values:{...}}`；APPROVE 的 values 必须匹配 approval.inputSchema，REJECT 必须为空。approval.required 事件含 `{schemaVersion:1,runId,seq,nodeId,approvalId,title,inputSchema,deadlineAt}`，不得包含工具凭据或其他 node state。
- 事件 payload 使用共同 envelope `{schemaVersion:1,runId,seq,eventId,createdAt,type,data}`，seq 在 run 内严格递增且唯一。首版 data schema：`workflow.node.started/completed={nodeId,nodeType,attempt}`；`approval.required={nodeId,approvalId,title,inputSchema,deadlineAt}`；`run.interrupted={nodeId,approvalId,checkpointId}`；`run.resumed={nodeId,approvalId}`；`run.completed={resultSummary?}`；`run.failed={errorCode}`；`artifact.created={workspaceId,fileId,name,mimeType,size}`。不允许向事件写 prompt 全文、secret、SQL bind literals 或原始 tool response。
- 发布校验：无环；单一入口/至少一个出口；边两端/端口存在；类型可传递；引用模型/知识/工具经授权且可达；节点数/边数/loop 上限由 Settings 定义；错误返回 JSON path+code+message。
- Agentic loop 与多 Agent 均走 RunService、同一 Principal、预算和事件通道。子 Agent 有 parent_run_id；子调用不能拓宽知识库/文件/工具 grants。
- 长 Run 转为 Job kind=run.execute；API 端通过 DB 事件订阅/回放 SSE；checkpoint 记录图状态。Tool side effect 完成后采用幂等键，避免恢复时重复执行。
- Postgres checkpoint 使用 LangGraph 官方 langgraph-checkpoint-postgres saver，不自造序列化格式；作为新依赖加入 uv lock。0014 的 Alembic 显式迁移跟随锁定 saver 版本的 DDL，应用不在启动时调用建表 setup。检查点反序列化仅允许显式安全类型；设置保留期与清理任务。其生产持久化能力及安装方式见[官方仓库说明](https://github.com/langchain-ai/langgraph/tree/main/libs/checkpoint-postgres)。

### 数据模型与迁移
- 0014 aigc_workflow：org/owner/department_id/name/description/status/visibility/current_revision_id/audit。
- 0014 aigc_workflow_revision：workflow_id/revision_no/schema_version/definition_json/creator/time，唯一 workflow_id+revision_no、不可变。
- 0014 新增 `aigc_workflow_template`（org/department_id/name/category/visibility/status/current_revision_id/audit）及 `aigc_workflow_template_revision`（template_id/revision_no/schema_version/definition_json/creator/create_time；唯一 template_id+revision_no，只追加）；template definition 必须通过同一 validator。
- 0014 扩展 aigc_run：department_id、workflow_revision_id nullable、parent_run_id nullable、checkpoint_thread_id、resume_state；为历史行保持 nullable。
- 0014 aigc_run_checkpoint_ref：run_id 唯一、checkpoint_id、namespace、schema_version、updated_at。RunService 在每次 saver checkpoint commit 成功后写/更新该引用；恢复 endpoint 先读此行校验 schema/thread，再用 PostgresSaver 读取状态；GET run DTO 仅读取引用显示 checkpoint metadata。引用缺失时禁止 resume，不重建空状态。
- 0014 aigc_run_event 的事件仍 append-only，run+seq 唯一。RunService 改为流式持久化/有界批量 flush 后才允许向 SSE 回放，终态继续使用现有条件 UPDATE。

### 接口契约
| 方法与路径 | 请求 | 成功 data |
|---|---|---|
| GET/POST /api/v1/aigc/workflows | name/description/definition/visibility | DTO / 数组 |
| GET/PUT/DELETE /api/v1/aigc/workflows/{id} | PUT 保存新 revision | DTO / true |
| POST /api/v1/aigc/workflows/{id}/validate | revision 或草稿 definition | {valid, errors:[{path,code,message}]} |
| POST /api/v1/aigc/workflows/{id}/publish | revisionId | {status,revisionId} |
| GET/POST /api/v1/aigc/workflow-templates | filters / name/category/definition | DTO / 数组 |
| POST /api/v1/aigc/workflows/from-template | templateRevisionId/name/variables | 新 workflow + revision DTO |
| POST /api/v1/aigc/workflows/{id}/test-runs | variables、conversationId? | 标准 Run DTO/SSE |
| GET /api/v1/aigc/runs/{id} | runId | status、step、error、checkpoint time |
| GET /api/v1/aigc/runs/{id}/events?afterSeq=0&limit=100 | afterSeq exclusive (>=0), limit 1..500 | `{items:[event envelope...],nextAfterSeq,hasMore,terminal,status}` |
| POST /api/v1/aigc/runs/{id}/resume | resumeValues | Run DTO/SSE |
| POST /api/v1/aigc/runs/{id}/cancel | 无 | true |

事件读取仅允许 run owner 或资源谓词授权的组织范围主体；先检查 run 本身，再按 seq > afterSeq 升序读，游标 exclusive。返回结果稳定分页，`nextAfterSeq` 是本页最后 seq（空页原值）；终态 run 仍可在保留期内回放。超出保留期返回 `RUN_EVENTS_EXPIRED` 和最早可用 seq；未知或无权 run 使用同一隐藏式 404。现有 `/api/v1/aigc/message-events` 不承担 runId/seq 回放。

聊天入口维持现有 `/api/v1/chat/completions`，AgentRevision 的 appType 决定执行器。事件新增 workflow.node.started/completed、approval.required、run.interrupted，经统一 SSE adapter；新类型使用 schemaVersion=1，不改变既有事件 schema 含义。

### 关键设计决策
- 推荐：revision 存不可变 JSON DAG；alternative 节点/边关系表利于局部查询，却增加 schema/编辑事务和版本一致性复杂度，执行时仍需组图。
- 推荐：保存/发布前纯函数校验；alternative 运行时校验会让用户先发布后收到执行期坏图错误。
- 推荐：官方 PostgresSaver + Alembic 管理其 pinned DDL；alternative 自写 checkpoint serializer 需承担 LangGraph 格式兼容、恢复和安全反序列化。前者引入依赖并要求升级时检查包 migration；由于主库是 PostgreSQL，它比仅 InMemorySaver 更符合 durable-run 目标。
- 推荐：层级委派、共享预算、子 Run 独立事件但可关联 parent；alternative 平级事件总线难以表达权限、取消传播和成本归属。
- 推荐：checkpoint 保存节点状态，但已完成外部副作用以幂等键去重；checkpoint 本身不能让外部 HTTP/MCP 操作自动变成 exactly-once。

### 失败语义
发布拒绝任意代码节点、环、坏引用和无权限资源。生产 saver/DB 不可用则拒绝启动 durable run，不回退 InMemorySaver。预算/步数/时限到达时触发一个终态，不继续调用模型。恢复前校验 owner、run status 和 checkpoint schema；旧 schema 无转换器则终止为明确错误，不猜测恢复。

### 依赖
基础 workflow 只依赖 M1 的身份/资源谓词与 RunService，不依赖 WS2/WS8/WS7 才能创建或执行 start→model→retrieve→condition→end 图。connector/tool 节点在 WS2 注册后才启用，配额通过 WS8 提供的 admission hook 接入，workspace/artifact 节点在 WS7 后启用；这些均为可选扩展依赖，不得阻塞基础工作流。WS1 在 M2 前拒绝 WORKFLOW/AGENTIC 创建，WS11 编辑器依赖本 WS schema/validate API。

### 验收标准
- 环、缺端口、未知节点、类型冲突、越权工具/知识引用被 validator 定位到 JSON path。
- workflow revision 发布后不能被修改；运行记录固定 revision。
- 人工中断后 API worker 重启再恢复，事件 seq 连续且副作用不重复。
- `GET /runs/{id}/events` 覆盖 afterSeq 边界、空页、分页、权限、终态回放、保留期过期与并发追加；seq 不重不漏。
- parent/child run 共享 principal 与 quota，子 run 取消/失败会向 parent 发终态事件。
- SSE 中断后通过事件 API 按 runId、seq 续读，不能在运行结束前丢失事件。
- workflow template 以不可变 revision 实例化为新 workflow；template definition 必须通过同一 validator，变量缺失、未知或类型不符均拒绝，且模板更新不影响已实例化 workflow。

## WS4 图像、OCR、视频与文本创作

### 目标
图像/OCR 页源码已存在，但一期未暴露、未交付；二期复用这些页面并完成菜单/API 接线，新增视频页/API/异步 job。文本创作由现有标准聊天+Agent/提示词模板承载，不新增文本生成路由。

### 一期接入点
- 图片 API 的相对路径、请求结果字段见 frontend/apps/langchat/src/api/aigc/image.ts:6-44；图片页面源码存在但一期未暴露/未交付：views/studio/image-generation/index.vue:15,100-118。
- OCR 页面源码存在但一期未暴露/未交付：views/studio/ocr/index.vue:17,38-51,60-80；OCR payload 为 data URL image、modelId、prompt，result.text。
- 开发/生产 baseURL /api：frontend/apps/langchat/.env.development:7、.env.production:4；目前 backend/app/main.py:97-111 没有 media router；后端 media/ 与前端 video 页面目标均不存在。
- 文本标准入口 backend/app/runtime/router.py:101-121，前端 src/api/aigc/chat.ts:99-109,299-312。

### 新增内容与目标目录
- 新增 backend/app/media/（目标目录，待创建）：media adapter、图像服务、OCR bridge、视频 task service/router。
- 新增前端 frontend/apps/langchat/src/api/aigc/video.ts、views/studio/video/index.vue、media 事件类型（均待新增）；把现有 image-generation/、ocr/ 源码首次接入 menu/router/API，不重复生成页面。
- 图像生成维持前端相对路径 /v1/image/generate；后端实际注册 /api/v1/image/generate。OCR 同理 /v1/image/recognition → /api/v1/image/recognition。二者都不使用 /v1/images/generations。
- POST /api/v1/image/generate 同步返回前端已有 base64Data/revisedPrompt/url 字段；优先把图片放入 OSS 并返回短期授权 URL，若返回 base64 则限长。
- POST /api/v1/image/recognition 保持现有 image/modelId/prompt 请求和 text 响应；只接受受限 data URL/base64，禁服务端 fetch 任意 URL。
- POST /api/v1/video/generate 创建 durable media job；GET /api/v1/media/tasks/{taskId} 返回状态/进度/产物文件 ID/授权下载 URL。job 完成发 media.generated 事件；视频页面轮询或续订阅。

### 数据模型与迁移
- 0021 aigc_media_task：org/owner/department_id/run_id nullable/job_id/provider/model/status/request_snapshot/redacted_prompt_hash/result_file_id/error_code/created_at/finished_at。
- 通用 aigc_job 只存 job 处理输入的受限 JSON 和任务状态；aigc_media_task 提供 owner 级授权和公开状态，不把大文件塞进 job payload。
- OSS resource_kind=media_task、resource_id=task_id；生成图像或视频失败不登记成功产物。
- 模型适配层增加独立 MediaAdapter capability；现有 ModelAdapter 只声明 stream/embed，不能假定已支持图像/视频生成（backend/app/models/adapters.py:70-80）。

MediaAdapter v1 为独立 Protocol：`generate_image(ImageRequest, MediaContext) -> ImageResult`、`recognize_image(OcrRequest, MediaContext) -> OcrResult`、`submit_video(VideoRequest, MediaContext) -> ProviderTaskRef`、`poll_video(ProviderTaskRef, MediaContext) -> VideoPollResult`。`VideoRequest` 必填 `modelId,prompt,idempotencyKey`，可选 `negativePrompt,aspectRatio,resolution,durationSeconds,inputImageFileIds[]`；URL/任意远端文件位置不接受。adapter 的 capabilities 必须逐项声明 `image.generate,image.recognition,video.generate,video.poll`；能力缺失不尝试相似模型。

请求校验从模型能力 schema 读取允许的 aspectRatio/resolution/durationSeconds/file 数量与字节上限；Settings 提供 `LANGCHAT_MEDIA_MAX_IMAGE_BYTES`、`LANGCHAT_MEDIA_MAX_VIDEO_INPUT_BYTES` 和 `LANGCHAT_MEDIA_MAX_VIDEO_SECONDS`。未配置时使用代码安全默认值（单图 10 MiB、视频输入 25 MiB、生成时长 10 秒），任何 provider 更低限制优先；工程 spike 用真实 provider/部署实测后再调，不交给 owner 定阈值。`ImageResult` 是 `{base64Data?,revisedPrompt?,url?,fileId?}`；`OcrResult` 是 `{text,modelId,usage?}`；`VideoPollResult` 只允许 `QUEUED|RUNNING|SUCCEEDED|FAILED`，终态 SUCCEEDED 必须含可下载媒体，FAILED 必须含稳定 `errorCode`。

统一错误映射：输入/能力参数无效为 400/422；未认证/无资源权限为 401/403；provider 拒绝参数映射为 `MEDIA_PROVIDER_REJECTED`（502）；限流为 429；provider 超时/不可用为 503；未知 provider/能力 fail closed。`retryable` 只从 provider adapter 的明确错误分类产生；没有声明可重试的错误不得自动换模型/供应商。

### 关键设计决策
- 推荐：图像/OCR同步，视频异步，保持现有源码页面的同步结果契约；这些页面一期没有对用户暴露，二期首次开放时可按此契约联调；alternative 全部异步会新增轮询状态与迁移成本。
- 推荐：复用 OSS 与签名下载；alternative 单独产物存储增加权限和生命周期实现。
- 推荐：文本生成仅使用 chat，因为 chat 已接收自由用户消息与 Agent system prompt；提示词库提供文案模板。alternative 新建 /text/generate 重复模型调用和权限/计费路径；只有需要强结构化文档编辑器时再立独立 API。
- 推荐：OCR 后端解析 image data URL；alternative 改页面先上传 fileId 更适合大图，但会改变既有页面交互。首版沿用现状并用后端字节上限限制。
- 图像/视频供应商、模型能力、价格快照与失败计费口径由 owner 决定，不把聊天模型自动当媒体模型。

### 失败语义
路由不存在/能力未声明/owner 未选供应商时明确 4xx/503；供应商鉴权、超时、限流映射为稳定错误，不返回伪造 URL。OCR 无法解析时返回失败，不返回空 text 作为成功。视频任务有单一终态，重试使用 job attempt fence；安全检查失败不保存/分发产物。任何大小/时长超限在 provider 调用前拒绝；未知 provider 计费状态记录 `UNKNOWN` 并保留 reservation，不视为免费失败。

### 依赖
依赖 M2 Job/事件、M5 WS8 策略/配额和 M4 WS5 OCR adapter，复用一期 OSS/FileService。MediaTask 与 Workspace 无数据库依赖；M6 后可选将 fileId 关联为 workspace artifact。WS11 首次开放 image/OCR 与新增 video 页。

### 验收标准
- 首次开放的现有图片/OCR源码页面，浏览器网络请求实际为 /api/v1/image/generate 和 /api/v1/image/recognition，前端相对路径字符串原样保留；无 /v1/images/generations。
- 图片页生成后能显示并下载 OSS 产物；OCR 接受当前 data URL，超限/坏 base64/恶意媒体类型拒绝。
- 视频 job 可从 queued 到单一终态，重复任务不会登记多份成功产物；权限检查覆盖轮询和下载。
- 视频请求在缺字段、超能力、超大小/时长时于出网前拒绝；MediaAdapter 的能力缺失、限流、超时、provider reject 映射与 retryable 分支均有用例，未知错误不会静默 fallback。
- 标准 chat 的创作提示能生成文本并保留 conversation 记录，不引入 text route。

## WS5 知识处理：本地解析、OCR、混合检索、重排与变更触发

### 目标
增加 Docling/MinerU 可本地部署解析、扫描 OCR、向量+关键词混合检索与可选 rerank。复用既有索引代际和逐条授权。

### 一期接入点
- 内置解析 backend/app/knowledge/parsers.py:1-6,217-271；外部 Docling HTTP 已在 docling.py:85-103,136-177,191-211,320-336；解析版本随 ParsedDocument。
- 分段策略 segments.py:1-5,90-100。
- 文档/知识库/代际模型 entities.py:18-40,43-75,102-128。
- 当前 enqueue per-document + generation fence indexing.py:76-150,308-337；检索边界 retrieval.py:37,77-116；向量 store 与 generation 绑定 pgvector.py:3-7,60-68,117-184。
- 当前没有 MinerU、本地 parser 容器、OCR 前处理、BM25 或 reranker。

### 新增内容与目标目录
- 新增 backend/app/knowledge/local_docling.py、mineru.py、ocr.py、hybrid.py、reranker.py（文件均待新增；knowledge/目录存在）。
- 新增容器 profile 或可选 compose services；不得默认拉取大模型/GPU 镜像进入轻量默认部署。
- 扫描件流程：OSS 文件→解析器检测文本层→无文本时 OCR→统一 ParsedDocument→Segments→既有 enqueue_index。
- parser/embedding fingerprint 变化由定时 reconciliation 或明确配置更新生成 dirty docs 并派发 knowledge.reparse；解析结束后才调用 enqueue_index。不绕过它写 active_generation_id。
- Hybrid retrieval 使用 keyword 与 vector 各自产生授权后候选，再以 RRF 融合；reranker 只重排已授权候选。

### 数据模型与迁移
- 0016 扩展 aigc_knowledge：retrieval_config_json（profile、topK、rrfK、reranker mode/model）；aigc_docs 增 parser_fingerprint、last_parsed_fingerprint。
- 0016 新增 aigc_segment_search：segment_id/knowledge_id/document_id/content_revision/search_text；PostgreSQL 建 GIN tsvector 索引。SQLite 集成测试使用确定性的 lexical adapter，不伪称跑过 PG 全文检索。
- embedding generation 继续沿用现有 aigc_index_generation 与 enqueue_index。parser 变更先更新 segment content_revision，再排新索引代际。

### 接口契约
- 不更改已有文档上传、分段编辑、向量化任务契约；新增 PUT /api/v1/aigc/knowledge/{id}/retrieval-config 请求 `{profile:"VECTOR_ONLY"|"HYBRID_REQUIRED"|"HYBRID_DEGRADED",topK:1..100,rrfK:1..100,reranker:{mode:"OFF"|"OPTIONAL"|"REQUIRED",modelId?}}`，响应为保存后的 retrieval config DTO。VECTOR_ONLY 不调用关键词通道；HYBRID_REQUIRED 要求向量与关键词均成功；HYBRID_DEGRADED 要求向量成功、关键词可以跳过；reranker 的 OPTIONAL/REQUIRED 对失败语义同理。
- 新增 POST /api/v1/aigc/docs/{id}/reparse 请求 `{parserProfile:"BUILTIN"|"DOCLING"|"AUTO"|"LOCAL_DOCLING"|"MINERU",ocrProfile:"NONE"|"PADDLEOCR_V1"|"REMOTE_OCR_V1"}`，响应 `{jobId,status}`。parserProfile 区分现有 builtin/Docling/AUTO 与二期本地引擎；ocrProfile 的 REMOTE_OCR_V1 仅在对应 Settings URL/凭据已配置时可选；值之外拒绝，不做静默 fallback。
- 新增 GET /api/v1/aigc/jobs/{id} 查询 reparse/index 状态；先用 kind→parent resolver 定位 document/knowledge/resource，再对父资源执行 authorize(read)，并校验 organization；不能只凭 Job.organization_id 放行。API Key 仅能查询其当前 revision grants 内产生的任务；未知 kind / 无父资源映射 / 无授权均隐藏式 404。
- 内部 RetrievalService 输入 knowledgeIds/query/topK/profile，输出既有引用结构并附 retrievalSource=vector|keyword|hybrid 与 score 元信息。

### 关键设计决策
- 推荐：解析器进程/容器独立 HTTP，且镜像可选；alternative 进程内嵌重型依赖提高启动和内存开销。
- 推荐：RRF 作为确定性默认；alternative 学习融合需要标注数据与持续评估。
- 推荐：rerank 默认关闭、按知识库配置；alternative 全局默认开启会增加延迟、费用和敏感数据外发。
- 推荐：parser 与 embedding fingerprint 分开追踪；alternative 仅检查 embedding 无法发现 parser 变更造成的段内容陈旧。
- 推荐：变更检测只触发重解析/重新入队，索引代际仍由旧 enqueue_index 管理；alternative 重写切换算法扩大风险且违反一期已交付边界。
- OCR 属于文档解析前置阶段，媒体 OCR API 可复用 parser/OCR adapter；检索与 OCR 页面接口不互相耦合。

### 失败语义
解析器/模型版本不可用时文档状态标 FAILED 并记录原因，不生成空文本索引；OCR 服务失败不静默退回空文本。VECTOR_ONLY 不创建关键词调用；HYBRID_REQUIRED 任一通道不可用就拒绝检索；HYBRID_DEGRADED 只有关键词通道可降级且必须发 retrieval.degraded 事件；向量失败始终失败。reranker REQUIRED 失败则失败，OPTIONAL 仅可跳过并写事件。未识别 profile 返回 `RETRIEVAL_PROFILE_UNSUPPORTED`；版本不匹配/旧 worker 仍受原 generation fence 约束。

### 依赖
WS5 定义可被 WS4 消费的 OCR adapter；它不反向依赖 WS4。WS8 reranker/model-route 是可选增强，关闭时保留向量/关键词基础检索；WS3 RAG 节点透明；WS12 部署镜像和内存验收。

### 验收标准
- 解析器/embedding 配置变化能找到 dirty 文档，完成解析后各调用现有 enqueue_index；旧 generation fence 回归保持。
- 扫描 PDF 测试能 OCR 后形成 segment 并检索引用；普通文本路径不额外触发 OCR。
- hybrid 检索候选均通过知识库授权过滤，RRF 排序可复现；reranker 开关与失败策略覆盖。
- 各解析引擎缺配置、超时、坏输出都有可见失败状态，不以空文档成功。
- retrieval-config 非法枚举/边界值拒绝；VECTOR_ONLY/HYBRID_REQUIRED/HYBRID_DEGRADED 及 reranker OFF/OPTIONAL/REQUIRED 的失败分支逐一验证。
- parserProfile/ocrProfile 不在枚举、REMOTE_OCR_V1 缺配置时失败；GET jobs/{id} 覆盖 owner、部门、API Key、跨组织与未知 kind 的拒绝用例。

## WS6 长期记忆、摘要压缩、保留与删除

### 目标
在知识检索之外增加用户/组织长期记忆与会话摘要；提供透明查看、修改、关闭和擦除。

### 一期接入点
- backend/app/runtime/context.py:18-34,62-82：RunContext 与现有上下文只做窗口裁剪。
- backend/app/agents/conversations.py:127-205,218-245：Conversation owner 校验、历史与事件查询。
- backend/app/runtime/entities.py:44-72：消息记录；当前没有 memory 实体/路由。

### 新增内容与目标目录
- 新增 backend/app/memory/（目标目录，待创建）：schemas/entities/service/router/extraction/redaction。
- 上下文拼装使用明确边界标签：system → 私有长期记忆 → 检索知识（不可信引用）→ 会话摘要 → 最近原文；所有片段进入单一 token budget。
- 自动抽取采用异步、可解释候选；展示来源消息、置信度与类别，用户确认/编辑后才成为长期记忆。摘要可自动滚动，但不删除原始会话消息。
- 任何记忆来源和检索都受 owner/org resource predicate；组织共享记忆需显式管理员策略和 UI 标记。

### 数据模型与迁移
- 0017 aigc_memory：org/owner/department_id nullable/scope(PRIVATE|ORG)/kind(FACT|PREFERENCE|SUMMARY)/content/source_message_id nullable/confidence/status/expires_at/metadata_json/audit。ORG scope 必须带 department_id；PRIVATE scope department_id 可空且仍只能 owner 访问。
- 0017 aigc_memory_embedding：memory_id/model_fingerprint/dimension/embedding 或 store reference/index status。当前 VectorStore 绑定 KnowledgeSegment 与 IndexGeneration，不能直接将 memory 当 segment 使用；为 memory 建独立命名空间和过滤器，不改知识代际。
- 0017 aigc_conversation_summary：conversation_id/source_seq_range/summary/schema_version/status/updated_at，按 conversation 与 sequence 唯一/可替换。
- 0017 `aigc_memory_setting`：id、organization_id、user_id(unique)、enabled、extraction_enabled、scope(PRIVATE|ORG)、retention_days(default 180)、updated_at、updater；无 settings 行时按 `enabled=false,extraction_enabled=false,scope=PRIVATE,retentionDays=180` 解释。每用户最多一行，组织共享需额外 permission，不靠把 scope 改成 ORG 自动放权。
- 删除先写 tombstone，检索立即排除，再由清理 job 删除向量/缓存；审计仅记操作元数据，不保留被擦除正文。

### 接口契约
| 方法与路径 | 请求 | data |
|---|---|---|
| GET /api/v1/aigc/memory | kind/scope/status | 当前 principal 可访问 DTO 数组 |
| GET/PUT/DELETE /api/v1/aigc/memory/{id} | PUT content/status | DTO / true |
| POST /api/v1/aigc/memory/{id}/confirm | confirm | DTO |
| POST /api/v1/aigc/memory/clear | 当前 principal 的 filter/scope | {deletedCount,cleanupJobId} |
| GET /api/v1/aigc/memory/settings | 当前 principal | settings DTO；没有行返回上述安全默认值 |
| PUT /api/v1/aigc/memory/settings | enabled、scope、retentionDays | settings DTO |

`memory.cleanup` handler 读取 tombstone 和 expires_at，删除 memory vector namespace entries、cache pointers 和已过期摘要引用后将 Job 标 succeeded；失败保留 tombstone 与重试状态，不能假报清除完成。`memory.extract` handler 只写 `PENDING_CONFIRMATION` 候选，并在用户确认前不进检索；`memory.embed` 在候选确认/更新后写独立向量 namespace。三种 job 都使用 aigc_job lease/attempt_token 幂等。

### 关键设计决策
- 推荐：元数据关系表+单独向量 namespace；alternative 仅关系库关键词检索成本低但召回较弱；不能假装现有知识 VectorStore 可直接复用。
- 推荐：默认私有、用户 opt-in 后抽取、可见可删；alternative 默认自动跨会话写入有隐私和错误记忆风险。
- 推荐：摘要是上下文压缩，不覆盖/删除历史消息；alternative 固定轮数截断丢失长期事实且不能审计摘要来源。
- 记忆隐私推荐为自动抽取关闭、跨会话私有、保留 180 天；owner 可批准组织共享或更长保留。owner 未答复时使用安全默认值：未创建 settings 行等价于关闭且 PRIVATE，retentionDays=180，不自动抽取；不得无限期保留。

### 失败语义
无权主体永远不能读写他人记忆；向量索引失效不得回退到跨组织搜索。记忆查询服务错误时不把未授权或陈旧数据放入 prompt。删除请求先阻止继续检索，向量清理失败保持 tombstone 并告警，不能报“彻底删除成功”。

### 依赖
WS5 向量 backend 是可选检索能力；WS10 owner/dept predicate 必需；WS8 extraction policy/quota 在 M5 后接入，未接入时自动抽取保持关闭；WS11 记忆页。

### 验收标准
- 用户开启前不自动持久化候选；确认后可在记忆页查看来源并编辑/删除。
- 摘要边界记录 source seq，模型上下文含 summary+recent，token 不超过 RunContext 预算。
- 缺 settings 行时没有自动抽取；PUT settings 写入后 GET 回读 enabled/scope/retentionDays；cleanupJobId 能查询并最终清理 tombstone 与向量。
- 删除后立即无法检索，向量清理重试后确认无残留；API Key principal 不获得跨用户 memory grants。
- 记忆 prompt injection 内容按不可信片段处理，不能改变 system instructions。

## WS7 沙箱执行、产物、工作空间与长期任务

### 目标
提供 conversation 工作空间、隔离代码执行、产物管理、长任务与安全下载。执行边界和数据边界必须分开验收。

### 一期接入点
- OSS aigc_oss、资源授权和签名 URL：backend/app/files/entities.py:10-25、files/service.py:50-98,113-178,192-208、files/router.py:12,35-78。
- 工具执行边界：backend/app/tools/registry.py:45-74。
- RemoteStdioEngine Docker 是 MCP server 的启动执行器，并非任意代码沙箱：backend/app/tools/mcp_stdio.py:1-5,118-148,167-189。
- 现有 Run 在 app worker 中执行并在 stale 时打断；generic Job 有 fenced lease（runtime/service.py:319-369、jobs/entities.py:10-33）。

### 新增内容与目标目录
- 新增 backend/app/workspace/、backend/app/sandbox/（目标目录，待创建）。
- 沙箱仅允许运行受限 Python 脚本；以容器运行、rootless、非 privileged、只读根文件系统、临时工作区、drop capabilities、seccomp、CPU/memory/PID/time/disk/output 上限。不得挂载 Docker socket、宿主工作目录或持久 credential。
- egress 默认关闭；唯一配置源为 Settings 字段 `sandbox_egress_allowlist: list[str]` / 环境变量 `LANGCHAT_SANDBOX_EGRESS_ALLOWLIST`，JSON array 元素格式 `fqdn:port`，默认 `[]`；拒绝 IP literal、通配符、CIDR、URL path、任意端口。运行容器前解析并校验 DNS/IP，每次连接仍需 egress proxy/enforcement 二次检查。容器创建失败则 503，生产不回退本机 subprocess。
- bounded logs 先截断到 `LANGCHAT_SANDBOX_MAX_LOG_BYTES`（默认 1 MiB），写入 `aigc_oss` 私有对象；只把日志摘要、OSS file ID 和 hash 返回授权用户。
- 工具生成文件先上传 OSS，再创建 workspace file/artifact 记录，Run 发 artifact.created；只给经过对象授权的签名 URL。
- workspace 绑定 conversation，文件树只呈现逻辑文件，不暴露 object_key 或服务器路径。长期 Run 由 WS3 durable run 管理，非模型任务用 Job handler。

### 数据模型与迁移
- 0020 aigc_workspace：org/owner/department_id/conversation_id/name/status/audit。
- 0020 aigc_workspace_file：workspace_id/oss_id/path/name/media_type/size/kind(INPUT|ARTIFACT)/run_id/created_by/create_time；path 唯一限制于 workspace；作为 workspace 子资源继承其 org/owner/department 授权，OSS 资源类型绑定 workspace。
- 0020 aigc_sandbox_execution：org/owner/department_id/workspace_id/run_id/job_id/image_profile/status/resource_limits_json/exit_code/error_code/logs_file_id/logs_sha256/logs_truncated/start/end/time。镜像必须来自 allowlist，不在 DB 中接收任意镜像或 command；workspace_file 和日志 OSS 对象继承 workspace/execution 的 department authorization。
- aigc_job handler kind sandbox.exec；调用授权从 workspace 与执行者重新计算。

### 接口契约
| 方法与路径 | 请求 | data |
|---|---|---|
| GET/POST /api/v1/aigc/workspaces | conversationId/name | DTO / 数组 |
| GET /api/v1/aigc/workspaces/{id}/files | pathPrefix? | 受授权的文件数组 |
| POST /api/v1/aigc/workspaces/{id}/files | 文件上传或已有 OSS fileId | workspace file DTO |
| DELETE /api/v1/aigc/workspaces/{id}/files/{fileId} | fileId | true |
| POST /api/v1/aigc/sandbox/execute | workspaceId/language/python/script/inputFileIds | {executionId,jobId,status} |
| GET /api/v1/aigc/sandbox/executions/{id} | id | status、logsFileId/logsSha256/logsTruncated、artifact IDs；日志须另调有授权检查的 `/files/{id}/content` |

SSE 事件 artifact.created 只引用 resource ID、文件名、mime type；不在 event payload 放私有内容。

### 关键设计决策
- 推荐：容器隔离并默认无网；alternative 本地进程只用于开发，但它无法成为生产 fail-safe，不能以 feature flag 绕过容器隔离。
- 推荐：artifact 就是 OSS 对象，workspace file 是授权逻辑关系；alternative 独立对象存储重复实现生命周期与签名。
- 推荐：workspace 隶属 conversation；alternative 独立顶层会话会使跨会话文件授权难以推导。
- 推荐：Job 执行长任务、SSE 负责订阅；alternative 占用 HTTP 长连接无法在 API 重启后续传。

### 失败语义
Docker、seccomp、资源上限或 egress 限制缺失即拒绝执行；脚本超时/超内存/输出超限杀掉容器并产生 FAILED/TIMEOUT 终态。用户不能通过路径遍历读取其他 workspace；OSS URL 过期/撤销后拒绝访问。不得把容器安全失败降级成本机执行。

### 依赖
WS3 durable jobs/checkpoint/event replay、WS10 权限、WS8 工具预算/安全审计是生产沙箱前置；Workspace API 只依赖一期 OSS。WS4 结果 fileId 可在后续关联 workspace；owner 只确认受限容器与独立 worker 的部署方向，egress 列表不是 owner 参数。

### 验收标准
- 容器内不能访问宿主文件、Docker socket、未授权网络；CPU/内存/time/output 触顶都被强制终止。
- 不同 owner/部门 workspace、OSS 文件和 sandbox execution 无法互读。
- 日志达到 1 MiB 默认上限会截断且写 OSS 私有对象，未授权主体不能从 execution DTO 或文件 API 读取；egress 环境变量非法/缺 enforcement 时拒绝启动容器。
- Artifact 创建、事件回放、签名下载与撤销完整；长期任务重启后状态可查。
- Docker 不可用时生产接口明确失败且没有 subprocess fallback。

## WS8 模型统一治理、成本、内容安全与审计

### 目标
在模型调用快照上加路由、预算与用量限额；覆盖输入/输出/检索/工具/媒体安全、注入防护、数据审计。当前没有内容安全 policy、quota、路由或 append-only 安全审计表。

### 一期接入点
- 模型能力/适配器与未知 provider fail closed：backend/app/models/adapters.py:33-80,127-148。
- 调用成本快照与未知 usage 不算 0：backend/app/observability/entities.py:12-43、usage.py:28-62,70-116。
- Run 准入：backend/app/runtime/admission.py:13-35、settings 运行上限；现有资源 policy 在 auth/policy.py:35-72。
- 一期 Audit mixin 只保存 creator/updater/time（auth/entities.py:14-22），不是不可变动作审计。

### 新增内容与目标目录
- 新增 backend/app/governance/（目标目录，待创建）：quota、route、content safety、audit services；若不建该目录，可放 backend/app/observability/ 旁，但必须保持职责可读。
- 模型路由按 scene、capability、主/备模型与显式 fallback 顺序；先检查供应商能力、权限、价格和 quota，不能用任意“默认模型”兜底。
- quota 在准入时原子预占，结束按 ModelCall 实际 usage/amount 结算；多并发必须避免预占竞态。未知 usage 仍记 NULL/UNKNOWN，不得结算为 0。
- 内容策略在用户输入、检索片段、模型输出、tool arguments/results、媒体输入与生成结果触发。检索/远端 tool 数据始终做 untrusted-content 包装；模型生成的操作仍需工具授权。
- 注入检测是 defense-in-depth，不把 regex/分类器称为可证明安全；数据访问、secret、sandbox 仍由各自权限/隔离机制承担。

### 数据模型与迁移
- 0018 aigc_model_route：org/department_id nullable/scene/capability/primary_model_id/fallback_model_ids_json/enabled/audit；NULL 表示 org-admin 管理的 org-wide route，不代表公开可读。
- 0018 aigc_quota：org/department_id nullable/subject_type(PRINCIPAL|ORG)/subject_id/window_kind/window_start/token_limit/cost_limit/action(BLOCK|ROUTE)/enabled/audit。
- 0018 aigc_quota_reservation：quota_id/run_id/idempotency_key/reserved_tokens/reserved_amount/actual_tokens/actual_amount/status/unknown_usage/create_time；run+quota 唯一，保证重复 finalize 不重复扣费。
- 0018 aigc_cost_alert：org/department_id nullable/id/name/metric(TOKEN|AMOUNT)/threshold/window_kind/recipient_user_ids_json/enabled/creator/time；`aigc_cost_alert_event`：alert_id/window_key/observed_value/status/notification_id/create_time/idempotency_key unique。评估默认只创建站内通知。
- 0018 新增 `aigc_notification`：org/recipient_user_id/category/title/redacted_body/resource_kind/resource_id/read_at/create_time/expires_at；只有收件人和明确 admin permission 可读，不含 prompt/SQL/secret。
- 0018 aigc_content_policy：id/org/department_id nullable/name/scope(INPUT|RETRIEVAL|TOOL|OUTPUT|MEDIA)/category/action(BLOCK|FLAG)/threshold/calibration_id/enabled/version/audit。
- 0018 aigc_content_check：run/message/policy/direction/category/provider/raw_score/calibrated_score/action/status(PASS|BLOCKED|PENDING_REVIEW|APPROVED|REJECTED|ERROR)/content_hash/redacted_excerpt/payload_ciphertext nullable/reviewed_by/reviewed_at/time；只对 FLAG/PENDING_REVIEW 保存待审 payload 密文，review 完成或过期后清除密文。
- 0018 aigc_security_event：append-only actor/org/department_id nullable/resource/action/decision/requestId/runId/policyVersion/redacted metadata/time；`append-only` 指保留期内不可改写，过期由专用 retention handler 删除。

### 接口契约
| 方法与路径 | 请求 | data |
|---|---|---|
| GET/POST/PUT /api/v1/aigc/model-routes | scene/capability/primary/fallbacks | DTO / 数组 / true |
| GET/POST/PUT/DELETE /api/v1/aigc/quotas | subject/window/tokenLimit/costLimit/action | DTO / 数组 / true |
| GET /api/v1/aigc/usage/quotas | 当前 principal | 使用量/预占/未知量 |
| GET/POST/PUT /api/v1/aigc/content-policies | scope/category/action/threshold | DTO / 数组 / true |
| GET/POST/PUT/DELETE /api/v1/aigc/cost-alerts | metric/threshold/window/recipientUserIds | DTO / 数组 / true |
| GET /api/v1/aigc/notifications?unreadOnly=&after=&limit= | recipient cursor | 收件人授权范围数组 + next cursor |
| POST /api/v1/aigc/notifications/{id}/read | 无 | true |
| GET /api/v1/aigc/content-reviews?status=PENDING_REVIEW | category/time filters | moderator permission 范围内队列 |
| POST /api/v1/aigc/content-reviews/{id}/decision | `{decision:"APPROVE"|"REJECT",note}` | status/reviewer/time |
| GET /api/v1/aigc/security-events | 时间/actor/resource/action filters | 权限范围内数组 |
| 内部 ContentSafetyService | text/direction/principal/runId | {decision,categories,scores,policyVersion,redactedText?} |

决策聚合：每个 policy 的 calibratedScore >= threshold 才命中；多个类别/策略中只要有 BLOCK 就整体 BLOCK，否则有 FLAG 就整体 FLAG，否则 ALLOW。强制平台规则不能被低优先级 org policy 覆盖；同一资源的 org-wide 与 department policy 同时生效，采用更严格动作（BLOCK > FLAG > ALLOW）。所有类别都落 check/audit，不因先命中一类而漏掉其他命中。

BLOCK 表示不给后续模型/工具/媒体/用户响应；FLAG 表示 `PENDING_REVIEW`、原始内容加密暂存、用户可见输出被扣留、工具/媒体/connector side effect 一律不执行；只有有 moderation permission 的 reviewer 批准后才按原 hash 和 policy version 重新授权并释放/继续，拒绝或过期则清密文并终态拒绝。FLAG 不是“仅打点放行”。外部失败 posture 由 owner 决定；未决前阻断。即便 owner 选 fail-open，也只允许非强制 external classifier 的 outage 降级为 FLAG 待审，不能直接 ALLOW；本地强制规则、权限检查、审计写入和 schema 校验仍 fail closed。

不同 provider 的原始 score 不可横比。adapter 必须将 raw score 通过 provider+category+model 版本的校准映射转成 0..1 calibratedScore，并记录 calibrationId；缺校准映射时外部结果只产生 FLAG，不能据原始数字自动 ALLOW/BLOCK。工程 spike 在带标注、按类别分层的样本上评估 precision/recall 与误杀，版本化选择 isotonic/logistic calibration 和阈值；阈值属于工程验收参数，结果、数据集和回归报告进入 docs/integration-matrix.md，不列为 owner 问题。

成本告警在 `ModelCall` 结算写入后即评估，并由 `governance.cost_alert.evaluate` 定时 reconciliation 补偿；以 alert+周期作为唯一去重键。站内通知是默认渠道，外部邮件/IM 未获配置时不尝试发送；target 必须是同组织用户且收件人权限校验。

### 关键设计决策
- 推荐：tokens+金额双计，按主体与组织取严；alternative 仅 token 无法限制高价模型使用。
- 推荐：预占+结束结算；alternative 结束时才扣费可能在并发时超预算。
- 推荐：仅按已配置主/备顺序回退，unknown provider/capability fail closed；alternative 任意模型 fallback 可能换供应商泄露数据或越预算。
- 推荐：content policy 首版 BLOCK/FLAG；底稿的 REWRITE 没有变换结果和复检协议；alternative 是新增 transformer、replacement_text 与二次完整审核，成本和逃逸面更大。
- 推荐：按 provider/model/category 先做 score calibration，再由工程 spike 固化类别阈值与回归集；alternative 直接拿各服务原始 score 比大小会造成模型间不可比。
- 推荐：策略表/检查表+追加安全事件，不保存原文；alternative 记录完整 prompt/debug body 便于排障却造成敏感信息副本。

### 失败语义
策略存储/权限服务不可用时拒绝受保护动作；模型 route 无可用且已授权 provider 返回明确错误。quota 的成本上限启用但缺价格快照时不接收调用；未知 usage 标 UNKNOWN 并保留 reservation/人工 reconciliation，不能按零释放超支额度。外部审核 outage 未决前阻断；FLAG 不得绕过人工复核或 side-effect gate。审计写入失败时拒绝敏感 side effect。

### 依赖
现有 Run admission/ModelCall；M2 RunEvent、M3 tools、M6 media 与 M5 query 在各自完成后接策略 hook，WS8 基础服务不依赖这些新工作流先完成。WS10 数据范围和 WS11 页面按单向集成；moderation/provider 方向由 owner 选择。

### 验收标准
- 并发 quota reservation 不超额；结算重复执行幂等；未知 token/cost 不变成零。
- route fallback 只走明确模型，测试未声明 vision/embedding/tool capability 时拒绝。
- 输入、检索、工具和输出均验证策略调用点；输出检查发生在最终输出可见前；BLOCK 不产生下游 tool/media effect。
- 多类别与多策略聚合符合 BLOCK>FLAG>ALLOW；FLAG 内容在 review decision 前不可见、不可调用 tool/media，批准只可由具备权限者完成并留下不可变 decision event。
- 校准 spike 给出 provider/model/category 版本化 score map 与验证报告；未经校准的外部 score 只能产生 FLAG。
- 结算 hook 与定时 reconciliation 对同一 alert/window 只发一条站内通知；列表/已读 API 只允许收件人或明确管理员读取，未配置外部通知不尝试发送。
- 审计事件只存脱敏元数据；策略变更、检查失败、拒绝、人工放行均能按 requestId/runId 查询。
- 外部审核 fail-open/fail-closed 两种 owner 决策均有明确测试与监控。

## WS9 智能问数：信创驱动、语义层、审核、数据权限与业务连接器

### 目标
扩展既有只读 SQL 问数为受策略保护的企业查询；支持选定信创数据库、指标语义、按风险审核和数据级权限。

### 一期接入点
- 数据源实体/接口：backend/app/analysis/entities.py:16-35、router.py:28-31,42-112,131-140。
- 当前 driver allowlist 为 PostgreSQL/MySQL/Oracle/SQL Server/SQLite：drivers.py:19-28,61-121。
- SQL AST 允许 SELECT/WITH、单语句与明确表：sql_policy.py:97-159；executor NullPool/只读/超时/行数上限：executor.py:114-120,144-202。
- AnalysisRequest 当前含 conversationId、datasourceId、modelId、question、tableNames（backend/app/analysis/schemas.py:62-68）；AnalysisService 生成 query_data 后经 SQL policy（service.py:49-73,389-411）。
- 当前没有语义模型、审核队列、行列 data scope 或 SaaS 查询 adapter。

### 新增内容与目标目录
- 新增 backend/app/analysis/semantic.py（目标模块，待新增；analysis/ 域存在，不创建独立 backend/app/semantic/）、review service、connector adapter。
- 达梦、人大金仓、OceanBase driver 仅在 owner 指定和真实驱动/数据库环境具备后启用；每种 DB 单独 readonly capability、方言映射与只读测试。
- SQL data scope 由 typed filter JSON 生成 AST predicates 和 bind params，不接受管理员手写 SQL 片段作为 row policy。
- 查询审核触发高风险场景：敏感列、较大扫描、复杂连接或 owner policy。PENDING 查询未批准前绝不执行。
- WS9 的“业务连接器”是分析数据源：把 SaaS/ERP 的白名单只读操作映射为可分页语义表；不调用通用 tool 让模型直接产生副作用。只复用 WS2 的安全 HTTP transport/credential/egress primitives，不复用 ToolRegistry 执行面。写入/审批动作归 WS2。

### 数据模型与迁移
- 0019 `aigc_semantic_model`：id PK、organization_id、department_id、datasource_id FK、name、status、current_revision_id FK、creator/updater/create_time/update_time。owner-scoped resource 有 department_id；唯一约束 `(organization_id,datasource_id,name)`。
- 0019 `aigc_semantic_model_revision`：id PK、semantic_model_id FK、revision_no、schema_version、definition_json、definition_hash、creator、create_time；唯一 `(semantic_model_id,revision_no)`，只追加。definition_json 内有物理表、字段、指标、维度、同义词和类型；只允许映射已 introspect 并授权的表列。
- 0019 aigc_query_review：org/department_id/datasource_id/requester_id/approver_id/status/risk_reasons_json/sql_template_with_bind_names/sql_hash/bind_params_ciphertext/policy_version/semantic_revision_id/idempotency_scope/decision_note/expiry/create/update time。SQL 只存带命名占位符的规范化模板；参数用应用密钥版本化加密，DTO 默认隐藏参数，只显示类型/脱敏摘要；仅请求者与授权 reviewer 可读。绝不保存 query result。
- 0019 新增 `aigc_query_execution`：id PK、query_review_id FK、idempotency_key、approved_hash、actor_id、status、started_at/finished_at、row_count、error_code；唯一 `(query_review_id,idempotency_key)`，结果行只在授权请求响应内流过，不持久化。
- 0019 aigc_datasource_scope_rule：scope_grant_id（外键指向 WS10 的 aigc_data_scope_grant）/datasource_id/table_name/allowed_columns_json/row_filter_json/enabled/audit；row_filter 只存下列 typed predicate AST。WS9 不再复制主体/角色 scope 判定。
- 0019 aigc_business_connector：org/owner/department_id/name/base_url/credential_id/allowed_read_operations_json/semantic_mapping_json/page_config/status/audit；数据源操作只允许 GET 或明确无副作用 query operation。
- 需要 indexes on datasource_id/status/subject/table；审计决策写 WS8 security event。

### 接口契约
| 方法与路径 | 请求 | 成功 data |
|---|---|---|
| POST/GET/PUT /api/v1/datasources/{id}/semantic-models | semantic definition/revision | DTO / 数组 |
| POST /api/v1/datasources/{id}/semantic-models/{rev}/validate | revisionId | {valid,errors} |
| POST /api/v1/datasources/{id}/query/prepare | question/tableNames/modelId | {reviewId?,risk,sqlHash,status} |
| GET /api/v1/query-reviews | status filters | reviewer scope 数组 |
| GET /api/v1/query-reviews/{id} | reviewId | 脱敏 review DTO；请求者或 reviewer 权限 |
| POST /api/v1/query-reviews/{id}/approve | decisionNote、approvedHash | review DTO/status；reviewer 权限 |
| POST /api/v1/query-reviews/{id}/reject | decisionNote | review DTO/status；reviewer 权限 |
| POST /api/v1/query-reviews/{id}/execute | idempotencyKey | query result DTO；仅 requester、APPROVED 且 approvedHash 匹配 |
| POST /api/v1/core/data-analysis/chat/stream | 扩展 AnalysisRequest 为 semanticModelId/reviewRequired | SSE table/chart/review-required |
| GET/POST /api/v1/datasources/{id}/business-connectors | connector config | DTO / 数组 |

现有 /datasources API 维持 envelope/数组；问数仍产出现有 table/chart SSE 事件。

row_filter typed predicate v1 语法仅允许逻辑节点 `{"and":[predicate,...]}`、`{"or":[predicate,...]}`、`{"not":predicate}` 与叶子 `{\"field\":\"<semanticFieldId>\",\"op\":\"...\",\"value\":...}`。field 必须解析到当前 semantic revision 中经 introspection/授权的物理列；允许 op 为 `eq,ne,gt,gte,lt,lte,in,not_in,contains,is_null`。value 只能是 `{\"literal\":{\"type\":\"STRING|INTEGER|NUMBER|BOOLEAN|DATE|DATETIME\",\"value\":...}}` 或 `{\"ref\":\"principal.userId|principal.orgId|principal.primaryDepartmentId|principal.departmentIds\"}`；`in/not_in` 的 literal 必须是同类型数组，`is_null` 不得带 value，null 只能用 `is_null`。gt/gte/lt/lte 只允许数字/DATE/DATETIME，contains 只允许 STRING，eq/ne 要求 value type 与物理列类型匹配；禁止隐式转换。

编译先把 semanticFieldId 映射成固定方言 AST identifier，再把 literal/principal ref 编成 bind parameter；AST 不能接收 SQL 字符串、函数、子查询、JSON path、注释或未映射列。`and/or` 至少 1 个子句，`not` 恰好 1 个；最大深度 8、最大节点 128、`in` 数组最多 100（配置上限），超出或未知字段/op/ref/type 即拒绝保存/执行。CUSTOM predicate 与 WS10 基础 scope predicate 以 AND 相交，用户传入过滤器只可进一步收窄。

query prepare 后若触发审核，executor 不执行 SQL，只存 canonical bind template、加密参数与其 hash。approve 只能批准 review 中的 `approvedHash`；execute 不接受客户端再次提交 SQL/参数，按服务端密文还原同一快照，重新校验当前 datasource/table/column/dept/user 权限、semantic revision、data-scope version 与 policyVersion；任何变化返回 `QUERY_APPROVAL_STALE` 并要求重新 prepare。执行幂等键唯一，重复请求复用同一执行记录/状态；查询结果仅响应给请求者，结果不进 review、audit、run event 或 Job payload。

### 关键设计决策
- 推荐：语义层叠加在物理 catalog 上，SQL 最终仍过 sqlglot policy；alternative 语义层取代目录会失去物理字段授权与兼容路径。
- 推荐：AST data scope+只读 DB 账号双层防御；alternative 只 DB 账号不能表达用户/部门列权限。
- 推荐：风险触发审核，低风险可直放；alternative 所有查询审批造成基本问数不可用。任何不确定风险按 pending。
- 推荐：WS9 connector 保持 AnalysisSource 契约，和 WS2 只共享安全 HTTP/credentials；alternative 把数据查询也注册成一般 agent tool 会绕过 SQL AST、行数、审核和 query audit。
- 推荐：驱动按真实需求顺序推进，由 owner 指定首个双驱动与客户环境；alternative 一次兼容所有国产库增加 driver 维护面。

### 失败语义
driver 缺失/未配置返回 ANALYSIS_DRIVER_UNAVAILABLE，不回退到 SQLite 或另一种方言。semantic mapping 引用未授权字段拒绝。data_scope 无法安全注入或审核服务不可用时拒绝执行；PENDING/REJECTED SQL 不执行。业务连接器仅读取允许 operation，返回超量/不匹配 schema 失败，不将截断数据当完整数据。

### 依赖
WS10 M1 department/data_scope；WS2 M3 outbound transport/credential；WS8 M5 先提供 quota/audit/model-route contracts 后 WS9 接入；WS11 审核/语义配置界面。依赖单向 WS10→WS9、WS2→WS9、WS8→WS9，不再反向要求 WS10。

### 验收标准
- SQL injection、DDL/DML、多语句、系统表、未授权列/表均拒绝；row predicates 经目标方言编译并使用 bind 参数。
- 语义别名/指标被转换为固定物理映射，未映射内容不猜表列。
- 高风险 query 先审核，未批准前 datasource 收不到 SQL；批准后只能由原 requester 通过 execute endpoint 触发，匹配 approvedHash 且重新校验当前权限/配置；审核参数密文仅服务端按权限解密，查询结果不落库。
- 每种 owner 选定信创 DB 有真实只读联调 passed 用例；未配置服务标 skip+原因，不算 passed。
- WS2 普通 tool operation 无法访问/导出 WS9 超出 data scope 的行列。

## WS10 组织部门、数据范围与外部身份

### 目标
在单组织现状上增加部门树、主体/角色数据范围与可选外部身份对接。先保证查询授权闭合，不把多租户作为默认范围。

### 一期接入点
- Organization/User/Role/Menu：backend/app/auth/entities.py:25-69；User 已有 dept_id，暂无 Department entity。
- Principal 目前含 kind/subject/org/user/grants/permissions：principal.py:6-14。
- resource_predicate 当前以组织+owner/ORG visibility 或 API Key 精确 grants 构造 SQL 谓词，未知 action false：policy.py:35-72。
- 知识检索 SQL 过滤后再逐条 authorize；FileService 也经 ResourceRef（knowledge/retrieval.py、files/service.py:14-22,155-178）。
- Menu seed 是后端 menu/component 配置（auth/seed.py:32-50,78-150）；不是仅前端硬编码。

### 新增内容与目标目录
- 新增 Department、部门 CRUD service/router、用户部门关联和 data scope resolver。
- 新增 backend/app/auth/oidc.py（目标模块，待新增）；如 owner 决定 LDAP 再加 adapter，SAML 不默认进入本期。
- 0012 只对当前已存在的 owner-scoped resources 加 nullable department_id：Agent、KnowledgeBase、Conversation、OSS、Datasource、MCP；不引用未来才创建的 Workspace、MediaTask、Workflow、Connector、SemanticModel 等表。Datasource 当前没有 owner_id，0012 同时加 nullable owner_id 并用 creator 回填（analysis/entities.py:16-35、datasources.py:79-90,127-160）；无法映射的记录必须显式管理员授权，不当作组织内全员可读。
- 后续 owner-scoped 新资源必须在自己的 create migration 带 department_id：WS1 prompt_template；WS2 openapi_connector/custom_tool/a2a_peer；WS3 workflow/workflow_template/run；WS4 media_task；WS6 memory；WS7 workspace/sandbox_execution；WS8 dept-scoped route/quota/cost-alert/content-policy/security-event；WS9 semantic_model/business_connector/query_review。child rows（revision、operation、embedding、workspace_file、query_execution、content_check）不重复加部门字段，必须 join 父资源并复用同一 resource predicate；不能独立按 org 列表读取。组织级配置的 department_id 可 NULL，但仅有 org-admin permission 可读写，NULL 不等于公开。
- 已有 `aigc_mcp` 当前按组织配置与 `aigc:mcp:list` 写权限管理，列入部门树后对该既有表新增 nullable department_id 并按现有管理员授权处理；二期不把 MCP 当作新的业务资源类型。
- resource_predicate 变成唯一列表过滤入口；scope ALL/DEPT/DEPT_AND_SUB/SELF/CUSTOM 在 SQL 查询层编译。

### 数据模型与迁移
- 0012 departments：org_id/name/code/parent_id/ancestor_path/status/audit；parent 同 org，禁止环。
- 0012 user_departments：user_id/department_id/is_primary；保留 users.dept_id 做兼容投影，历史非空值映射为 legacy department，再同步关联；不重复造 user dept 字段。
- 0012 aigc_data_scope_grant：org_id/subject_type(USER|ROLE)/subject_id/resource_kind/scope_type/custom_scope_json/audit。角色和主体可叠加，取权限交集/更严格结果。
- 0012 新增 `aigc_business_permission_map`：id/org_id/provider_key/local_permission/resource_kind/action/external_code/enabled/creator/time；一 org/provider/resource/action 唯一。新增 `ExternalAuthorizationProvider.check(principal,localPermission,resource)->ALLOW|DENY|INDETERMINATE`；只有 owner 选择已配置 provider 后接入。DENY/INDETERMINATE、timeout、同步版本过期均拒绝；OIDC 只负责身份，不自动视为业务权限同步。
- 0012 owner resources 增 department_id nullable；回填按 owner primary department，无法映射保留 NULL 且只允许 owner/self 访问，不能把 NULL 当 org-wide。Workspace/MediaTask 等未来表不得出现在 0012 DDL，必须各自创建时带 department_id。
- `users.dept_id` 是 `user_departments` 中 `is_primary=true` 的兼容投影：设置主部门、添加/删除 membership 必须同事务更新投影；最多一个 primary。无 primary 时 dept_id=NULL，DEPT/DEPT_AND_SUB 解析为空并拒绝。多部门成员的 DEPT 对所有 active memberships 形成 OR，DEPT_AND_SUB 对每个 membership 加全部 descendants 后去重；切换 primary 不更改 memberships 或旧资源 department_id。授权每次从 DB/current authz version 读取，不从旧 session claim 缓存部门范围。
- scope 算法：每个 scope 编译为 SQL predicate，最后与 org、资源 owner/visibility、action permission 一起 AND。ALL=当前 organization 内，不绕过资源 PRIVATE/owner；DEPT=department_id 位于用户所有 active membership；DEPT_AND_SUB=membership 与其子树的并集；SELF=owner_id/current principal；CUSTOM=自定义 typed filter。user grant 与 principal 所有 role grants 按 AND 取交集；CUSTOM 与 DEPT/DEPT_AND_SUB 继续 AND。没有任何 grant 时默认 SELF；NULL department 资源只对其 owner/self 可见。空集/不兼容谓词 fail closed。
- 只有 owner 选择外部身份后才新增 federated_identity：issuer+subject unique/local_user_id/provider/status/last_sync；不存 IdP token。JIT user 不授予默认管理角色。该表单独走 0022_federated_identity.py；owner 未选 IdP 时不建表、不挂 OIDC endpoint。

### 接口契约
- GET/POST/PUT/DELETE /api/v1/departments、/api/v1/departments/{id}、GET /api/v1/departments/tree。
- GET/PUT /api/v1/auth/users/{id}/departments 输入 departmentIds/primaryId。
- GET/PUT /api/v1/auth/roles/{id}/data-scopes 输入 resourceKind/scopeType/customScope。
- GET/PUT /api/v1/auth/business-permission-maps 配置 `providerKey,localPermission,resourceKind,action,externalCode,enabled`；实际读写前 authz service 按 map 调用 provider，API 不接收调用方自行声明的 allow。
- 如 owner 选定 IdP，才提供 GET /api/v1/auth/oidc/login 与 callback；callback 只建立本地 session，不直出 provider token。未选定时不挂空路由。
- 返回统一 envelope；list 是按 data scope 过滤后的数组。

### 关键设计决策
- 单组织+RBAC 已由 docs/01-design-decisions.md:47,93 的 Q3 确认，不是 owner 未决项；本期沿此事实做部门树/data scope，不扩为多租户。多租户需重新检查所有 org foreign keys 与 token 隔离，超出已确认范围。
- 推荐：统一 resource_predicate 生成 SQL 条件，列表和详情共用；alternative 取回后过滤会泄露 count/分页并形成漏网资源。
- 推荐：维持一期无管理员读取私有资源旁路；alternative 超管 bypass 破坏现有 fail-closed 原则。
- 推荐：外部身份采用 issuer+sub 绑定/JIT 最小角色；alternative 预导入增加运维负担但可在不允许 JIT 时使用。IdP 与既有业务权限 provider/permission code 需 owner 指定；未指定时仅使用现有本地 RBAC，业务映射禁用。
- 推荐：既有 dept_id 迁移为兼容 projection+membership，不直接设新 FK；alternative 强制回填非空会造成历史用户无法登录。

### 失败语义
空/未知 scope、坏树、重复主部门、跨 org department、未知用户、未映射外部角色均拒绝。所有列表在 SQL predicate 上限制；admin permission 不等于跨 owner read。OIDC issuer/audience/signature/state/nonce 任一校验失败拒绝登录；不把 email 单独当稳定身份键。

### 依赖
WS9 数据权限只依赖本 WS M1 scope resolver（不是反向依赖）；WS1/2/3/4/5/6/7/8 新资源逐项注册；WS11 组织治理页；外部 IdP/业务权限 provider 是可选集成。

### 验收标准
- SELF/DEPT/DEPT_AND_SUB/CUSTOM 各角色、用户与 API Key 做组合权限测试，列表总数和详情权限一致。
- 历史 dept_id 迁移前后可查且跨部门不可读；NULL department 不放大访问。
- 用户部门变更后资源列表立即改变；旧 session 不携带旧的过宽 grants。
- multi-role scope 逐项 AND、CUSTOM+DEPT 逐项 AND、ALL 不绕过 PRIVATE、无 primary/NULL department fail closed 均有矩阵测试；主部门切换在同一事务同步 users.dept_id，所有 memberships 继续用于部门范围。
- 外部业务 permission provider 的 ALLOW/DENY/INDETERMINATE、超时、过期映射分别验收；未选 provider 时使用本地 RBAC，不创建可被误认为已集成的空适配器。
- 未映射 IdP user/role 默认无管理权限；审计记录外部身份登录和映射变化。

## WS11 前端页面与 API 整合

### 目标
将 WS1–WS10 提供的能力接入现有 Vue/Vben/Naive 页面体系；每个页面使用真实 API 与菜单权限。WS11 是前端工作流，不重复实现后端领域规则。

### 一期接入点
- RequestClient envelope/auth：frontend/apps/langchat/src/api/request.ts:21-54,110-157。
- 动态路由从后端 menu 投影：backend/app/auth/menus.py:83-123、frontend/apps/langchat/src/router/access.ts:44-66。
- Chat API 与 SSE 解析在 frontend/apps/langchat/src/api/aigc/chat.ts:18-36,254-312,443-451。
- 当前 market 页见 WS1；image/OCR 页面源码存在但一期未暴露/未交付（docs/01-design-decisions.md:55、docs/02-extension-boundaries.md:24、docs/04-frontend-contracts.md:100）；views/studio/video/ 不存在。

### 新增页面/目录
- 更新 views/market/index.vue：三类 tabs、按类型创建入口、市场专用 API 和上架卡片。
- 新建 src/api/aigc/{prompt,workflow,memory,workspace,media,governance,organization}.ts（目标文件，待新增）。
- 新建 views/prompts/index.vue、views/workflows/editor/index.vue、views/memory/index.vue、views/workspace/index.vue、views/organization/departments/index.vue、views/studio/video/index.vue（目标页面，待新增）。
- 新增 `src/api/aigc/connectors.ts` 与 `views/extensions/connectors/index.vue`：列出/测试 OpenAPI operation、审批 operation side-effect、custom tools、A2A peers、版本化 Skill actions，并接现有 `/api/v1/aigc/mcp` MCP 服务 CRUD。
- 新增 `src/api/aigc/knowledge-processing.ts` 与 `views/knowledge/processing/index.vue`：编辑 retrieval profile、parser/OCR profile，提交 reparse 并通过有授权的 jobs API 查询状态/错误。
- 新增 `src/api/aigc/analysis-governance.ts`、`views/analysis/semantic-models/index.vue`、`views/analysis/query-reviews/index.vue`：语义模型编辑/校验、业务连接器配置、prepare→review→approve/reject→execute-approved 的审核闭环；审核者看脱敏 SQL template，不显示 bind literals 或 query result。
- 新增 `views/governance/cost-alerts/index.vue`、`views/governance/content-reviews/index.vue`、`views/governance/security-events/index.vue`：配置 cost alert、读取/标记站内通知、对 FLAG 条目审批/拒绝、检索脱敏安全审计。
- image-generation 与 OCR 页面源码不新建/重写；二期首次给菜单权限并接现有 image.ts 后端路径。视频页是唯一新增 studio media 页面。
- 工作流画布先限制 WS3 支持的节点类型，使用前端轻量画布交互；若采用新画布依赖，记录 license/lockfile/键盘与可访问性约束，不在实现中先扩成通用低代码平台。
- 改造 src/api/aigc/chat.ts 解析 workflow/media/artifact/review event；继续以 \n\n 分块再读 data 行；恢复时传 runId/seq。
- 在 auth seed 新增 menu/path/component/permission，用户角色菜单授权逐项列出。不能以页面能打开替代后端授权。

### 数据模型与迁移
前端无数据库迁移。菜单数据由 seed 控制；确保 rerun seed 幂等且不撤销管理员手工变更。API 型别与 PlatformDTO camelCase 对齐，平台接口先解 envelope 再给页面。

### 接口契约
页面分别消费 WS1 market/prompts、WS2 connector/MCP、WS3 workflow/run/events、WS5 retrieval-config/reparse/jobs、WS6 memory/settings、WS7 workspace/sandbox、WS8 quota/cost-alert/inbox/content-review/security-events、WS9 semantic/business connector/query-review execute、WS10 organization/permission-map APIs。图片/OCR 源码页面维持现有 image.ts 相对路径与字段，二期开放菜单；新增页面只调用各自的真实 API。所有 SSE 页面统一复用 chat stream parser 与 event union，不创建按页面复制的 EventSource parser。

### 关键设计决策
- 推荐：沿用后端菜单动态路由；alternative 前端硬编码会造成菜单权限与真实路由漂移。
- 推荐：市场保持数组与 appType 筛选；alternative 此时改分页 {items,total} 会破坏现有页面契约且无代码证据要求。
- 推荐：新增 video/workflow/memory/workspace/organization/prompts/connectors/knowledge-processing/analysis-review/governance pages，并复用源码已存在但一期未暴露的 image/OCR 页；alternative 重写图像/OCR 交互会重复实现并造成路径漂移。
- 推荐：扩展单一 CHAT_STREAM_EVENT 与 parser；alternative 每页私自解析导致终止、心跳、恢复行为不一致。
- 推荐：先按当前 vben + Vue + Naive UI 组件体系实现；alternative 引入完整低代码/新设计系统增加包与维护成本。

### 失败语义
后端 403/404 在 UI 显示无权/资源不存在，不保留缓存页面结果；schema/version 不匹配显示可定位错误，不吞掉 event。市场 tab query 失败显示 retry，不回退到管理列表以免泄露草稿。

### 依赖
各 backend API 稳定即持续并行，不等待 M7 才开工；workflow editor 等待 WS3 schema，memory/workspace 等待各域 API；WS10 菜单与 data scope。

### 验收标准
- pnpm --filter @vben/web-naive typecheck 与 build；Playwright 覆盖：market 三类/CHAT 创建/publish-unpublish；workflow validate/run/afterSeq replay/resume/approval；OpenAPI operation approval、A2A/custom tool、SkillVersion action 与 MCP CRUD；retrieval-config/reparse/job authorization；memory settings/clear；workspace artifact download/log permission；semantic model/query prepare-approve-execute stale hash；content FLAG review、cost alert/inbox read、security event scope、department/data-scope；image/OCR 源码页首次开放及 video job。
- 页面无硬编码 fixture 替代真实接口；无菜单用户不能访问页面或后端数据。
- Chat SSE 事件跨拆包、heartbeats、断线恢复、错误终态完整；原聊天消息/工具事件无回归。
- image/OCR 页面在二期菜单首次暴露后仍用原相对路径字符串，并与实际 /api/v1/... route 联通；交付记录明确这些页面源文件存在但不属于一期已交付能力。

## WS12 联调、品牌、培训、上线与维护交付

### 目标
形成可重复部署/升级/恢复/培训与真实联调验收材料。交付与实现同步维护，不能最后补空文档。

### 一期接入点
- 项目文档基线：docs/01-design-decisions.md、02-extension-boundaries.md、04-frontend-contracts.md、frontend-changes.md、integration-matrix.md、restore-report.md、capacity-report.md。
- 当前真实外部服务测试均带 external_service，缺变量则 skip 并解释原因（backend/tests/connectors/test_real_services.py:4-5,25-28,65-90）。
- 前端页面已有 frontend/apps/langchat/src/styles/index.scss:1-59；没有独立 brand token JSON。部署用 compose/env example。

### 新增内容与目标目录
- 更新 docs/integration-matrix.md：驱动版本、环境变量、真实 passed/skipped/blocked 分列；跳过不等于通过。
- 新增 docs/phase2-brand-tokens.json（目标文件，待新增）：color、typography、spacing、radius、darkMode、component aliases；映射为 CSS custom properties，组件只引用 token。
- 新增 frontend/apps/langchat/src/styles/brand-theme.css（待新增）；覆盖登录、工作台、市场三页面，优先复用现有布局/Naive 组件，不复制一套品牌组件库。
- 新增 docs/phase2-admin-guide.md、phase2-user-guide.md、phase2-developer-guide.md、phase2-upgrade-runbook.md（目标文件，待新增）。
- 新增 docs/phase2-customization-package.md（目标文件，待新增）：包含签字版需求清单/优先级与验收、架构/模块图、实体字段/权限矩阵、API/SSE 契约、可配置项/扩展点、第三方依赖与环境、数据迁移/回滚策略、部署/联调计划、里程碑/估算假设与风险/未决项；不是只有标题的需求记录。
- 培训交付：管理员（用户部门、权限、模型/成本/审核）、业务用户（市场应用、知识、记忆、工作区、产物）、开发者（workflow、connector、API/事件）；每角色一份步骤清单、演示脚本、验收检查表。
- 升级/恢复文档分别写清默认迁移单链 HEAD 0021（0012→…→0021）和 owner 选 IdP 后可选 0022（down_revision=0021）；运行 `alembic upgrade head` 时只包含部署配置选定的链。含备份恢复、checkpoint 数据、向量/OSS 一致性、容器镜像版本与 env 迁移。downgrade 只承诺 schema 可逆部分；数据变更的恢复使用备份或 forward fix，不默认重建库。
- 真实联调补齐已选定的模型、媒体、OCR、MinerU/Docling、信创 DB 与连接器环境；测试输出注明版本、时间、实际数据源和 skipped 理由。
- 更新容量与恢复报告：jobs worker 并发、沙箱资源、重型解析器、向量/检查点存储增长、保留策略。底稿提到的“约 3GiB”是预算假设；当前 capacity-report 测量环境有 7.653 GiB Docker 可用内存且未跑重型解析器，不能作为 Docling/MinerU 的已验部署上限（docs/capacity-report.md:3,19,21）。

### 数据模型与迁移
无新增运行期业务表。customization package、版本矩阵、token map、培训手册属于交付文档；所有配置例子不含真实凭据。

### 接口契约
以各 WS 当前 OpenAPI schema 导出的请求/响应和错误码作为手册素材；品牌 token 文件字段固定并附映射；integration matrix 每个 external_service 用例标记 PASS/SKIP/FAIL，记录 skip reason。

### 关键设计决策
- 推荐：CSS variables + token JSON；alternative 硬编码每页样式难以替换和暗色映射。
- 推荐：Markdown 指南 + 演示脚本 + 验收表；alternative 仅口头培训无法独立复用。
- 推荐：真实服务 passed 才算联调通过，skip 明示；alternative skip 即通过会隐藏没有环境的能力。
- 推荐：兼容矩阵、备份恢复和 forward fix；alternative 声称每个数据迁移都可无损 downgrade 不真实。

### 失败语义
环境缺失的真实服务测试状态是 SKIP/未验收，不得报告通过。安装/升级缺必需 secret、服务、迁移时停止并指出缺项；文档里的示例命令不得泄漏凭据或默认使用生产数据。

### 依赖
所有 WS 的接口、真实供应商、owner 品牌资产/培训范围/交付验收；从 M1 开始维护 integration matrix 与迁移日志。定制交付包由产品/业务/技术 owner 在 M8 接受。

### 验收标准
- 三角色手册按界面完成关键路径，脚本可复演；品牌 token 覆盖登录/工作台/market 和浅色/暗色。
- 全部真实联调逐项列 PASS/SKIP/FAIL 与环境版本；skip 有理由和 owner/外部前置项。
- 从当前 0011 数据备份演练升级到默认 HEAD 0021 并恢复；若选 IdP，再单独演练可选 0022；包含 media/workspace OSS、memory vector、checkpoints 和 Job 状态一致性。
- customization package 中每项已确认需求映射到实现 WS、migration/API、owner 和验收；未决项不得伪装已批准，产品/业务 owner 对需求边界签收。
- 部署指南区分默认轻量 compose 与可选 GPU/解析器/worker profile；容量记录来自真实测量。

## 3. 迁移与里程碑

### 3.1 迁移序列

所有 revision id 以当前 0011 为唯一父链，不建并行 heads；下列均是待新增文件。

| 迁移 | 工作流 | 主要内容 |
|---|---|---|
| 0012_departments_scopes.py | WS10 | departments/user_departments/data-scope grants/business-permission map；只改已存在 Agent/Knowledge/Conversation/OSS/Datasource/MCP 表，回填 owner+department_id；不得引用未来 Workspace/Media/Workflow/Connector/Semantic 表 |
| 0013_apps_prompts.py | WS1 | Agent app_type、模板与 immutable revisions |
| 0014_workflows_runs.py | WS3 | workflow/template revisions、Run.department_id/关系/状态、checkpoint refs 和锁定 saver DDL |
| 0015_connectors.py | WS2 | OpenAPI connector/operation、custom-tool、A2A peer、SkillVersion.actions_json |
| 0016_knowledge_processing.py | WS5 | parser fingerprints、检索配置、搜索索引 |
| 0017_memory.py | WS6 | memory/settings、embeddings、conversation summaries |
| 0018_governance.py | WS8 | route、quota/reservation、policy/check/review、security event、cost alert、通知 |
| 0019_analysis_semantics.py | WS9 | semantic revisions、query review/execution、datasource scope rules、business connectors |
| 0020_workspace_sandbox.py | WS7 | workspace、files、sandbox executions/log references |
| 0021_media_tasks.py | WS4 | 有 owner/department 权限的 media task |
| 0022_federated_identity.py | WS10（仅 owner 选择 IdP 时） | issuer/subject identity mapping；未选择则不新增此迁移 |

每个 revision id 以 0011 为唯一基线并按表中顺序串成单链：0012→0013→…→0021；0022 若启用，必须 down_revision=0021，否则默认数据库 HEAD=0021。0012 绝不新增或 ALTER 在 0018/0019/0020/0021 才创建的表；所有后建 owner-scoped resource 在自己的 CREATE TABLE DDL 中带 department_id。每个迁移需显式 upgrade/downgrade、索引/唯一约束、SQLite batch 模式；同步 entities 导入、migration integration tests、fixture。所有新外键先回填再启用非空/约束；旧资源 department_id 暂留 NULL 表示仅 owner/self-scope。

### 3.2 里程碑

| 里程碑 | 内容 | 依赖/并行 | 核心验收 |
|---|---|---|---|
| M1 权限与 CHAT 应用底座 | WS10 0012；WS1 0013；seed/market/prompt API | 不依赖 WS3；WORKFLOW/AGENTIC 创建/发布明确返回 WORKFLOW_REVISION_REQUIRED，等 M2 | 仅已存在资源部门回填，CHAT 创建/上下架及 scope |
| M2 Durable Run 与工作流 | WS3 0014、checkpoint、事件回放、validate/publish/resume/template | 只依赖 M1 身份/resource predicate；基础 workflow 不依赖 WS2/WS7/WS8；各扩展节点稍后注册 | worker 重启恢复、runId/seq SSE replay、图与事件 schema 校验 |
| M3 扩展连接器 | WS2 0015，ToolExecutionContext、A2A/OpenAPI/custom actions；接入现有 MCP | connector 管理可与 M2 schema 工作并行；运行期 tool node 依赖 M2，quota/moderation 由 M5 hook 接入 | operation审批、SSRF、credentials、permission、SkillVersion snapshot |
| M4 知识与记忆 | WS5 0016 + WS6 0017 | 两 WS 可并行；rerank/记忆 embedding 的 WS8 route 是可选增强，关闭时不阻断解析/RAG/记忆 API | OCR→分段→原 enqueue_index；settings、memory CRUD/擦除与 job handlers |
| M5 治理与问数 | WS8 0018 + WS9 0019 | WS8/9 可并行；WS9 只依赖 M1 scope resolver，business connector 可选复用 M3 transport；不反向依赖 WS10 | quota/content FLAG workflow/cost alert/inbox；SQL prepare→approve→execute、typed row policy |
| M6 工作空间与媒体 | WS7 0020 + WS4 0021 | 依赖 M2 durable jobs/events、M5 内容安全/配额 hook、WS5 OCR；前置集成依赖单向 | 容器隔离/产物、视频 job、首次开放已有图像/OCR 源码页联调 |
| M7 前端整合 | WS11 全部页面/API | 从 M1 持续并行；workflow editor 等 M2 schema；query review/settings/connector/governance pages 随 API contract | typecheck/build/E2E 覆盖每个新增页面核心路径及权限 |
| M8 交付验收 | WS12、全量回归、真实联调、恢复演练 | 各 WS 功能冻结；migration HEAD 0021，若选 IdP 则 0022 | passed/skipped 清单、customization package、操作手册、备份恢复与容量 |

关键路径：M1 → M2 → M3/M5 → M6；M1 → M4/M5；WS5/WS6 并行；WS11 和 WS12 从首个接口起持续推进。WS1 的 CHAT 路径在 M1 完成，WORKFLOW/AGENTIC 在 M2 后启用。多个实现分支可以并行开发，但 migration 只由集成负责人按 0012→0021 顺序串行合入单 head；不能按 workstream 并行合并导致迁移冲突或服务前置缺失。

## 4. 全局失败策略与安全验收门

| 边界 | 默认拒绝条件 | 允许降级的条件 |
|---|---|---|
| 身份/资源 | 未知资源、无主体、scope 为空、跨组织/部门 | 不允许 |
| model route/quota | 未声明 capability、无有效 price 且启用 cost quota、预占失败 | 仅 owner 明示的 route fallback |
| 内容安全 | 本地强制策略命中、policy store/check audit 不可用 | 外部审核 outage 的姿态由 owner 明确；决定前阻断 |
| 工具/连接器 | URL 不在 allowlist、无 credential、schema 不符、无 side-effect approval | optional tool 的远端错误只允许以 failed ToolResult 继续 |
| 知识 | parser 产物为空/坏、索引代际或 fingerprint 不匹配 | 只允许 retrieval profile 明确将某通道设为 optional |
| durable Run | checkpoint/job 不可用、schema 未知、principal 已失权 | 不退化到 InMemorySaver |
| 沙箱 | 容器隔离或 egress 限制缺失 | 不允许本机 subprocess fallback |
| 数据分析 | SQL policy/scope/review 不可用、表列不授权 | 不允许自动移除 where/列限制 |
| 真实集成 | 环境变量/真实实例缺失 | 状态 SKIP/未验收，不能报通过 |

## 5. 待 owner 决策清单（6 项）

本清单只保留产品/合规/采购/部署方向；阈值、driver version、egress host 清单、可计价字段及媒体大小限制由工程 spike 给默认参数。单组织、多用户、保留 RBAC 已由 docs/01-design-decisions.md:47,93 的 Q3 明确确认，不再当作开放问题。每项含未决默认行为，避免默认静默放行。

1. **首批外部系统集成范围**：是否接入外部 IdP 与业务 permission provider；若接入用哪个 IdP/provider；数据侧优先联调达梦、人大金仓、OceanBase 中哪些只读库。
   - 推荐 / 备选：一个 OIDC IdP + 一个明确业务权限 provider，并优先选择有真实环境的 1–2 个数据库；备选本期不接 IdP/provider/信创库，继续本地 RBAC 与现有数据库。
   - 影响（成本/合规/产品）：合规、客户覆盖、集成成本。
   - 受影响里程碑：M1、可选 0022、M5。
   - 最晚决策点：IdP 在 M1 auth schema 前；DB 在 M5 driver spike 前。
   - 未决时默认行为：不建 0022、不启用外部 permission map、不新增 driver，未知外部权限拒绝。驱动版本由 engineering spike/lockfile 固定。
2. **外部内容审核不可用时的姿态**：外部审核 timeout/outage 时是 BLOCK，还是进入 FLAG 人工复核队列。
   - 推荐 / 备选：BLOCK；备选 FLAG/PENDING_REVIEW，但仍扣留文本并阻止 tool/media side effect，绝不直接 ALLOW。
   - 影响（成本/合规/产品）：合规、可用性。
   - 受影响里程碑：M5。
   - 最晚决策点：M5 集成外部审核前。
   - 未决时默认行为：BLOCK。本地硬规则始终强制；score threshold 由 M5 工程校准 spike 决定。
3. **沙箱与独立 worker 部署方向**：是否在本期提供隔离代码执行，并在 Compose 采用受控容器与独立 job worker profile。
   - 推荐 / 备选：rootless container + 独立 worker；备选关闭代码执行，保留工作区/产物及安全的轻量任务。
   - 影响（成本/合规/产品）：安全、运维成本、容量。
   - 受影响里程碑：M2/M6。
   - 最晚决策点：M2 worker lifecycle 定型前。
   - 未决时默认行为：沙箱关闭、media/reparse/sandbox 重任务不派发，不能退回 API inline 执行。egress 目的清单由工程配置，默认空。
4. **模型/媒体计费与告警送达**：选定首批 image/video/moderation supplier、失败任务计费口径，并决定 cost alert 是否需要站内以外通知渠道。
   - 推荐 / 备选：按供应商实际账单字段结算，失败是否收费由 provider contract 对应，未知费用保留 UNKNOWN/reservation，告警默认站内 inbox；备选本期只开已有 chat/embedding，媒体禁用，外部邮件/IM 留后续。
   - 影响（成本/合规/产品）：采购预算、产品可用性、告警覆盖。
   - 受影响里程碑：M5/M6。
   - 最晚决策点：M6 媒体真实联调前。
   - 未决时默认行为：媒体生成关闭，未知收费不按 0，通知只进站内 inbox。provider 计价字段工程按真实响应映射，不要求 owner 设计数据库字段。
5. **数据保留、记忆隐私与擦除策略**：是否接受下方默认保留矩阵，或针对数据类型给更短/更长期限及组织共享例外。
   - 推荐 / 备选：记忆自动抽取关闭、用户 opt-in 后 PRIVATE、retentionDays=180；备选指定资源类型的 org/dept shared，并按合规政策设置期限。
   - 影响（成本/合规/产品）：隐私合规、存储成本、产品体验。
   - 受影响里程碑：M4–M6。
   - 最晚决策点：M4 memory/settings schema 与 M6 OSS/checkpoint 交付前。
   - 未决时默认行为：使用下方矩阵，不无限期保留。资源删除先即时 tombstone/禁止检索，再异步清 DB/vector/OSS/cache；备份只在 30 天轮转到期后物理消失，不能承诺即时回删旧备份。
6. **品牌与培训交付边界**：确认品牌资产、主题覆盖页面与培训是否需要定制录屏。
   - 推荐 / 备选：owner 提供 token/logo，覆盖登录、工作台、市场，并提供管理员/业务用户/开发者三份 Markdown 指南、演示脚本和验收表，不承诺录屏；备选全站视觉改造、录屏和现场培训，需单独确认范围与成本。
   - 影响（成本/合规/产品）：品牌一致性、交付工期、培训成本。
   - 受影响里程碑：M8。
   - 最晚决策点：M7 页面视觉冻结前。
   - 未决时默认行为：使用当前设计系统与已列的三角色文档，不引入定制品牌资产。

未配置 retentionDays 时 defaults 为：memory 180 天（自动抽取 off）；workspace/media/OSS artifact 90 天；terminal run_event 90 天；terminal checkpoint 7 天；model_call/security_event 365 天；backup 30 天。Setting 未配置即用默认值；`governance.retention.cleanup` 每日处理到期数据，安全审计在保留期内 append-only，过期删除同时写最小化清理摘要，不留正文/secret。workspace/media/记忆/向量/OSS 同时做逻辑删除和物理清理；backup 有界保留且到期淘汰。

实现（A2）：上述矩阵由 `backend/app/retention/cleanup.py` 的 `RetentionCleanupService` 以**物理硬删除**执行，由 Celery beat 每日触发 `langchat.retention_cleanup`（`app.jobs.celery_app.beat_schedule`，`beat` compose 服务），分页短事务并按子表→父表顺序删除（checkpoint 同时清理 saver 表与 `aigc_checkpoint_thread` 映射）。总开关 `LANGCHAT_RETENTION_ENABLED`（代码默认 false，生产 compose 默认 true），`LANGCHAT_RETENTION_DRY_RUN` 默认 false（true 时只统计不删）。`ORG` 共享记忆按本节组织共享例外跳过；外部对象存储未配置时跳过 OSS 并告警；backup 无本地制品表，仍只由外部基础设施轮转，不承诺即时物理回删。

## 6. 自我拷问记录（Grill Log）

| 自问 | 代码事实与来源 | 结论；为何不选另一个方案 |
|---|---|---|
| 图二三类应用是否要拆三套表？ | 单 Agent + immutable AgentRevision；agents/entities.py:10-34,65-81，market resource predicate agents/market.py:77-86 | 复用 Agent 加 appType；三个表会复制权限、统计、revision 与市场过滤。workflow definition 仍保存在独立 Workflow 域。 |
| 市场页是否已经消费市场 API？ | 页面 agentApi.list()、本地过滤 PUBLISHED；views/market/index.vue:45-68、api/aigc/agent.ts:29；后端专用路由 market.py:132-136 | 未消费；改用专用 marketApi。管理列表可能随未来字段/权限变化暴露非上架对象。 |
| 文本创作还要不要单独 API？ | 通用 chat request、Agent prompt 与 SSE 已覆盖自由文本；runtime/router.py:101-121、api/aigc/chat.ts:99-109,299-312 | 不增 route，模板提供可复用创作提示。单独 text API 会复制同一模型调用/计费/安全链。结构化文档编辑是独立产品需求再立项。 |
| 前端媒体路径究竟是什么？ | API 相对字符串在 image.ts:39-44；环境 baseURL /api；OCR image 为 data URL | FastAPI 挂载 /api/v1/image/... 才匹配实际请求；保持相对 /v1/image/... 不变。根路径 /v1/... 会与 /api base 不匹配，复数路径更不匹配。 |
| 能否重写 generation fencing 支持自动 reindex？ | enqueue_index 针对单文档创建 generation/fence/Job；激活退役逻辑 indexing.py:76-150,308-337 | 只加 parser/model fingerprint 扫描和自动调用；改切换算法会扩大已交付风险，且无法解决 parser 变更必须先重新分段的问题。 |
| MCP/Docker 是否可直接作为代码沙箱？ | MCP RemoteStdioEngine 启动受控 MCP image；tools/mcp_stdio.py:1-5,118-148 | 不能。独立脚本执行需独立 sandbox policy，否则会把 server command 和用户代码混成同一权限域。 |
| Run 是否现在能跨进程恢复？ | Graph 使用 InMemorySaver；请求 task 在 RunService 内创建；事件到 finalize 才存储；graph.py:14,210-218、service.py:319-369,467-480 | 不能。加 durable Job、Postgres saver 和增量事件落库；只加 resume endpoint 但不持久化状态是空接口。 |
| Job 是否已是生产级异步工作池？ | Celery 开关 false、inline true，默认单进程；settings.py:37-47、jobs/dispatch.py:1-6,30-54 | 可复用 lease/fence/job 数据模型，不把当前部署说成独立 worker；重型处理部署形态进容量决策。 |
| 当前 VectorStore 能否直接存 memory？ | VectorStore 构造依赖 IndexGeneration，向量映射 segment/document/content_revision；pgvector.py:60-68,117-184 | 不能直接复用；复用 backend 能力但建独立 memory namespace/schema，避免知识授权过滤与记忆主体过滤互相污染。 |
| 内容安全草案是否完整？ | 现有调用快照/usage 已有；无 content policy/审计动作表；Audit 是四个时间/actor 字段 | 新增输入、检索、工具、输出、媒体 gate 和 append-only audit。BLOCK/FLAG 可闭环；REWRITE 无变换与复检结果，首版移除。注入分类不是访问控制。 |
| WS9 connector 是不是 WS2 Tool？ | 问数当前经过 AnalysisService 的 query_data + validate_readonly_sql；analysis/service.py:49-73,389-411，sql_policy.py:97-159 | 不是。共享 HTTP 安全传输/credential，数据查询必须留在 DataSource/semantic/SQL policy；普通 Tool 不得绕过只读/范围/审核。 |
| 是否已有部门树/RBAC 可直接启用？ | users.dept_id 存在但无 Department；resource_predicate 只有 org/owner/visibility 与 API Key grants；auth/entities.py:30-42、policy.py:35-53 | 新建 Department/membership/scope grant，将旧 dept_id 映射；不重复加字段也不允许 admin 私有旁路。 |
| 迁移/目录计划是否按当前 repo？ | Alembic 0001–0011 与 entity imports；目标目录 filesystem 不存在；migrations/env.py:17-27 | 新迁移从 0012 开始；所有提及 workflows/a2a/workspace/memory/prompts/sandbox/media 均待创建；semantic 放已有 analysis 域的新文件。 |
| 空泛的 WS8/WS12 是否足以实施？ | integrations 有 external_service skip；样式只见 index.scss，未发现 token 文件；test_real_services.py:4-5,25-28 | 明确策略表、调用点、状态和错误；品牌 token schema、页面、三角色培训、升级恢复、PASS/SKIP/FAIL 标准已列。 |

## 7. 遗留不确定项

- 六个 owner 决策未得到回答，尤其审核服务失败姿态、沙箱部署、信创真实环境、媒体供应商和预算、记忆/品牌交付范围。
- A2A 实现须锁定 v1.0 的具体 SDK/spec revision；不要按 v0.3 的旧字段假定兼容。connector 支持 HTTP+JSON，不等于支持所有 A2A transports。
- LangGraph PostgresSaver 与 Alembic 的 DDL/version pin、异步连接池与 worker lifecycle 需在 WS3 技术 spike 中以锁文件中的确切版本核验；不能在业务代码上线前调用隐式 setup 建库。
- OCR data URL、视频大小、图片供应商上限和成本依赖 owner 的模型与部署约束；本文不虚构阈值。
- 信创驱动方言和字段类型必须由真实环境联调；无实例时只能列为未验收。
- 工作区/媒体/记忆与外部向量/OSS 的合规擦除和备份保留期需由 owner 明确，达到“逻辑不可检索”不自动等同于物理彻底擦除。
