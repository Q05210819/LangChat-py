# 集成矩阵（M8 / WS12）

状态（本轮 M8 / WS12，2026-12-04）：后端全量回归 **346 passed / 10 skipped / 0 failed**（修复后复跑 263.50s）；此前同轮首次为 345 passed / 10 skipped / 1 failed，失败项为 `tests/integration/test_auth_policy.py::test_crud_routes_menu_tree_and_cross_org_relations` 的 `/studio` 旧断言，经 owner 批准后已仅改测试修正并复跑转绿（历史保留，详见第 2 节）；连接器自动验证 **80 passed / 6 skipped**；前端 `typecheck` 与 `build` 均通过。真实外部服务（MinIO/Milvus/Docling/MySQL/Oracle）在 **2026-12-02** 曾完成联调（5 passed），该结果本轮**未复验**，仅作历史证据。真实模型供应商仍无凭据，保持待配置。媒体/OCR/MinerU/信创库/IdP 本轮全部无真实环境，统一记 SKIP 并注明原因。

本矩阵对应 `docs/07-claude-execution-plan.md` 的 T13/M7、`docs/06-implementation-tasks.md` 的 M7 与二期 M8/WS12。状态判定统一使用 **PASS / SKIP / FAIL / BLOCK**；一期分节保留的历史描述（如“通过”）仅作背景，不替代本轮判定。

> 口径约定：**SKIP ≠ PASS**。没有真实服务/凭据/数据时一律 SKIP，并写明原因与所需前置；不得用“部分通过”代替状态词。

## 状态口径

- **代码实现**：生产代码路径存在，且接入既有的权限/状态流程（不绕过知识库可见性、文件权限或只读 SQL 策略）。
- **自动验证**：在 `backend/` 运行 `uv run pytest tests/connectors -q`，以 `httpx.MockTransport` 或注入 runner 模拟受控上游，断言请求形状、认证、错误映射与失败语义。当前 **80 passed，6 skipped**；6 个跳过项均为显式 `external_service` 标记，未设置环境变量时以中文原因跳过。
- **真实联调**：需要真实服务/凭据。2026-12-02 本机 Docker 启动了 MinIO、Milvus standalone、MySQL 8.4、Docling serve、Oracle XE 21c，并运行 `backend/tests/connectors/test_real_services.py -m external_service`：历史结果 5 passed、1 skipped（SQL Server 缺驱动）。**该项为历史证据，M8 本轮（2026-12-04）未复跑**；本轮该套件因未设置任何 `LANGNEXA_TEST_*`，结果为 **6 skipped**。

## 2. 本轮回归结果（2026-12-04，M8 / WS12）

| 项 | 命令 | 结果 | 判定 |
| --- | --- | --- | --- |
| 后端全量 | `cd backend && uv run pytest -q` | **346 passed, 10 skipped, 0 failed（263.50s，2026-12-04 修复后复跑）**；同轮首跑 345 passed, 10 skipped, 1 failed（257.71s，已修复） | **PASS**（首跑失败项已修正，见下） |
| 连接器自动验证 | `uv run pytest tests/connectors -q -rs` | 80 passed, 6 skipped | **PASS**（skip 为未配置真实服务） |
| 真实外部服务 | `uv run pytest tests/connectors/test_real_services.py -q -m external_service -rs` | 6 skipped（全部缺 `LANGNEXA_TEST_*`） | **SKIP** |
| 前端类型检查 | `pnpm --filter @vben/web-naive typecheck` | 退出 0 | **PASS** |
| 前端构建 | `pnpm --filter @vben/web-naive build` | 通过，6.97s，产出 dist.zip | **PASS** |
| 隔离库升级/恢复演练 | 见 `docs/phase2-upgrade-runbook.md` §4.1 | 0011(29 表)→0021(72 表)，dump/restore 回环通过；0034/0035 另经真实 PG upgrade/downgrade 验证 | **PASS**（schema 级空库） |

