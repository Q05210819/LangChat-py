# LangChat-py 二期（图二）实施方案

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
3. OCR 页发送 image data URL（views/studio/ocr/index.vue:38-51,72-76），不是服务端可访问的浏览器临时 URL。后端需解码并限制大小，不应抓取任意 URL。
4. 索引代际按文档创建：enqueue_index 接受一个 document_id、创建该文档的新代际并 fence 同文档仍在 building 的代际（backend/app/knowledge/indexing.py:76-150）。二期只补解析/embedding 变更检测与自动调度，完成解析后调用原函数；不改代际激活、退役和 fence 算法。
5. ToolDefinition 仅含 schema 与 executor（backend/app/tools/types.py:37-41），没有主体/权限上下文；工具注册器做 JSON Schema、超时、结果截断（backend/app/tools/registry.py:22-74），但不能据此声称新连接器已具备完整授权。二期须补带 Principal 的执行上下文、资源校验、出站策略和审计。
6. 迁移 HEAD 是 0011。现有 Job 有租约与围栏，但部署默认 celery_enabled=False、jobs_inline_worker=True；当前 JobDispatcher 只执行索引任务，默认 API 进程内并发 1（backend/app/settings.py:37-47、backend/app/jobs/dispatch.py:1-6,30-54）。不能把长期工作当作已具备独立 Celery worker 的事实。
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
- 复用 aigc_job 的 at-least-once、租约、attempt token、重试与 reconciler；handler 必须幂等并检查当前 attempt token。扩展 JobDispatcher 时按明确的 job kind 注册具体 handler，不创建“通用插件调度平台”。
- 长 Run 目前由请求进程创建 asyncio task，Graph 每次 build 使用 InMemorySaver，RunEventRow 在终结阶段写入；这些是进程内短运行模式，不满足重启后恢复（backend/app/runtime/service.py:319-369,467-480、backend/app/runtime/graph.py:14,210-218）。WS3 要在保留现有 SSE 接口的同时引入 durable job、持久化 checkpoint 与可回放事件。
- Redis/Celery 包虽在依赖中，但线上 compose 默认服务是单 API worker，Celery 开关默认关闭（backend/pyproject.toml:5-23、compose.yaml:4,30-72,109-128、settings.py:46-47）。部署是否改成 worker 服务需在容量/成本决策中明确；不能靠同步阻塞或进程内回调掩盖长任务失败。

### 1.4 安全边界

- D“安全策略”分三层，不能用内容审核代替访问控制或沙箱：
  1. 数据与身份安全：租户/部门/资源谓词、凭据加密、字段权限、审计、留存与擦除（WS8、WS9、WS10）。
  2. 模型输入输出安全：输入/输出/检索内容/工具参数的策略判定与注入防护（WS8）。检索片段和远端工具结果永远视为不可信数据，不得覆盖 system policy；模型给出的工具参数仍做 schema 与资源授权。
  3. 执行沙箱安全：代码、文件、进程、网络、资源和容器逃逸隔离（WS7）。内容审核不能作为允许执行代码或出站网络的依据。
- 默认不记录完整 prompt、凭据、查询结果或媒体原文；安全与内容审计记录 actor、run/request、策略版本、动作、类别、哈希或脱敏摘要。删除记忆/文件时检查向量、checkpoint、缓存与备份的保留边界。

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

### 数据模型与迁移
- 0013 aigc_agent.app_type，数据库约束只允许 CHAT/WORKFLOW/AGENTIC；历史行回填 CHAT。revision definition 写入 appType、workflowRevisionId、模板 ID/版本和实际提示词内容快照。
- 0013 新增 aigc_prompt_template：id/org/owner/name/category/visibility/status/current_revision_id/audit；aigc_prompt_template_revision：id/template_id/revision_no/schema_version/content/variables_json/creator/time，唯一约束 template_id+revision_no，只追加版本。
- 保持 PRIVATE/ORG 可见性和 DRAFT/ENABLED/PUBLISHED/DISABLED 状态两轴；只有明确 PUBLISHED 且可见的应用进入市场。

### 接口契约
| 方法与路径 | 入参 | 成功 data |
|---|---|---|
| GET /api/v1/market/agents?appType=CHAT | 可选 appType；省略时三类 | AgentDTO 数组，新增 appType |
| POST/GET/PUT/DELETE /api/v1/aigc/prompts | name/category/visibility/content/variables；更新创建新版本 | 模板 DTO / 数组 / true |
| GET /api/v1/aigc/prompts/{id}/revisions | id | revision 数组 |
| POST /api/v1/aigc/agents | 在现有 AgentInput 加 appType、workflowRevisionId、templateRevisionId | 保持既有 true；后续 GET 可见 |
| POST /api/v1/aigc/prompts/{id}/instantiate | 可选变量值、名称、appType | 创建应用 DTO；值经模板变量 schema 校验 |

平台端点使用统一 envelope。前端新增 market API 调用专用市场路由；不再请求通用 Agent 管理列表充当 market。

### 关键设计决策
- 推荐：复用 Agent 表并加判别列。它复用身份、市场、API Key、运行和资源授权；alternative 是三类应用分表，会复制列表/权限/市场统计与迁移逻辑。
- 推荐：市场 API 带 appType 查询，返回兼容数组。页面 tab 按需请求/过滤；alternative 是新增三套市场路由，会让客户端重复契约。
- 推荐：提示词模板只作为可复用资产，创建/发布时把内容和版本冻结进 AgentRevision。上游模板修改不改运行提示；alternative 是运行时动态引用模板，会让旧 revision 的行为随模板更新漂移。
- 推荐：status 与 visibility 独立，延续现状；alternative 单一状态会把组织共享误作市场上架。

### 失败语义
非法 appType/变量拒绝；模板/Agent 无权限返回 403 或统一隐藏式 404；未知 workflow revision 拒绝创建。market 只返回可见 PUBLISHED 资源。模板不可用不回退到默认系统提示词。

### 依赖
WS3 提供 workflow revision；WS10 统一数据范围；WS11 前端接入。

### 验收标准
- CHAT 历史 Agent 回填且行为不变；新类型 revision 可还原原始提示词与类型。
- 市场三个 tab 只出现授权可见的 PUBLISHED 项；DRAFT、PRIVATE、跨组织对象不可枚举。
- 模板变量缺失、额外变量、模板越权用例均拒绝；改模板不改变历史 revision。
- 前端提供三种按类型创建入口与模板实例化路径；空市场可按当前 tab 创建。

## WS2 扩展：A2A、HTTP/OpenAPI、定制技能与工具

### 目标
复用 ToolRegistry/RunEvent 边界，引入受控 A2A、HTTP/OpenAPI 与用户自定义 HTTP 工具。WS2 是模型调用动作工具；它不承担 WS9 的受限数据查询。

### 一期接入点
- backend/app/tools/types.py:16-41、registry.py:22-95：ToolCall、ToolResult、ToolDefinition、JSON Schema、超时、结果截断、冲突后缀。
- backend/app/tools/mcp.py:121-248：MCP 每 run session 与远端失败处理；runtime/service.py:325-340 每 run 打开/关闭。
- backend/app/runtime/graph.py:166-205：调用前后事件；工具失败成为模型可见的失败消息，不直接终止全 run。
- backend/app/auth/credentials.py:17-76：组织隔离、Fernet、key version 和留空保留凭据值。
- A2A 模块和 OpenAPI/custom connector 均不存在。