**已修复项（历史保留）**：`tests/integration/test_auth_policy.py::test_crud_routes_menu_tree_and_cross_org_relations` 原断言 `all(route['path'] != '/studio' for route in routes)` 与 M7 提交 `f6a1d9d`（`backend/app/auth/seed.py:45-48` 将 `menu_studio` 及 `menu_studio_image`/`menu_studio_ocr` 改为显示并新增 `menu_studio_video`）冲突，属**测试断言过期**而非后端缺陷。经 owner 批准（2026-12-04），仅修改测试：改为断言管理员路由包含 `/studio` 及子页 `/studio/image-generation`、`/studio/ocr`、`/studio/video`，并新增“普通用户可见 `/studio` 但不可见 `/governance`、`/permissions`”的越权检查；未改 `seed.py`、后端业务代码或迁移。单测通过，全量复跑 **346 passed / 10 skipped / 0 failed**。

**10 个 skipped 原因**：均为未配置外部服务/可选能力（`external_service` 标记或环境依赖缺失），逐项原因见第 7 节；skip 不等于通过。

## 模型供应商

适配器入口 `app/models/adapters.py`。OpenAI 兼容协议统一走 `OpenAICompatibleAdapter`，Gemini 走原生 `GeminiAdapter`；每个供应商有显式 `ProviderProfile`，未知供应商在创建适配器时以 `MODEL_PROVIDER_UNSUPPORTED`（400）失败，绝不静默回退到其他供应商的地址。`OPENAI_COMPATIBLE` 未显式配置 `base_url` 时以 `MODEL_CONFIG_INVALID`（400）拒绝。

| 供应商 | 代码实现 | 自动验证（`tests/connectors/test_provider_adapters.py`，22 项） | 真实联调 |
| --- | --- | --- | --- |
| `OPENAI` | OpenAI 兼容；默认 `https://api.openai.com/v1`；文本 + embedding；流式 usage | 端点/鉴权/`stream_options.include_usage`/embedding 能力与维度 | 待配置：真实 API Key 与模型 |
| `OPENAI_COMPATIBLE` | OpenAI 兼容；`base_url` 必填；不猜默认地址 | 缺 `base_url` 时 400；自定义端点与鉴权 | 待配置：目标兼容服务地址与 Key |
| `DEEPSEEK` | OpenAI 兼容；`https://api.deepseek.com/v1`；**不声明 embedding** | embedding 请求在发往上游前以 `MODEL_CAPABILITY_UNSUPPORTED` 拒绝 | 待配置：真实 Key |
| `DASHSCOPE` | OpenAI 兼容；`compatible-mode/v1` | 端点与流式分片 | 待配置：真实 Key |
| `ZHIPU` | OpenAI 兼容；`open.bigmodel.cn/api/paas/v4`；流式不返回 usage（内部为 `null`） | 不发送 `stream_options`；usage 缺失不伪造 0 | 待配置：真实 Key |
| `VOLCENGINE` | OpenAI 兼容；`ark.cn-beijing.volces.com/api/v3` | 端点/鉴权/流式 | 待配置：真实 Key 与 endpoint ID |
| `MINIMAX` | OpenAI 兼容；`api.minimax.chat/v1`；**不声明 embedding**；流式不返回 usage | embedding 提前拒绝；无 `stream_options` | 待配置：真实 Key |
| `OLLAMA` | OpenAI 兼容；默认 `http://localhost:11434/v1`；不要求 API Key；不自动拉模型 | 无 Key 时请求不带 `Authorization`；流式不发送 `stream_options` | 待配置：本机/局域网 Ollama 与已拉取模型 |
| `GEMINI` | 原生 `v1beta`：`contents/parts`、`x-goog-api-key`、`streamGenerateContent?alt=sse`、`batchEmbedContents`；内容拦截映射 `MODEL_CONTENT_BLOCKED` | 请求体映射、SSE 解析、finish reason、embedding、拦截错误 | 待配置：真实 Key |
| `AZURE_OPENAI` / `ANTHROPIC` | 明确未实现，`MODEL_PROVIDER_UNSUPPORTED` | `tests/models/test_model_stream.py` 断言不支持供应商失败 | 后续可选增强，非本期范围 |

通用错误映射：`MODEL_AUTH_FAILED`（502）、`MODEL_RATE_LIMITED`（429）、`MODEL_UPSTREAM_ERROR`（502）、`MODEL_UPSTREAM_UNAVAILABLE`（502）、`MODEL_TIMEOUT`（504）、`MODEL_STREAM_INCOMPLETE`（502）、`MODEL_EMBEDDING_INVALID`（502）、`MODEL_DIMENSION_MISMATCH`（502）。上游响应正文不进入错误消息，避免回显凭据。

## 向量存储（Milvus）

实现 `app/knowledge/milvus.py`，选择器 `app/knowledge/vectorstore.py`（`LANGNEXA_VECTOR_BACKEND=PGVECTOR|MILVUS`，未知值 `KNOWLEDGE_VECTOR_BACKEND_UNSUPPORTED`）。使用 Milvus REST v2（`/v2/vectordb/...`），不依赖 Milvus SDK；集合按索引代际（generation）命名，检索先按 `knowledge_id` 过滤，再回 SQL 校验启用状态与 `content_revision`，与 pgvector 路径语义一致。

| 项 | 代码实现 | 自动验证（`tests/connectors/test_milvus_store.py`，10 项） | 真实联调 |
| --- | --- | --- | --- |
| 集合创建/写入 | 维度 + `COSINE` + `AUTOINDEX`；按代际建集合；`clear/add_many` | 建集合、加载、插入载荷与主键 | **通过**（2026-12-02，Milvus standalone v2.5.4）：应用 `MilvusVectorStore` 建集合、写入 2 段并查询回 2 行 |
| 检索过滤 | `knowledge_id in [...]`；SQL 水合时丢弃停用/旧 revision | 过滤表达式、输出字段、命中水合 | **部分通过**：真实 Milvus REST 过滤查询 2 行；SQL 水合由自动测试覆盖 |
| 维度校验 | 集合维度与代际维度不一致时 `KNOWLEDGE_VECTOR_DIMENSION_MISMATCH` | 检索前报错 | 自动验证通过；未在真实 Milvus 上构造维度冲突 |
| 认证/错误 | `KNOWLEDGE_VECTOR_NOT_CONFIGURED`（503）、`AUTH_FAILED`（502）、`RATE_LIMITED`（429）、`TIMEOUT`（504）、`UNAVAILABLE`/`UPSTREAM_ERROR`/`INVALID_RESPONSE`（502） | HTTP 状态与 Milvus 逻辑 `code != 0` 均不当作成功；错误消息不含 token | 真实 REST `/v2/vectordb/collections/list` 200、`code=0`；错误分支由自动测试覆盖 |

## 文件存储（S3）

实现 `app/files/s3.py`（标准库 SigV4，无 AWS SDK），选择器 `app/files/factory.py`（`LANGNEXA_FILE_STORAGE=LOCAL|S3`）。S3 配置不完整时以 `FILE_STORAGE_NOT_CONFIGURED`（503）失败，不回退本地卷。上传因 SigV4 需签名负载哈希而缓冲至上限，下载保持流式；对象键由服务端生成，客户端不可指定。

| 项 | 代码实现 | 自动验证（`tests/connectors/test_s3_storage.py`，13 项） | 真实联调 |
| --- | --- | --- | --- |
| 签名 | SigV4 头签名；路径/虚拟主机风格；自定义 endpoint | 已知答案向量校验签名 | **通过**（2026-12-02，MinIO `langnexa-files` 桶）：签名请求被真实服务接受 |
| 写入/读取/存在/删除 | 大小与空文件校验；404 语义；删除幂等 | 请求方法/URL/头、空文件与超限、缺失对象 | **通过**：真实写入 4 B、`exists=true`、读回一致、删除成功 |
| 认证/错误 | `FILE_STORAGE_AUTH_FAILED`（502）、`RATE_LIMITED`（429）、`ERROR`（502）、`TIMEOUT`（504）、`UNAVAILABLE`（502） | 状态映射；错误消息不含上游正文/密钥 | 真实服务正常路径通过；错误分支由自动测试覆盖 |
| 工厂 | `LOCAL` 默认；`S3` 需 endpoint/bucket/access/secret 齐全 | 默认本地、缺项失败 | 自动验证通过；真实 MinIO 使用 S3 配置构造 `S3Storage` |

## 文档解析（Docling / 旧 Office）