### 新增内容与目标目录
- 新增 backend/app/a2a/（目标目录，待创建）：Agent Card parser、A2A v1.0 HTTP+JSON client、协议错误映射。
- 在现有 backend/app/tools/ 待新增 HTTP/OpenAPI 适配器、执行上下文、凭据解析和 SSRF guard；在 backend/app/skills/ 扩展版本化 action 定义，执行时仍生成 ToolDefinition。
- connector base_url 与 OpenAPI spec 必须由用户显式登记；存规范快照，运行时不信任远端临时变更的 schema。
- 远端动作默认禁用副作用 operation；启用写入操作须单独权限、审批属性和审计，不能只凭“已安装 connector”自动授权。
- A2A 只实现 pinned HTTP+JSON binding 和必要的 card/message/task 操作，不宣称支持所有 transports/extensions。A2A v1.0 协议说明 Agent Card、版本头、HTTP task 路径，需按其当前 schema 解析（[官方 specification](https://a2a-protocol.org/latest/specification/)）。

### 数据模型与迁移
- 0015 aigc_openapi_connector：org/owner/name/base_url/spec_json/spec_hash/credential_id/allowed_operations_json/timeout/enabled/status/audit。
- 0015 aigc_custom_tool：org/owner/name/description/http_method/url_template/parameters_json/header_credential_refs/timeout/approval_required/enabled/audit。不可存明文 token。
- 0015 aigc_a2a_peer：org/owner/name/card_url/card_hash/protocol_version/interface_url/credential_id/allowed_skills_json/timeout/enabled/status/audit。
- connector discovery 或 OpenAPI schema 更新先显示 diff 并由用户确认新的 allowlist；不得自动扩大 operation 权限。
- Credential purpose 按 connector ID 绑定；删除 connector 时吊销/清理对应 credential。

### 接口契约
| 方法与路径 | 请求 | 成功 data |
|---|---|---|
| GET/POST /api/v1/aigc/connectors/openapi | baseUrl/spec、认证引用、operation allowlist | connector DTO / 数组 |
| POST /api/v1/aigc/connectors/openapi/{id}/discover | 无；只读取已配置 URL | operation schema 列表 |
| POST /api/v1/aigc/connectors/openapi/{id}/test | 可选 operationId | 可达性与安全摘要，不返回密钥 |
| GET/POST/PUT/DELETE /api/v1/aigc/custom-tools | method/url/parameters/credential refs/approvalRequired | DTO / 数组 / true |
| GET/POST/DELETE /api/v1/aigc/a2a/peers | cardUrl、认证引用、允许 skill | peer DTO / 数组 / true |
| POST /api/v1/aigc/a2a/peers/{id}/discover | 无 | Agent Card 摘要与 tool schema |

运行期所有 connector 都经 ToolExecutionContext（runId、Principal、工具 ID、审批状态、超时与 requestId）；每次调用重新校验资源授权。A2A HTTP 请求带 A2A-Version: 1.0，对非终态任务在预算内轮询；超时返回明确失败，不报告成功。默认不实现 push webhook。

### 关键设计决策
- 推荐：独立 a2a 域输出 ToolDefinition；alternative 放入 tools/a2a.py，文件少但会混淆协议解析、配置和执行生命周期。
- 推荐：按 operation 生成 schema、仅暴露显式 allowlist；alternative 是整份 OpenAPI 全开放，易暴露管理/写操作。
- 推荐：CredentialService 存密钥引用；alternative connector 内联加密字段，会绕开统一 key rotation 和凭据删除语义。
- 推荐：统一工具调用上下文。当前 ToolDefinition 没 Principal；若只让路由鉴权，运行内工具执行可能绕过当前资源授权。alternative 是每个 connector 自己注入身份检查，遗漏概率高、审计不一致。
- 推荐：远端单工具失败转 failed ToolResult 并继续对话，配置初始化失败记录 connector 失败；alternative 整个 Run 失败，降低可用性但适用于明确声明的 required tool。required 工具必须在 workflow 发布校验中标出。

### 失败语义
无效 schema、未授权 operation、DNS/IP 命中私网或回环地址、redirect 超出白名单、无凭据、TLS 失败均拒绝调用；不自动重定向、不退化到任意 URL。单个 optional tool 超时记录脱敏 tool.executed failed 事件；required tool 不可用则运行失败。输出 body 限长，异常不得回显 credential。

### 依赖
WS3 工具执行上下文与持久化 RunEvent；WS8 内容/副作用策略；WS10 资源权限；部署出口 allowlist。业务数据只读接入归 WS9。

### 验收标准
- OpenAPI 仅注册允许 operation，重复工具通过稳定命名解决；schema 参数错误在网络请求前拒绝。
- 覆盖 SSRF 私网/重定向/DNS 重绑、防止凭据泄露、TLS 错误、超时、大响应和重复调用。
- A2A Agent Card 无效/版本不支持/鉴权失败/任务未终态都有确定失败，不出现空成功结果。
- 每次工具调用含调用 ID、principal、tool ID 与 before/executed 事件；资源被撤销后下一次调用立即拒绝。

## WS3 工作流定义、Agentic、多 Agent 与持久恢复

### 目标
提供可版本化 DAG、发布前结构校验、可执行图、受预算约束的 Agentic loop、多 Agent 委派、人工中断/恢复和可靠 SSE 回放。

### 一期接入点
- backend/app/runtime/graph.py:14-16,80-218：retrieve→model→tool 单图，当前 InMemorySaver。
- backend/app/runtime/service.py:134-157,319-369,467-480：准入、请求进程内执行、终态写入、终结时落 RunEventRow。
- backend/app/runtime/entities.py:75-132：Run/RunEventRow；backend/app/jobs/entities.py:10-33：有租约的 Job。
- Agent revision 位于 backend/app/agents/entities.py:65-81；当前 backend/app/main.py:61-88 启停任务和打断 stale runs。

### 新增内容与目标目录
- 新增 backend/app/workflows/（目标目录，待创建）：entities/schemas/纯函数 validator/service/router/compiler。
- 工作流 JSON schema v1：schemaVersion、typed nodes、edges、variables、版本化 config。首版节点限制为 start/end/model/retrieve/tool/condition/subAgent/approval；condition 采用白名单比较运算，不运行任意 Python/SQL。
- 发布校验：无环；单一入口/至少一个出口；边两端/端口存在；类型可传递；引用模型/知识/工具经授权且可达；节点数/边数/loop 上限由 Settings 定义；错误返回 JSON path+code+message。
- Agentic loop 与多 Agent 均走 RunService、同一 Principal、预算和事件通道。子 Agent 有 parent_run_id；子调用不能拓宽知识库/文件/工具 grants。
- 长 Run 转为 Job kind=run.execute；API 端通过 DB 事件订阅/回放 SSE；checkpoint 记录图状态。Tool side effect 完成后采用幂等键，避免恢复时重复执行。
- Postgres checkpoint 使用 LangGraph 官方 langgraph-checkpoint-postgres saver，不自造序列化格式；作为新依赖加入 uv lock。0014 的 Alembic 显式迁移跟随锁定 saver 版本的 DDL，应用不在启动时调用建表 setup。检查点反序列化仅允许显式安全类型；设置保留期与清理任务。其生产持久化能力及安装方式见[官方仓库说明](https://github.com/langchain-ai/langgraph/tree/main/libs/checkpoint-postgres)。

### 数据模型与迁移
- 0014 aigc_workflow：org/owner/name/description/status/visibility/current_revision_id/audit。
- 0014 aigc_workflow_revision：workflow_id/revision_no/schema_version/definition_json/creator/time，唯一 workflow_id+revision_no、不可变。
- 0014 扩展 aigc_run：workflow_revision_id nullable、parent_run_id nullable、checkpoint_thread_id、resume_state；为历史行保持 nullable。
- 0014 aigc_run_checkpoint_ref：run_id、checkpoint_id、namespace、schema_version、updated_at；LangGraph 原生 checkpoint/blob/write tables 按固定包版本显式纳入迁移。
- 0014 aigc_run_event 的事件仍 append-only，run+seq 唯一。RunService 改为流式持久化/有界批量 flush 后才允许向 SSE 回放，终态继续使用现有条件 UPDATE。

### 接口契约
| 方法与路径 | 请求 | 成功 data |
|---|---|---|
| GET/POST /api/v1/aigc/workflows | name/description/definition/visibility | DTO / 数组 |
| GET/PUT/DELETE /api/v1/aigc/workflows/{id} | PUT 保存新 revision | DTO / true |
| POST /api/v1/aigc/workflows/{id}/validate | revision 或草稿 definition | {valid, errors:[{path,code,message}]} |
| POST /api/v1/aigc/workflows/{id}/publish | revisionId | {status,revisionId} |
| POST /api/v1/aigc/workflows/{id}/test-runs | variables、conversationId? | 标准 Run DTO/SSE |
| GET /api/v1/aigc/runs/{id} | runId | status、step、error、checkpoint time |
| POST /api/v1/aigc/runs/{id}/resume | resumeValues | Run DTO/SSE |
| POST /api/v1/aigc/runs/{id}/cancel | 无 | true |

聊天入口维持现有 /api/v1/chat/completions，AgentRevision 的 appType 决定执行器。事件新增 workflow.node.started/completed、approval.required、run.interrupted，经统一 SSE adapter，事件 schemaVersion 不改现有类型含义。

### 关键设计决策
- 推荐：revision 存不可变 JSON DAG；alternative 节点/边关系表利于局部查询，却增加 schema/编辑事务和版本一致性复杂度，执行时仍需组图。
- 推荐：保存/发布前纯函数校验；alternative 运行时校验会让用户先发布后收到执行期坏图错误。
- 推荐：官方 PostgresSaver + Alembic 管理其 pinned DDL；alternative 自写 checkpoint serializer 需承担 LangGraph 格式兼容、恢复和安全反序列化。前者引入依赖并要求升级时检查包 migration；由于主库是 PostgreSQL，它比仅 InMemorySaver 更符合 durable-run 目标。
- 推荐：层级委派、共享预算、子 Run 独立事件但可关联 parent；alternative 平级事件总线难以表达权限、取消传播和成本归属。
- 推荐：checkpoint 保存节点状态，但已完成外部副作用以幂等键去重；checkpoint 本身不能让外部 HTTP/MCP 操作自动变成 exactly-once。

### 失败语义
发布拒绝任意代码节点、环、坏引用和无权限资源。生产 saver/DB 不可用则拒绝启动 durable run，不回退 InMemorySaver。预算/步数/时限到达时触发一个终态，不继续调用模型。恢复前校验 owner、run status 和 checkpoint schema；旧 schema 无转换器则终止为明确错误，不猜测恢复。

### 依赖
WS10 所有权/范围；WS1 appType；WS2 工具上下文；WS8 quota；WS7 工作空间、长任务。WS11 编辑器依赖 validate/run API。

### 验收标准
- 环、缺端口、未知节点、类型冲突、越权工具/知识引用被 validator 定位到 JSON path。
- workflow revision 发布后不能被修改；运行记录固定 revision。
- 人工中断后 API worker 重启再恢复，事件 seq 连续且副作用不重复。
- parent/child run 共享 principal 与 quota，子 run 取消/失败会向 parent 发终态事件。
- SSE 中断后通过事件 API 按 runId、seq 续读，不能在运行结束前丢失事件。

## WS4 图像、OCR、视频与文本创作

### 目标
保留一期图像/OCR 前端页，补后端图像与 OCR 路由、新增视频页/API/异步 job；文本创作由现有标准聊天+Agent/提示词模板承载，不新增文本生成路由。

### 一期接入点
- 图片 API 的相对路径、请求结果字段见 frontend/apps/langchat/src/api/aigc/image.ts:6-44；图片页面已存在：views/studio/image-generation/index.vue:15,100-118。
- OCR 页面已存在：views/studio/ocr/index.vue:17,38-51,60-80；OCR payload 为 data URL image、modelId、prompt，result.text。
- 开发/生产 baseURL /api：frontend/apps/langchat/.env.development:7、.env.production:4；目前 backend/app/main.py:97-111 没有 media router；后端 media/ 与前端 video 页面目标均不存在。
- 文本标准入口 backend/app/runtime/router.py:101-121，前端 src/api/aigc/chat.ts:99-109,299-312。

### 新增内容与目标目录
- 新增 backend/app/media/（目标目录，待创建）：media adapter、图像服务、OCR bridge、视频 task service/router。
- 新增前端 frontend/apps/langchat/src/api/aigc/video.ts、views/studio/video/index.vue、media 事件类型（均待新增）。不重建 image-generation/、ocr/。
- 图像生成维持前端相对路径 /v1/image/generate；后端实际注册 /api/v1/image/generate。OCR 同理 /v1/image/recognition → /api/v1/image/recognition。二者都不使用 /v1/images/generations。
- POST /api/v1/image/generate 同步返回前端已有 base64Data/revisedPrompt/url 字段；优先把图片放入 OSS 并返回短期授权 URL，若返回 base64 则限长。
- POST /api/v1/image/recognition 保持现有 image/modelId/prompt 请求和 text 响应；只接受受限 data URL/base64，禁服务端 fetch 任意 URL。
- POST /api/v1/video/generate 创建 durable media job；GET /api/v1/media/tasks/{taskId} 返回状态/进度/产物文件 ID/授权下载 URL。job 完成发 media.generated 事件；视频页面轮询或续订阅。

### 数据模型与迁移
- 0019 aigc_media_task：org/owner/run_id nullable/job_id/provider/model/status/request_snapshot/redacted_prompt_hash/result_file_id/error_code/created_at/finished_at。
- 通用 aigc_job 只存 job 处理输入的受限 JSON 和任务状态；aigc_media_task 提供 owner 级授权和公开状态，不把大文件塞进 job payload。
- OSS resource_kind=media_task、resource_id=task_id；生成图像或视频失败不登记成功产物。
- 模型适配层增加独立 MediaAdapter capability；现有 ModelAdapter 只声明 stream/embed，不能假定已支持图像/视频生成（backend/app/models/adapters.py:70-80）。

### 关键设计决策
- 推荐：图像/OCR同步，视频异步，保持当前图片页面立即消费 ImageGenerationResult；alternative 全部异步需要重写已交付图片页轮询状态。
- 推荐：复用 OSS 与签名下载；alternative 单独产物存储增加权限和生命周期实现。
- 推荐：文本生成仅使用 chat，因为 chat 已接收自由用户消息与 Agent system prompt；提示词库提供文案模板。alternative 新建 /text/generate 重复模型调用和权限/计费路径；只有需要强结构化文档编辑器时再立独立 API。
- 推荐：OCR 后端解析 image data URL；alternative 改页面先上传 fileId 更适合大图，但会改变既有页面交互。首版沿用现状并用后端字节上限限制。
- 图像/视频供应商、模型能力、价格快照与失败计费口径由 owner 决定，不把聊天模型自动当媒体模型。

### 失败语义
路由不存在/能力未声明/owner 未选供应商时明确 4xx/503；供应商鉴权、超时、限流映射为稳定错误，不返回伪造 URL。OCR 无法解析时返回失败，不返回空 text 作为成功。视频任务有单一终态，重试使用 job attempt fence；安全检查失败不保存/分发产物。

### 依赖
WS8 媒体策略/配额/计费；WS7 OSS、产物和 durable job；WS5 OCR parser 共享抽象；WS11 video 页。

### 验收标准
- 浏览器网络请求实际为 /api/v1/image/generate 和 /api/v1/image/recognition，前端相对路径字符串原样保留；无 /v1/images/generations。
- 图片页生成后能显示并下载 OSS 产物；OCR 接受当前 data URL，超限/坏 base64/恶意媒体类型拒绝。
- 视频 job 可从 queued 到单一终态，重复任务不会登记多份成功产物；权限检查覆盖轮询和下载。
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
- 0016 扩展 aigc_knowledge：retrieval_config_json（hybrid 开关、RRF 参数、reranker model/config）；aigc_docs 增 parser_fingerprint、last_parsed_fingerprint。
- 0016 新增 aigc_segment_search：segment_id/knowledge_id/document_id/content_revision/search_text；PostgreSQL 建 GIN tsvector 索引。SQLite 集成测试使用确定性的 lexical adapter，不伪称跑过 PG 全文检索。
- embedding generation 继续沿用现有 aigc_index_generation 与 enqueue_index。parser 变更先更新 segment content_revision，再排新索引代际。

### 接口契约
- 不更改已有文档上传、分段编辑、向量化任务契约；通过新增 PUT /api/v1/aigc/knowledge/{id}/retrieval-config 更新检索设置。
- 新增 POST /api/v1/aigc/docs/{id}/reparse 请求 {parserProfile,ocrProfile}，响应 {jobId,status}。
- 新增 GET /api/v1/aigc/jobs/{id} 统一查询 reparse/index 任务状态；沿用 envelope。
- 内部 RetrievalService 输入 knowledgeIds/query/topK/profile，输出既有引用结构并附 retrievalSource=vector|keyword|hybrid 与 score 元信息。

### 关键设计决策
- 推荐：解析器进程/容器独立 HTTP，且镜像可选；alternative 进程内嵌重型依赖提高启动和内存开销。
- 推荐：RRF 作为确定性默认；alternative 学习融合需要标注数据与持续评估。
- 推荐：rerank 默认关闭、按知识库配置；alternative 全局默认开启会增加延迟、费用和敏感数据外发。
- 推荐：parser 与 embedding fingerprint 分开追踪；alternative 仅检查 embedding 无法发现 parser 变更造成的段内容陈旧。
- 推荐：变更检测只触发重解析/重新入队，索引代际仍由旧 enqueue_index 管理；alternative 重写切换算法扩大风险且违反一期已交付边界。
- OCR 属于文档解析前置阶段，媒体 OCR API 可复用 parser/OCR adapter；检索与 OCR 页面接口不互相耦合。

### 失败语义
解析器/模型版本不可用时文档状态标 FAILED 并记录原因，不生成空文本索引；OCR 服务失败不静默退回空文本。RRF 任一必要通道失败时按该知识库显式 retrieval profile 决定，默认请求配置的全部通道、任一不可用则返回明确检索失败；reranker 仅在 profile 标为 optional 时允许跳过并写事件。版本不匹配/旧 worker 仍受原 generation fence 约束。

### 依赖
WS4 共用 OCR adapter；WS8 模型路由/预算；WS3 的 RAG 节点不需知道检索实现变化；WS12 部署镜像和内存验收。

### 验收标准
- 解析器/embedding 配置变化能找到 dirty 文档，完成解析后各调用现有 enqueue_index；旧 generation fence 回归保持。
- 扫描 PDF 测试能 OCR 后形成 segment 并检索引用；普通文本路径不额外触发 OCR。
- hybrid 检索候选均通过知识库授权过滤，RRF 排序可复现；reranker 开关与失败策略覆盖。
- 各解析引擎缺配置、超时、坏输出都有可见失败状态，不以空文档成功。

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
- 0017 aigc_memory：org/owner/scope(PRIVATE|ORG)/kind(FACT|PREFERENCE|SUMMARY)/content/source_message_id nullable/confidence/status/expires_at/metadata_json/audit。
- 0017 aigc_memory_embedding：memory_id/model_fingerprint/dimension/embedding 或 store reference/index status。当前 VectorStore 绑定 KnowledgeSegment 与 IndexGeneration，不能直接将 memory 当 segment 使用；为 memory 建独立命名空间和过滤器，不改知识代际。
- 0017 aigc_conversation_summary：conversation_id/source_seq_range/summary/schema_version/status/updated_at，按 conversation 与 sequence 唯一/可替换。
- 删除先写 tombstone，检索立即排除，再由清理 job 删除向量/缓存；审计仅记操作元数据，不保留被擦除正文。

### 接口契约
| 方法与路径 | 请求 | data |
|---|---|---|
| GET /api/v1/aigc/memory | kind/scope/status | 当前 principal 可访问 DTO 数组 |
| GET/PUT/DELETE /api/v1/aigc/memory/{id} | PUT content/status | DTO / true |
| POST /api/v1/aigc/memory/{id}/confirm | confirm | DTO |
| POST /api/v1/aigc/memory/clear | 当前 principal 的 filter/scope | {deletedCount,cleanupJobId} |
| PUT /api/v1/aigc/memory/settings | enabled、scope、retentionDays | settings DTO |

### 关键设计决策
- 推荐：元数据关系表+单独向量 namespace；alternative 仅关系库关键词检索成本低但召回较弱；不能假装现有知识 VectorStore 可直接复用。
- 推荐：默认私有、用户 opt-in 后抽取、可见可删；alternative 默认自动跨会话写入有隐私和错误记忆风险。
- 推荐：摘要是上下文压缩，不覆盖/删除历史消息；alternative 固定轮数截断丢失长期事实且不能审计摘要来源。
- 记忆共享与保留期须 owner 决策；owner 未确认前默认关闭自动记忆写入。

### 失败语义
无权主体永远不能读写他人记忆；向量索引失效不得回退到跨组织搜索。记忆查询服务错误时不把未授权或陈旧数据放入 prompt。删除请求先阻止继续检索，向量清理失败保持 tombstone 并告警，不能报“彻底删除成功”。

### 依赖
WS5 向量配置与检索 adapter；WS8 模型预算和安全扫描；WS10 owner/dept predicate；WS11 记忆页面。

### 验收标准
- 用户开启前不自动持久化候选；确认后可在记忆页查看来源并编辑/删除。
- 摘要边界记录 source seq，模型上下文含 summary+recent，token 不超过 RunContext 预算。
- 删除后立即无法检索，向量清理重试后确认无残留；API Key principal 不获得跨用户 memory grants。
- 记忆 prompt injection 内容按不可信片段处理，不能改变 system instructions。

## WS7 沙箱执行、产物、工作空间与长期任务

### 目标
提供 conversation 工作空间、隔离代码执行、产物管理、长任务与安全下载。执行边界和数据边界必须分开验收。

### 一期接入点
- OSS aigc_oss、资源授权和签名 URL：backend/app/files/entities.py:10-25、files/service.py:50-98,113-178,192-208、files/router.py:12,35-78。
- 工具执行边界：backend/app/tools/registry.py:45-74。
- RemoteStdioEngine Docker 是 MCP server 的启动执行器，并非任意代码沙箱：backend/app/tools/mcp_stdio.py:1-5,118-148,167-190。
- 现有 Run 在 app worker 中执行并在 stale 时打断；generic Job 有 fenced lease（runtime/service.py:319-369、jobs/entities.py:10-33）。

### 新增内容与目标目录
- 新增 backend/app/workspace/、backend/app/sandbox/（目标目录，待创建）。
- 沙箱仅允许运行受限 Python 脚本；以容器运行、rootless、非 privileged、只读根文件系统、临时工作区、drop capabilities、seccomp、CPU/memory/PID/time/disk/output 上限。不得挂载 Docker socket、宿主工作目录或持久 credential。
- egress 默认关闭；allowlist 按目的域和端口配置，DNS/IP 做二次解析校验。容器创建失败则 503，生产不回退本机 subprocess。
- 工具生成文件先上传 OSS，再创建 workspace file/artifact 记录，Run 发 artifact.created；只给经过对象授权的签名 URL。
- workspace 绑定 conversation，文件树只呈现逻辑文件，不暴露 object_key 或服务器路径。长期 Run 由 WS3 durable run 管理，非模型任务用 Job handler。

### 数据模型与迁移
- 0018 aigc_workspace：org/owner/conversation_id/name/status/audit。
- 0018 aigc_workspace_file：workspace_id/oss_id/path/name/media_type/size/kind(INPUT|ARTIFACT)/run_id/created_by/create_time；path 唯一限制于 workspace；OSS 资源类型绑定 workspace。
- 0018 aigc_sandbox_execution：org/owner/workspace_id/run_id/job_id/image_profile/status/resource_limits_json/exit_code/error_code/start/end/time。镜像必须来自 allowlist，不在 DB 中接收任意镜像或 command。
- aigc_job handler kind sandbox.exec；调用授权从 workspace 与执行者重新计算。

### 接口契约
| 方法与路径 | 请求 | data |
|---|---|---|
| GET/POST /api/v1/aigc/workspaces | conversationId/name | DTO / 数组 |
| GET /api/v1/aigc/workspaces/{id}/files | pathPrefix? | 受授权的文件数组 |
| POST /api/v1/aigc/workspaces/{id}/files | 文件上传或已有 OSS fileId | workspace file DTO |
| DELETE /api/v1/aigc/workspaces/{id}/files/{fileId} | fileId | true |
| POST /api/v1/aigc/sandbox/execute | workspaceId/language/python/script/inputFileIds | {executionId,jobId,status} |
| GET /api/v1/aigc/sandbox/executions/{id} | id | status、bounded logs、artifact IDs |

SSE 事件 artifact.created 只引用 resource ID、文件名、mime type；不在 event payload 放私有内容。

### 关键设计决策
- 推荐：容器隔离并默认无网；alternative 本地进程只用于开发，但它无法成为生产 fail-safe，不能以 feature flag 绕过容器隔离。
- 推荐：artifact 就是 OSS 对象，workspace file 是授权逻辑关系；alternative 独立对象存储重复实现生命周期与签名。
- 推荐：workspace 隶属 conversation；alternative 独立顶层会话会使跨会话文件授权难以推导。
- 推荐：Job 执行长任务、SSE 负责订阅；alternative 占用 HTTP 长连接无法在 API 重启后续传。

### 失败语义
Docker、seccomp、资源上限或 egress 限制缺失即拒绝执行；脚本超时/超内存/输出超限杀掉容器并产生 FAILED/TIMEOUT 终态。用户不能通过路径遍历读取其他 workspace；OSS URL 过期/撤销后拒绝访问。不得把容器安全失败降级成本机执行。

### 依赖
WS3 durable jobs/checkpoint/event replay；WS10 权限；WS8 工具预算/安全审计；WS4 媒体产物复用 OSS；owner 确认容器能力与网络策略。

### 验收标准
- 容器内不能访问宿主文件、Docker socket、未授权网络；CPU/内存/time/output 触顶都被强制终止。
- 不同 owner/部门 workspace、OSS 文件和 sandbox execution 无法互读。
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
- 0020 aigc_model_route：org/scene/capability/primary_model_id/fallback_model_ids_json/enabled/audit。
- 0020 aigc_quota：subject_type(PRINCIPAL|ORG)/subject_id/window_kind/window_start?/token_limit/cost_limit/action(BLOCK|ROUTE)/enabled/audit。
- 0020 aigc_quota_reservation：quota_id/run_id/idempotency_key/reserved_tokens/reserved_amount/actual_tokens/actual_amount/status/unknown_usage/create_time；run+quota 唯一，保证重复 finalize 不重复扣费。
- 0020 aigc_cost_alert 与 aigc_cost_alert_event：阈值/周期/通知目标引用、触发时的金额快照和去重键。初始只支持站内通知，SMTP/外部通知等 owner 指定后再增。
- 0020 aigc_content_policy：id/org/name/scope(INPUT|RETRIEVAL|TOOL|OUTPUT|MEDIA)/category/action(BLOCK|FLAG)/threshold/enabled/version/audit。
- 0020 aigc_content_check：run/message/policy/direction/category/score/action/provider/status/content_hash/redacted_excerpt/time；不存全文。
- 0020 aigc_security_event：append-only actor/org/resource/action/decision/requestId/runId/policyVersion/redacted metadata/time。

### 接口契约
| 方法与路径 | 请求 | data |
|---|---|---|
| GET/POST/PUT /api/v1/aigc/model-routes | scene/capability/primary/fallbacks | DTO / 数组 / true |
| GET/POST/PUT/DELETE /api/v1/aigc/quotas | subject/window/tokenLimit/costLimit/action | DTO / 数组 / true |
| GET /api/v1/aigc/usage/quotas | 当前 principal | 使用量/预占/未知量 |
| GET/POST/PUT /api/v1/aigc/content-policies | scope/category/action/threshold | DTO / 数组 / true |
| GET /api/v1/aigc/security-events | 时间/actor/resource/action filters | 权限范围内数组 |
| 内部 ContentSafetyService | text/direction/principal/runId | {decision,categories,scores,policyVersion,redactedText?} |

外部检查失败 posture 由 owner 决定；未决前安全策略不能默认为放行。若选 fail-open，只能对非强制外部分类器降级并记录 event；本地强制规则、权限检查、审计写入和 schema 校验仍 fail closed。

### 关键设计决策
- 推荐：tokens+金额双计，按主体与组织取严；alternative 仅 token 无法限制高价模型使用。
- 推荐：预占+结束结算；alternative 结束时才扣费可能在并发时超预算。
- 推荐：仅按已配置主/备顺序回退，unknown provider/capability fail closed；alternative 任意模型 fallback 可能换供应商泄露数据或越预算。
- 推荐：content policy 首版 BLOCK/FLAG；底稿的 REWRITE 没有变换结果和复检协议；alternative 是新增 transformer、replacement_text 与二次完整审核，成本和逃逸面更大。
- 推荐：category/direction 各自校准阈值；0.8/0.5 仅是草案示例，不同模型 score 不可直接横比。alternative 单阈值实现简单但误杀和漏检更不可控。
- 推荐：策略表/检查表+追加安全事件，不保存原文；alternative 记录完整 prompt/debug body 便于排障却造成敏感信息副本。

### 失败语义
策略存储/权限服务不可用时拒绝受保护动作；模型 route 无可用且已授权 provider 返回明确错误。quota 的成本上限启用但缺价格快照时不接收调用；未知 usage 标 UNKNOWN 并保留 reservation/人工 reconciliation，不能按零释放超支额度。外部审核 outage 依据 owner 决定策略；未决状态按阻断处理。审计写入失败时拒绝敏感 side effect。

### 依赖
WS3 Run admission 与事件；WS4 媒体；WS9 问数；WS2 工具执行；WS10 数据范围；WS11 管理页面；owner 指定 moderation/provider/预算。

### 验收标准
- 并发 quota reservation 不超额；结算重复执行幂等；未知 token/cost 不变成零。
- route fallback 只走明确模型，测试未声明 vision/embedding/tool capability 时拒绝。
- 输入、检索、工具和输出均验证策略调用点；输出检查发生在最终输出可见前；BLOCK 不产生下游 tool/media effect。
- 审计事件只存脱敏元数据；策略变更、检查失败、拒绝、人工放行均能按 requestId/runId 查询。
- 外部审核 fail-open/fail-closed 两种 owner 决策均有明确测试与监控。

## WS9 智能问数：信创驱动、语义层、审核、数据权限与业务连接器

### 目标
扩展既有只读 SQL 问数为受策略保护的企业查询；支持选定信创数据库、指标语义、按风险审核和数据级权限。

### 一期接入点
- 数据源实体/接口：backend/app/analysis/entities.py:16-35、router.py:28-31,42-112,131-140。
- 当前 driver allowlist 为 PostgreSQL/MySQL/Oracle/SQL Server/SQLite：drivers.py:19-28,61-121。
- SQL AST 允许 SELECT/WITH、单语句与明确表：sql_policy.py:97-159；executor NullPool/只读/超时/行数上限：executor.py:114-120,144-202。
- AnalysisRequest 当前为 datasourceId/modelId/question/tableNames（schemas.py:62-68）；AnalysisService 生成 query_data 后经 SQL policy（service.py:49-73,389-411）。
- 当前没有语义模型、审核队列、行列 data scope 或 SaaS 查询 adapter。

### 新增内容与目标目录
- 新增 backend/app/analysis/semantic.py（目标模块，待新增；analysis/ 域存在，不创建独立 backend/app/semantic/）、review service、connector adapter。
- 达梦、人大金仓、OceanBase driver 仅在 owner 指定和真实驱动/数据库环境具备后启用；每种 DB 单独 readonly capability、方言映射与只读测试。
- SQL data scope 由 typed filter JSON 生成 AST predicates 和 bind params，不接受管理员手写 SQL 片段作为 row policy。
- 查询审核触发高风险场景：敏感列、较大扫描、复杂连接或 owner policy。PENDING 查询未批准前绝不执行。
- WS9 的“业务连接器”是分析数据源：把 SaaS/ERP 的白名单只读操作映射为可分页语义表；不调用通用 tool 让模型直接产生副作用。只复用 WS2 的安全 HTTP transport/credential/egress primitives，不复用 ToolRegistry 执行面。写入/审批动作归 WS2。

### 数据模型与迁移
- 0021 aigc_semantic_model：datasource_id/name/status/current_revision/audit；revision 表 definition_json/schema_version/immutable revision。
- definition_json 内有物理表、字段、指标、维度、同义词和类型；只允许映射已 introspect 并授权的表列。
- 0021 aigc_query_review：org/datasource_id/requester_id/approver_id/status/risk_reasons_json/sql_snapshot_without_literals/sql_hash/decision_note/expiry/create/update time。敏感 SQL snapshot 仅授权 reviewer 可见，不存查询结果。
- 0021 aigc_datasource_scope_rule：scope_grant_id（外键指向 WS10 的 aigc_data_scope_grant）/datasource_id/table_name/allowed_columns_json/row_filter_json/enabled/audit；row_filter 只存 typed AST-like predicates。WS9 不再复制主体/角色 scope 判定。
- 0021 aigc_business_connector：org/owner/name/base_url/credential_id/allowed_read_operations_json/semantic_mapping_json/page_config/status/audit；数据源操作只允许 GET 或明确无副作用 query operation。
- 需要 indexes on datasource_id/status/subject/table；审计决策写 WS8 security event。

### 接口契约
| 方法与路径 | 请求 | 成功 data |
|---|---|---|
| POST/GET/PUT /api/v1/datasources/{id}/semantic-models | semantic definition/revision | DTO / 数组 |
| POST /api/v1/datasources/{id}/semantic-models/{rev}/validate | revisionId | {valid,errors} |
| POST /api/v1/datasources/{id}/query/prepare | question/tableNames/modelId | {reviewId?,risk,sqlHash,status} |
| GET /api/v1/query-reviews | status filters | reviewer scope 数组 |
| POST /api/v1/query-reviews/{id}/approve 或 /reject | decisionNote | true |
| POST /api/v1/core/data-analysis/chat/stream | 扩展 AnalysisRequest 为 semanticModelId/reviewRequired | SSE table/chart/review-required |
| GET/POST /api/v1/datasources/{id}/business-connectors | connector config | DTO / 数组 |

现有 /datasources API 维持 envelope/数组；问数仍产出现有 table/chart SSE 事件。

### 关键设计决策
- 推荐：语义层叠加在物理 catalog 上，SQL 最终仍过 sqlglot policy；alternative 语义层取代目录会失去物理字段授权与兼容路径。
- 推荐：AST data scope+只读 DB 账号双层防御；alternative 只 DB 账号不能表达用户/部门列权限。
- 推荐：风险触发审核，低风险可直放；alternative 所有查询审批造成基本问数不可用。任何不确定风险按 pending。
- 推荐：WS9 connector 保持 AnalysisSource 契约，和 WS2 只共享安全 HTTP/credentials；alternative 把数据查询也注册成一般 agent tool 会绕过 SQL AST、行数、审核和 query audit。
- 推荐：驱动按真实需求顺序推进，由 owner 指定首个双驱动与客户环境；alternative 一次兼容所有国产库增加 driver 维护面。

### 失败语义
driver 缺失/未配置返回 ANALYSIS_DRIVER_UNAVAILABLE，不回退到 SQLite 或另一种方言。semantic mapping 引用未授权字段拒绝。data_scope 无法安全注入或审核服务不可用时拒绝执行；PENDING/REJECTED SQL 不执行。业务连接器仅读取允许 operation，返回超量/不匹配 schema 失败，不将截断数据当完整数据。

### 依赖
WS10 department/data_scope；WS2 outbound transport/credential；WS8 quota、audit 与模型路由；WS11 审核/语义配置界面；owner 选择驱动与真实联调库。

### 验收标准
- SQL injection、DDL/DML、多语句、系统表、未授权列/表均拒绝；row predicates 经目标方言编译并使用 bind 参数。
- 语义别名/指标被转换为固定物理映射，未映射内容不猜表列。
- 高风险 query 先审核，未批准前 datasource 收不到 SQL；审批后重新检查当前权限与配置。
- 每种 owner 选定信创 DB 有真实只读联调 passed 用例；未配置服务标 skip+原因，不算 passed。
- WS2 普通 tool operation 无法访问/导出 WS9 超出 data scope 的行列。

## WS10 组织部门、数据范围与外部身份

### 目标
在单组织现状上增加部门树、主体/角色数据范围与可选外部身份对接。先保证查询授权闭合，不把多租户作为默认范围。

### 一期接入点
- Organization/User/Role/Menu：backend/app/auth/entities.py:25-69；User 已有 dept_id，暂无 Department entity。
- Principal 目前含 kind/subject/org/user/grants/permissions：principal.py:6-15。
- resource_predicate 当前以组织+owner/ORG visibility 或 API Key 精确 grants 构造 SQL 谓词，未知 action false：policy.py:35-72。
- 知识检索 SQL 过滤后再逐条 authorize；FileService 也经 ResourceRef（knowledge/retrieval.py、files/service.py:14-22,155-178）。
- Menu seed 是后端 menu/component 配置（auth/seed.py:32-50,78-150）；不是仅前端硬编码。

### 新增内容与目标目录
- 新增 Department、部门 CRUD service/router、用户部门关联和 data scope resolver。
- 新增 backend/app/auth/oidc.py（目标模块，待新增）；如 owner 决定 LDAP 再加 adapter，SAML 不默认进入本期。
- 全部受部门范围管控的 owner resources 加 department_id：Agent、KnowledgeBase、Conversation、OSS、Datasource、Workspace；逐个核对 ORM/查询，非 owner 资源不加字段。Datasource 当前没有 owner_id，0012 同时加 nullable owner_id 并用 creator 回填（analysis/entities.py:16-35、datasources.py:79-90,127-160）；无法映射的记录必须显式管理员授权，不当作组织内全员可读。
- resource_predicate 变成唯一列表过滤入口；scope ALL/DEPT/DEPT_AND_SUB/SELF/CUSTOM 在 SQL 查询层编译。

### 数据模型与迁移
- 0012 departments：org_id/name/code/parent_id/ancestor_path/status/audit；parent 同 org，禁止环。
- 0012 user_departments：user_id/department_id/is_primary；保留 users.dept_id 做兼容投影，历史非空值映射为 legacy department，再同步关联；不重复造 user dept 字段。
- 0012 aigc_data_scope_grant：org_id/subject_type(USER|ROLE)/subject_id/resource_kind/scope_type/custom_scope_json/audit。角色和主体可叠加，取权限交集/更严格结果。
- 0012 owner resources 增 department_id nullable；回填按 owner primary department，无法映射保留 NULL 且只允许 owner/self 访问，不能把 NULL 当 org-wide。
- 只有 owner 选择外部身份后才新增 federated_identity：issuer+subject unique/local_user_id/provider/status/last_sync；不存 IdP token。JIT user 不授予默认管理角色。该表单独走 0022_federated_identity.py；owner 未选 IdP 时不建表、不挂 OIDC endpoint。

### 接口契约
- GET/POST/PUT/DELETE /api/v1/departments、/api/v1/departments/{id}、GET /api/v1/departments/tree。
- GET/PUT /api/v1/auth/users/{id}/departments 输入 departmentIds/primaryId。
- GET/PUT /api/v1/auth/roles/{id}/data-scopes 输入 resourceKind/scopeType/customScope。
- 如 owner 选定 IdP，才提供 GET /api/v1/auth/oidc/login 与 callback；callback 只建立本地 session，不直出 provider token。未选定时不挂空路由。
- 返回统一 envelope；list 是按 data scope 过滤后的数组。

### 关键设计决策
- 推荐：本期单组织+部门树+data scope；身份映射不扩大 tenant 边界；alternative 本期多租户需重新检查所有 org foreign keys 与 token 隔离，风险显著更高。
- 推荐：统一 resource_predicate 生成 SQL 条件，列表和详情共用；alternative 取回后过滤会泄露 count/分页并形成漏网资源。
- 推荐：维持一期无管理员读取私有资源旁路；alternative 超管 bypass 破坏现有 fail-closed 原则。
- 推荐：外部身份采用 issuer+sub 绑定/JIT 最小角色；alternative 预导入增运维负担但可在不允许 JIT 时使用。IdP 产品和 claims map 需 owner 指定。
- 推荐：既有 dept_id 迁移为兼容 projection+membership，不直接设新 FK；alternative 强制回填非空会造成历史用户无法登录。

### 失败语义
空/未知 scope、坏树、重复主部门、跨 org department、未知用户、未映射外部角色均拒绝。所有列表在 SQL predicate 上限制；admin permission 不等于跨 owner read。OIDC issuer/audience/signature/state/nonce 任一校验失败拒绝登录；不把 email 单独当稳定身份键。

### 依赖
WS9 数据权限；WS1/2/3/4/5/6/7/8 新资源逐项注册；WS11 组织治理页；owner 决定多租户与 IdP。

### 验收标准
- SELF/DEPT/DEPT_AND_SUB/CUSTOM 各角色、用户与 API Key 做组合权限测试，列表总数和详情权限一致。
- 历史 dept_id 迁移前后可查且跨部门不可读；NULL department 不放大访问。
- 用户部门变更后资源列表立即改变；旧 session 不携带旧的过宽 grants。
- 未映射 IdP user/role 默认无管理权限；审计记录外部身份登录和映射变化。

## WS11 前端页面与 API 整合

### 目标
将 WS1–WS10 提供的能力接入现有 Vue/Vben/Naive 页面体系；每个页面使用真实 API 与菜单权限。WS11 是前端工作流，不重复实现后端领域规则。

### 一期接入点
- RequestClient envelope/auth：frontend/apps/langchat/src/api/request.ts:21-54,110-157。
- 动态路由从后端 menu 投影：backend/app/auth/menus.py:83-123、frontend/apps/langchat/src/router/access.ts:44-66。
- Chat API 与 SSE 解析在 frontend/apps/langchat/src/api/aigc/chat.ts:18-36,254-312,443-451。
- 当前 market 页见 WS1；image/OCR 页面一期已交付；views/studio/video/ 不存在。

### 新增页面/目录
- 更新 views/market/index.vue：三类 tabs、按类型创建入口、市场专用 API 和上架卡片。
- 新建 src/api/aigc/{prompt,workflow,memory,workspace,media,governance,organization}.ts（目标文件，待新增）。
- 新建 views/prompts/index.vue、views/workflows/editor/index.vue、views/memory/index.vue、views/workspace/index.vue、views/organization/departments/index.vue、views/studio/video/index.vue（目标页面，待新增）。
- 工作流画布先限制 WS3 支持的节点类型，使用前端轻量画布交互；若采用新画布依赖，记录 license/lockfile/键盘与可访问性约束，不在实现中先扩成通用低代码平台。
- 改造 src/api/aigc/chat.ts 解析 workflow/media/artifact/review event；继续以 \n\n 分块再读 data 行；恢复时传 runId/seq。
- 在 auth seed 新增 menu/path/component/permission，用户角色菜单授权逐项列出。不能以页面能打开替代后端授权。

### 数据模型与迁移
前端无数据库迁移。菜单数据由 seed 控制；确保 rerun seed 幂等且不撤销管理员手工变更。API 型别与 PlatformDTO camelCase 对齐，平台接口先解 envelope 再给页面。

### 接口契约
页面分别消费 WS1 market/prompts、WS3 workflow/run、WS6 memory、WS7 workspace、WS8 governance、WS10 organization APIs。图片/OCR 客户端维持现有 image.ts 路径与字段。所有 SSE 页面统一复用 chat stream parser 与 event union，不创建按页面复制的 EventSource parser。

### 关键设计决策
- 推荐：沿用后端菜单动态路由；alternative 前端硬编码会造成菜单权限与真实路由漂移。
- 推荐：市场保持数组与 appType 筛选；alternative 此时改分页 {items,total} 会破坏现有页面契约且无代码证据要求。
- 推荐：只新增真正缺少的 video/workflow/memory/workspace/organization/prompts 页面；alternative 重做 image/OCR 浪费一期产物且造成路径漂移。
- 推荐：扩展单一 CHAT_STREAM_EVENT 与 parser；alternative 每页私自解析导致终止、心跳、恢复行为不一致。
- 推荐：先按当前 vben + Vue + Naive UI 组件体系实现；alternative 引入完整低代码/新设计系统增加包与维护成本。

### 失败语义
后端 403/404 在 UI 显示无权/资源不存在，不保留缓存页面结果；schema/version 不匹配显示可定位错误，不吞掉 event。市场 tab query 失败显示 retry，不回退到管理列表以免泄露草稿。

### 依赖
各 backend API 稳定即持续并行，不等待 M7 才开工；workflow editor 等待 WS3 schema，memory/workspace 等待各域 API；WS10 菜单与 data scope。

### 验收标准
- pnpm --filter @vben/web-naive typecheck 与 build；Playwright 覆盖 market 三类、应用创建、workflow validate/run/resume、memory delete、workspace artifact download、organization scope、video job。
- 页面无硬编码 fixture 替代真实接口；无菜单用户不能访问页面或后端数据。
- Chat SSE 事件跨拆包、heartbeats、断线恢复、错误终态完整；原聊天消息/工具事件无回归。
- 图片/OCR 页面仍用原相对路径字符串，并与实际 /api/v1/... 后端 route 联通。

## WS12 联调、品牌、培训、上线与维护交付

### 目标
形成可重复部署/升级/恢复/培训与真实联调验收材料。交付与实现同步维护，不能最后补空文档。

### 一期接入点
- 项目文档基线：docs/01-design-decisions.md、02-extension-boundaries.md、04-frontend-contracts.md、frontend-changes.md、integration-matrix.md、restore-report.md、capacity-report.md。
- 当前真实外部服务测试均带 external_service，缺变量则 skip 并解释原因（backend/tests/connectors/test_real_services.py:4-5,25-28,65-90）。
- 前端页面已有 frontend/apps/langchat/src/styles/index.scss:1-60；没有独立 brand token JSON。部署用 compose/env example。

### 新增内容与目标目录
- 更新 docs/integration-matrix.md：驱动版本、环境变量、真实 passed/skipped/blocked 分列；跳过不等于通过。
- 新增 docs/phase2-brand-tokens.json（目标文件，待新增）：color、typography、spacing、radius、darkMode、component aliases；映射为 CSS custom properties，组件只引用 token。
- 新增 frontend/apps/langchat/src/styles/brand-theme.css（待新增）；覆盖登录、工作台、市场三页面，优先复用现有布局/Naive 组件，不复制一套品牌组件库。
- 新增 docs/phase2-admin-guide.md、phase2-user-guide.md、phase2-developer-guide.md、phase2-upgrade-runbook.md（目标文件，待新增）。
- 培训交付：管理员（用户部门、权限、模型/成本/审核）、业务用户（市场应用、知识、记忆、工作区、产物）、开发者（workflow、connector、API/事件）；每角色一份步骤清单、演示脚本、验收检查表。
- 升级/恢复文档含 0012–0021 顺序、备份恢复、checkpoint 数据、向量/OSS 一致性、容器镜像版本与 env 迁移。downgrade 只承诺 schema 可逆部分；数据变更的恢复使用备份或 forward fix，不默认重建库。
- 真实联调补齐已选定的模型、媒体、OCR、MinerU/Docling、信创 DB 与连接器环境；测试输出注明版本、时间、实际数据源和 skipped 理由。
- 更新容量与恢复报告：jobs worker 并发、沙箱资源、重型解析器、向量/检查点存储增长、保留策略。底稿提到的“约 3GiB”是预算假设；当前 capacity-report 测量环境有 7.653 GiB Docker 可用内存且未跑重型解析器，不能作为 Docling/MinerU 的已验部署上限（docs/capacity-report.md:3,19,21）。

### 数据模型与迁移
无新增业务表。版本矩阵、token map、培训手册属于交付文档；所有配置例子不含真实凭据。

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
所有 WS 的接口、真实供应商、owner 品牌资产/培训范围/交付验收；从 M1 开始维护 integration matrix 与迁移日志。

### 验收标准
- 三角色手册按界面完成关键路径，脚本可复演；品牌 token 覆盖登录/工作台/market 和浅色/暗色。
- 全部真实联调逐项列 PASS/SKIP/FAIL 与环境版本；skip 有理由和 owner/外部前置项。
- 从当前 0011 数据备份演练升级到 0021 并恢复；包含 media/workspace OSS、memory vector、checkpoints 和 Job 状态一致性。
- 部署指南区分默认轻量 compose 与可选 GPU/解析器/worker profile；容量记录来自真实测量。

## 3. 迁移与里程碑

### 3.1 迁移序列

所有 revision id 以当前 0011 为唯一父链，不建并行 heads；下列均是待新增文件。

| 迁移 | 工作流 | 主要内容 |
|---|---|---|
| 0012_departments_scopes.py | WS10 | departments/user_departments/data scope/resource owner+department_id 回填 |
| 0013_apps_prompts.py | WS1 | Agent app_type、模板与 immutable revisions |
| 0014_workflows_runs.py | WS3 | workflow revisions、Run 关系/状态、checkpoint refs 和锁定 saver DDL |
| 0015_connectors.py | WS2 | OpenAPI/custom-tool/A2A peer |
| 0016_knowledge_processing.py | WS5 | parser fingerprints、检索配置、搜索索引 |
| 0017_memory.py | WS6 | memory、embeddings、conversation summaries |
| 0018_workspace_sandbox.py | WS7 | workspace、files、sandbox executions |
| 0019_media_tasks.py | WS4 | 有 owner 权限的 media task |
| 0020_governance.py | WS8 | route、quota/reservation、policy/check、security event、cost alert |
| 0021_analysis_semantics.py | WS9 | semantic revisions、query review、datasource scope rules、business connectors |
| 0022_federated_identity.py | WS10（仅 owner 选择 IdP 时） | issuer/subject identity mapping；未选择则不新增此迁移 |

每个迁移需显式 upgrade/downgrade、索引/唯一约束、SQLite batch 模式；同步 entities 导入、migration integration tests、fixture。所有新外键先回填再启用非空/约束；旧资源 department_id 暂留 NULL 表示仅 self-scope。

### 3.2 里程碑

| 里程碑 | 内容 | 依赖/并行 | 核心验收 |
|---|---|---|---|
| M1 权限与应用底座 | WS10 0012；WS1 0013；seed/market API | UI 组织页骨架可并行 | 历史 dept_id/资源迁移，market 三类型与 scope |
| M2 Durable Run 与工作流 | WS3 0014、checkpoint、事件回放、validate/publish/resume | 依赖 M1 的 appType/scope | worker 重启恢复、SSE replay、图校验 |
| M3 扩展连接器 | WS2 0015，ToolExecutionContext、A2A/OpenAPI/custom | schema/持久层可与 M2 并行，启用运行需 M2 | SSRF、credentials、permission、失败语义 |
| M4 知识与记忆 | WS5 0016 + WS6 0017 | 两 WS 可并行，复用 embedding capability | OCR→分段→原 enqueue_index；memory CRUD/擦除 |
| M5 治理与问数 | WS8 0020 + WS9 0021 | WS8/9 可并行；WS9 scope rules 复用 M1 授权 | quota/内容策略/审计、真 DB、审核与行列范围 |
| M6 工作空间与媒体 | WS7 0018 + WS4 0019 | 依赖 M2 durable jobs、M5 内容安全/配额接口、WS5 OCR | 容器隔离/产物、视频 job、旧图片/OCR 联调 |
| M7 前端整合 | WS11 页面与事件；各 API 出一项接一页 | 从 M1 持续并行，最后集中回归 | typecheck/build/E2E 权限路径 |
| M8 交付验收 | WS12、全量回归、真实联调、恢复演练 | 各 WS 功能冻结 | passed/skipped 清单、操作手册、备份恢复与容量 |

关键路径：M1 → M2 → M6；M1 → M5；WS2 可在 M2 API 固定后独立实现；WS5/WS6 并行；WS11 和 WS12 从首个接口起持续推进。并行不允许多个实现分支同时修改同一 Alembic head；按上表串行合入迁移。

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

## 5. 待 owner 决策清单（共 6 项）

推荐是待确认意见，不表示已替 owner 选定。

1. **组织与身份边界**：二期维持单组织+部门树，还是做完整多租户；是否接外部身份，指定 OIDC/LDAP 产品和 claims/真实环境？
   **推荐**：单组织+部门范围；先接 owner 指定的 OIDC，LDAP/SAML 作为后续适配。**备选**：多租户一期完成并同步支持多 IdP，工期/迁移与测试显著增加。
2. **外部内容审核**：指定审核服务、类别阈值和其不可用时 BLOCK 还是 FLAG+allow？
   **推荐**：本地硬规则始终 BLOCK，外部服务未决/失败默认 BLOCK；校准后可对低风险类别改为 fail-open 并保留事件。**备选**：外部失败统一 FLAG+allow，提高可用性但有漏检风险。
3. **代码沙箱**：部署是否支持受控 Docker/container runtime，允许哪些 egress 目的？
   **推荐**：rootless 容器、默认无 egress、逐域白名单。**备选**：本期不开放通用代码执行，只交付文件工作区。
4. **信创数据库**：优先达梦、人大金仓还是 OceanBase，并提供哪种真实只读联调库/驱动版本？
   **推荐**：先选两种有客户环境可测的驱动。**备选**：先完成语义层和审核，国产驱动按客户项目后置。
5. **模型/媒体与成本预算**：指定 chat/vision/image/video/moderation 供应商、价格快照、组织/用户预算和容量额度？
   **推荐**：owner 给定首批供应商和可计价字段，未知 usage 不计零并保留 reservation。**备选**：只上已有 chat/embedding provider，媒体与成本告警延期。
6. **记忆与交付范围**：记忆默认关闭/私有/保留期如何定；WS12 需要哪些品牌资产、页面和培训/录屏范围？
   **推荐**：默认关闭自动抽取、用户 opt-in 私有记忆、保留期可配置；品牌只覆登录/工作台/market token 层，交付三角色 Markdown 手册和演示脚本。**备选**：组织共享记忆默认开、无期限保存，同时提供全站视觉重做和定制培训。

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