实现 `app/knowledge/docling.py`，由 `LANGNEXA_DOCUMENT_PARSER=BUILTIN|DOCLING|AUTO` 选择。`BUILTIN` 完全本地；`DOCLING` 将存储对象 POST 到 `/v1/convert/file` 并映射 `document.md_content`；`AUTO` 仅在 `DOCLING_NOT_CONFIGURED`/`DOCLING_UNAVAILABLE`/`DOCLING_TIMEOUT` 时回退内置解析，并写入显式 `DOCLING_FALLBACK:` warning。认证失败、限流、响应格式错误与空文档绝不回退，避免把坏配置伪装成“已索引空文档”。远程（S3）对象先按原文件名落地临时目录再解析，标题始终取自原始文件名。旧版 `.doc/.xls/.ppt` 通过配置的 LibreOffice 命令转换到临时目录，未配置时 `DOC_CONVERTER_UNAVAILABLE`（503），转换无输出同样失败。

| 项 | 代码实现 | 自动验证（`tests/connectors/test_docling_parser.py`，18 项） | 真实联调 |
| --- | --- | --- | --- |
| `BUILTIN` | 本地解析器 | 本地文件解析、标题来源 | 无需外部服务 |
| `DOCLING` | HTTP 转换；`X-Api-Key`；超时 | 请求端点/文件名/鉴权；`md_content` → 块 | **通过**（2026-12-02，docling-serve）：`/health` 200；应用 `parse_stored_document` 解析 Markdown 得 3 块，`parserName=docling` |
| `AUTO` | 仅可用性类失败回退 | 回退与 warning；认证/内容/空文档不回退 | 自动验证通过；真实 Docling 仅验证 `DOCLING` 路径 |
| 失败语义 | `DOCLING_*` 错误码；空文档 `DOC_NO_TEXT` | 不产生空文档假成功 | 自动验证通过；未在真实服务上构造故障 |
| 旧 Office | `shlex` 拆分命令；`--headless --convert-to --outdir`；超时终止 | 注入 runner 验证 argv/输出/超时/缺命令/无输出 | **跳过**：本机无 `soffice`，未安装 LibreOffice |
| 远程对象 | S3/远程流式落地临时文件，结束后清理 | 临时文件命名与清理 | 自动验证通过；真实 S3 + Docling 组合未串联 |

## 关系数据库驱动（问数）

驱动与方言差异在 `app/analysis/{drivers,executor,datasources}.py`。PostgreSQL（`psycopg`）随默认依赖安装；MySQL/Oracle/SQL Server 为按需安装，未安装时 `ANALYSIS_DRIVER_UNAVAILABLE`（503），不尝试其他驱动。所有查询仍经过只读 SQL 策略与结果上限，不因驱动不同而放宽。

| 数据库 | 代码实现 | 自动验证（`tests/connectors/test_datasource_drivers.py`，17 项） | 真实联调 |
| --- | --- | --- | --- |
| `POSTGRESQL` | `postgresql+psycopg`；默认依赖 | URL 构建；只读事务；SQL 策略 | **部分通过**：真实 PostgreSQL 16 承载登录/知识库/监控 smoke；问数只读查询未单独跑 |
| `SQLITE` | `sqlite+aiosqlite`；测试与本地文件库 | URL 构建；只读策略；策略拒绝写语句 | 自动验证即真实运行（本地文件库） |
| `MYSQL` | `mysql+asyncmy`；`charset=utf8mb4`；`SET SESSION TRANSACTION READ ONLY` + `MAX_EXECUTION_TIME` | 缺驱动 503；URL 参数；方言只读守卫 | **通过**（2026-12-02，MySQL 8.4）：只读账号 `SELECT 1` 返回 1 |
| `ORACLE` | `oracle+oracledb`；`service_name`；`SET TRANSACTION READ ONLY` | 缺驱动 503；URL 参数；方言只读守卫 | **通过**（2026-12-02，Oracle XE 21c，thin 模式）：`SELECT 1 FROM dual` 返回 1 |
| `SQLSERVER` | `mssql+aioodbc`；ODBC Driver 18；`SET LOCK_TIMEOUT` | 缺驱动 503；URL 参数；方言只读守卫 | **跳过**：未安装 `aioodbc`/ODBC Driver 18；镜像已拉取但无法建立连接 |
| 其他类型（如 `MONGODB`） | 明确不支持 | `ANALYSIS_DRIVER_UNSUPPORTED`（400） | 非本期范围 |

## 真实联调所需条件

以下测试位于 `backend/tests/connectors/test_real_services.py`，均标记 `external_service`；未设置对应环境变量时以中文原因跳过，不冒充通过。设置后运行：

```bash
cd backend
uv run pytest tests/connectors/test_real_services.py -q -m external_service
```

| 测试 | 环境变量 | 还需要 |
| --- | --- | --- |
| Milvus | `LANGNEXA_TEST_MILVUS_URI`、可选 `LANGNEXA_TEST_MILVUS_TOKEN` | 可写的 Milvus 实例 |
| S3 | `LANGNEXA_TEST_S3_ENDPOINT`、`LANGNEXA_TEST_S3_BUCKET`、`LANGNEXA_TEST_S3_ACCESS_KEY`、`LANGNEXA_TEST_S3_SECRET_KEY`、可选 `LANGNEXA_TEST_S3_REGION` | 测试桶与最小权限凭据 |
| Docling | `LANGNEXA_TEST_DOCLING_URL`、可选 `LANGNEXA_TEST_DOCLING_API_KEY` | 运行中的 Docling HTTP 服务 |
| MySQL | `LANGNEXA_TEST_MYSQL_URL` | 只读测试账号 |
| Oracle | `LANGNEXA_TEST_ORACLE_URL` | 只读测试账号 |
| SQL Server | `LANGNEXA_TEST_SQLSERVER_URL` | 只读测试账号与 ODBC Driver 18 |

## 5. 历史证据：2026-12-02 真实联调记录（本轮未复验）

> 以下为 2026-12-02 的历史结果，**仅作历史证据**；M8 本轮（2026-12-04）未重新启动这些外部服务，未复验。

环境：Docker Desktop（`desktop-linux`），仅操作本项目的 `langnexa` 资源；其他项目容器未停止、未删除。

| 服务 | 启动方式 | 结果 |
| --- | --- | --- |
| MinIO（S3） | `langnexa-minio`，宿主 19000/19001，桶 `langnexa-files` | `test_live_s3_round_trip` **passed** |
| Milvus | `langnexa-milvus` compose（standalone v2.5.4 + etcd + MinIO），宿主 19530/9091 | `test_live_milvus_rest_endpoint_answers` **passed**；另用应用 `MilvusVectorStore` 写入 2 段并 REST 查询回 2 行 |
| Docling | `langnexa-docling`（docling-serve），宿主 5001 | `test_live_docling_health` **passed**；另用应用解析路径得到 3 个块 |
| MySQL | `langnexa-mysql` 8.4，宿主 13306，库 `testdb`，只读账号 | `test_live_mysql_read_only_select` **passed** |
| Oracle | `langnexa-oracle`（XE 21c slim），宿主 11521，服务 `XEPDB1` | `test_live_oracle_read_only_select` **passed**（需 `SELECT 1 FROM dual`） |
| SQL Server | 镜像已拉取，未启动连接 | **skipped**：`aioodbc` 与 ODBC Driver 18 缺失 |
| LibreOffice | 未安装 | **skipped**：本机无 `soffice` |

执行命令（环境变量值来自本地未入库文件，不写入仓库）：

```bash
cd backend
uv run pytest tests/connectors/test_real_services.py -q -m external_service -rs
# 5 passed, 1 skipped
```

修正说明：`_select_one` 原固定执行 `SELECT 1`，Oracle 无 FROM 子句会报 `ORA-00923`；已改为 Oracle URL 使用 `SELECT 1 FROM dual`，其他方言不变。这是测试语句的方言修正，不是放宽断言。

仍未完成：

- 真实模型供应商（OpenAI/DeepSeek/DashScope/智谱/火山/MiniMax/Gemini/Ollama）全部无凭据，保持“待配置”；未伪造 Key，也未把受控 stub 写成真实联调。
- 真实 S3 + Docling 串联、真实 LibreOffice 转换、真实 SQL Server 连接未执行。
- 浏览器端未验证 S3 预览、Docling 解析进度或 Milvus 检索页面；接口契约由自动测试覆盖。

## 可选服务默认状态

`compose.yaml` 只包含一期必需服务（PostgreSQL + pgvector、Redis、迁移/初始化、API、Nginx）。Milvus、S3/MinIO、Docling、LibreOffice、额外数据库驱动均**不在默认启动集合**内；启用方式、环境变量与真实连接步骤见 `deploy/optional-services.md`。这与 `docs/03-local-capacity.md` 的“重组件按需或外接运行”一致。

## 6. 二期能力域接口联调状态（M8 本轮，2026-12-04）

二期前端页面已交付（路由/视图见 `docs/phase2-user-guide.md` 的实际路径表）。下列能力域以**自动测试 + 隔离库**判定；“真实外部服务”栏在没有真实依赖时一律 SKIP。

| 能力域 | API 前缀（OpenAPI） | 自动验证 | 真实外部服务 | 判定 | 说明 |
| --- | --- | --- | --- | --- | --- |
| 工作区 workspace | `/api/v1/aigc/workspace` | `tests/integration/test_phase2_m6_*` 覆盖 | LOCAL 文件卷；无 S3 | **PASS**（自动）/ **SKIP**（S3 一致性） | 文件树 + 沙箱记录；S3 未启用 |
| 沙箱 sandbox | `/api/v1/aigc/sandbox` | 拒绝路径/资源上限测试 | `LANGNEXA_SANDBOX_ENABLED=False` | **SKIP** | 无真实 Docker 执行环境与 seccomp/镜像白名单，测试用例显式跳过 |
| 长期记忆 memory | `/api/v1/aigc/memory` | 记忆抽取/摘要/预算测试 | 无真实 embedding 服务 | **PASS**（自动）/ **SKIP**（真实向量） | `memory_embedding_model_id`/维度未配真实模型 |
| 治理 governance | `/api/v1/aigc/governance`、`/api/v1/monitor` | 路由/配额/审核/成本测试 | 外部审核 URL 空；无 PG 并发环境 | **PASS**（自动）/ **SKIP**（并发） | `test_phase2_m5_governance.py:359` 跳过真实并发 |
| 连接器 connectors | `/api/v1/aigc/connectors` | `tests/connectors` 80 passed | 见第 7 节 | **PASS**（自动）/ **SKIP**（真实服务） | OpenAPI/A2A/MCP |
| 工作流 workflow | `/api/v1/aigc/workflows` | 校验/运行/checkpoint 测试 | 无外部依赖 | **PASS** | checkpoint 保留 7d |
| 知识/检索 knowledge | `/api/v1/aigc/knowledge` | 解析/检索/向量测试 | pgvector 默认；Milvus 未启用 | **PASS**（pgvector）/ **SKIP**（Milvus） | 无真实 embedding |
| 语义模型/问数 analysis | `/api/v1/aigc/analysis` | 方言/只读策略/审核测试 | 无 MySQL/Oracle/SQL Server 实例 | **PASS**（自动）/ **SKIP**（信创库） | 见第 8 节 |
| 媒体 media | `/api/v1/aigc/media` | 状态机/失败语义测试 | 无真实媒体供应商 | **SKIP** | 见第 8 节 |
| 文件/OSS files | `/api/v1/aigc/oss` | LOCAL 路径测试 | 无 S3 | **PASS**（LOCAL）/ **SKIP**（S3） | 历史 S3 联调见第 5 节 |

## 7. external_service 与真实环境用例逐项状态（统一口径）

本轮（2026-12-04）执行 `uv run pytest -q -rs`，10 个 skip 的逐项信息如下。**全部为 SKIP，不记为 PASS。**

| 用例（文件:行） | 状态 | 实际数据源 | 服务版本 | 执行时间 | SKIP 原因 | 所需环境变量/前置 | owner |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `test_real_services.py:28` Milvus | SKIP | 无 | — | 2026-12-04 | 未设置 `LANGNEXA_TEST_MILVUS_URI` | 可写 Milvus 实例 + URI/可选 token | 后端/运维 |
| `test_real_services.py:39` S3/MinIO | SKIP | 无 | — | 2026-12-04 | 未设置 `LANGNEXA_TEST_S3_*` | endpoint/bucket/access/secret | 后端/运维 |
| `test_real_services.py:65` Docling | SKIP | 无 | — | 2026-12-04 | 未设置 `LANGNEXA_TEST_DOCLING_URL` | docling-serve 地址/可选 key | 后端/运维 |
| `test_real_services.py:72` MySQL | SKIP | 无 | — | 2026-12-04 | 未设置 `LANGNEXA_TEST_MYSQL_URL` | 只读账号连接串 | 后端/DBA |
| `test_real_services.py:79` Oracle | SKIP | 无 | — | 2026-12-04 | 未设置 `LANGNEXA_TEST_ORACLE_URL` | 只读账号连接串 | 后端/DBA |
| `test_real_services.py:86` SQL Server | SKIP | 无 | — | 2026-12-04 | 未设置 `LANGNEXA_TEST_SQLSERVER_URL` | 只读账号 + ODBC Driver 18 | 后端/DBA |
| `test_phase2_m5_analysis.py:649` MySQL 真实连接 | SKIP | 无 | — | 2026-12-04 | 无独立服务器且未配 `M5_MYSQL_DSN`；信创数据库 owner 未指定，驱动未启用 | MySQL 实例或信创库 + 驱动 | 业务 owner/ DBA |
| `test_phase2_m5_governance.py:359` 并发 | SKIP | SQLite（单写锁） | — | 2026-12-04 | 未设置 `LANGNEXA_TEST_POSTGRES_URL`，SQLite 无法复现并发 | 真实 PostgreSQL | 后端 |
| `test_phase2_m6_media.py:347` 媒体适配器 | SKIP | 无 | — | 2026-12-04 | 未配置真实媒体供应商 `LANGNEXA_MEDIA_TEST_PROVIDER` | 媒体 provider + 凭据 | 业务 owner |
| `test_phase2_m6_sandbox.py:242` 容器执行 | SKIP | 无 | — | 2026-12-04 | 未设置 `LANGNEXA_SANDBOX_TEST_IMAGE` / 有效 `LANGNEXA_SANDBOX_TEST_SECCOMP` | Docker + 镜像 + seccomp | 运维/安全 |

历史 2026-12-02 的 5 passed（MinIO/Milvus/Docling/MySQL/Oracle）见第 5 节，**本轮未复验**。

## 8. 媒体 / OCR / MinerU / 信创库 / IdP 专项状态

| 能力 | 代码/接口 | 本轮状态 | SKIP 原因 | 所需前置 | owner |
| --- | --- | --- | --- | --- | --- |
| 媒体 图片生成 | `/api/v1/aigc/media`，`media.entities`，`0021_media_tasks` | **SKIP** | `LANGNEXA_MEDIA_ENABLED=False`，无 provider/模型；`test_phase2_m6_media.py:347` 跳过 | 注册 `MediaAdapter` + provider 凭据 | 业务 owner |
| 媒体 视频生成 | 同上（video task） | **SKIP** | 同上；无真实视频供应商 | provider + 存储 | 业务 owner |
| OCR | `LANGNEXA_OCR_URL` / `REMOTE_OCR_URL` | **SKIP** | 两个 URL 均未配置；无 OCR 服务 | OCR 服务地址 + key | 运维 |
| MinerU | `LANGNEXA_MINERU_URL` | **SKIP** | 未部署 MinerU；`local_docling`/`mineru` 选择会显式失败 | MinerU 服务 + key | 运维 |
| 信创库 达梦 DM | `app/analysis/drivers.py`（未启用） | **SKIP** | 驱动未安装、owner 未指定 | DM 实例 + 驱动 + 只读账号 | 业务 owner / DBA |
| 信创库 人大金仓 Kingbase | 同上 | **SKIP** | 同上 | Kingbase 实例 + 驱动 | 业务 owner / DBA |
| 信创库 OceanBase | 同上 | **SKIP** | 同上 | OceanBase 实例 + 驱动 | 业务 owner / DBA |
| IdP / 联邦身份 | 仅规划；**无 `0022_federated_identity`** | **SKIP** | 无 IdP、无迁移；**SSO/联邦身份未实现**，`0022` 实为 `0022_accounts_membership`；默认单链 HEAD=0035 | IdP 选型 + owner 签收后从当前 head 追加迁移 | 产品 owner / 安全 |

> 以上 SKIP 项均在 `docs/phase2-customization-package.md` 的“未决项”中登记，状态为“未决/待 owner”，**未伪装为已批准或已实现**。
