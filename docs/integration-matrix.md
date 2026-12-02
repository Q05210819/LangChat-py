# 集成矩阵（T13 / M7）

状态：代码实现与受控上游自动验证完成；真实外部服务联调待按本文件条件配置。任何一项只有在真实服务上跑通对应测试后，才能把“真实联调”从“待配置”改为“通过”。

本矩阵对应 `docs/07-claude-execution-plan.md` 的 T13/M7 与 `docs/06-implementation-tasks.md` 的 M7：每种连接都记录实现、自动验证、真实联调三栏；没有凭据或测试库的项明确列为待联调，不视为完全验收。

## 状态口径

- **代码实现**：生产代码路径存在，且接入既有的权限/状态流程（不绕过知识库可见性、文件权限或只读 SQL 策略）。
- **自动验证**：在 `backend/` 运行 `uv run pytest tests/connectors -q`，以 `httpx.MockTransport` 或注入 runner 模拟受控上游，断言请求形状、认证、错误映射与失败语义。当前 **80 passed，6 skipped**；6 个跳过项均为显式 `external_service` 标记，未设置环境变量时以中文原因跳过。
- **真实联调**：需要真实服务/凭据。当前环境无 PostgreSQL、Redis、Milvus、S3、Docling、LibreOffice 与真实模型服务，故全部为“待配置”。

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

实现 `app/knowledge/milvus.py`，选择器 `app/knowledge/vectorstore.py`（`LANGCHAT_VECTOR_BACKEND=PGVECTOR|MILVUS`，未知值 `KNOWLEDGE_VECTOR_BACKEND_UNSUPPORTED`）。使用 Milvus REST v2（`/v2/vectordb/...`），不依赖 Milvus SDK；集合按索引代际（generation）命名，检索先按 `knowledge_id` 过滤，再回 SQL 校验启用状态与 `content_revision`，与 pgvector 路径语义一致。

| 项 | 代码实现 | 自动验证（`tests/connectors/test_milvus_store.py`，10 项） | 真实联调 |
| --- | --- | --- | --- |
| 集合创建/写入 | 维度 + `COSINE` + `AUTOINDEX`；按代际建集合；`clear/add_many` | 建集合、加载、插入载荷与主键 | 待配置：真实 Milvus |
| 检索过滤 | `knowledge_id in [...]`；SQL 水合时丢弃停用/旧 revision | 过滤表达式、输出字段、命中水合 | 待配置：真实 Milvus |
| 维度校验 | 集合维度与代际维度不一致时 `KNOWLEDGE_VECTOR_DIMENSION_MISMATCH` | 检索前报错 | 待配置：真实 Milvus |
| 认证/错误 | `KNOWLEDGE_VECTOR_NOT_CONFIGURED`（503）、`AUTH_FAILED`（502）、`RATE_LIMITED`（429）、`TIMEOUT`（504）、`UNAVAILABLE`/`UPSTREAM_ERROR`/`INVALID_RESPONSE`（502） | HTTP 状态与 Milvus 逻辑 `code != 0` 均不当作成功；错误消息不含 token | 待配置：真实 Milvus |

## 文件存储（S3）

实现 `app/files/s3.py`（标准库 SigV4，无 AWS SDK），选择器 `app/files/factory.py`（`LANGCHAT_FILE_STORAGE=LOCAL|S3`）。S3 配置不完整时以 `FILE_STORAGE_NOT_CONFIGURED`（503）失败，不回退本地卷。上传因 SigV4 需签名负载哈希而缓冲至上限，下载保持流式；对象键由服务端生成，客户端不可指定。

| 项 | 代码实现 | 自动验证（`tests/connectors/test_s3_storage.py`，13 项） | 真实联调 |
| --- | --- | --- | --- |
| 签名 | SigV4 头签名；路径/虚拟主机风格；自定义 endpoint | 已知答案向量校验签名 | 待配置：真实 S3/MinIO |
| 写入/读取/存在/删除 | 大小与空文件校验；404 语义；删除幂等 | 请求方法/URL/头、空文件与超限、缺失对象 | 待配置：真实 S3/MinIO |
| 认证/错误 | `FILE_STORAGE_AUTH_FAILED`（502）、`RATE_LIMITED`（429）、`ERROR`（502）、`TIMEOUT`（504）、`UNAVAILABLE`（502） | 状态映射；错误消息不含上游正文/密钥 | 待配置：真实 S3/MinIO |
| 工厂 | `LOCAL` 默认；`S3` 需 endpoint/bucket/access/secret 齐全 | 默认本地、缺项失败 | 待配置：真实 S3/MinIO |

## 文档解析（Docling / 旧 Office）

实现 `app/knowledge/docling.py`，由 `LANGCHAT_DOCUMENT_PARSER=BUILTIN|DOCLING|AUTO` 选择。`BUILTIN` 完全本地；`DOCLING` 将存储对象 POST 到 `/v1/convert/file` 并映射 `document.md_content`；`AUTO` 仅在 `DOCLING_NOT_CONFIGURED`/`DOCLING_UNAVAILABLE`/`DOCLING_TIMEOUT` 时回退内置解析，并写入显式 `DOCLING_FALLBACK:` warning。认证失败、限流、响应格式错误与空文档绝不回退，避免把坏配置伪装成“已索引空文档”。远程（S3）对象先按原文件名落地临时目录再解析，标题始终取自原始文件名。旧版 `.doc/.xls/.ppt` 通过配置的 LibreOffice 命令转换到临时目录，未配置时 `DOC_CONVERTER_UNAVAILABLE`（503），转换无输出同样失败。

| 项 | 代码实现 | 自动验证（`tests/connectors/test_docling_parser.py`，18 项） | 真实联调 |
| --- | --- | --- | --- |
| `BUILTIN` | 本地解析器 | 本地文件解析、标题来源 | 无需外部服务 |
| `DOCLING` | HTTP 转换；`X-Api-Key`；超时 | 请求端点/文件名/鉴权；`md_content` → 块 | 待配置：真实 Docling 服务 |
| `AUTO` | 仅可用性类失败回退 | 回退与 warning；认证/内容/空文档不回退 | 待配置：真实 Docling 服务 |
| 失败语义 | `DOCLING_*` 错误码；空文档 `DOC_NO_TEXT` | 不产生空文档假成功 | 待配置：真实 Docling 服务 |
| 旧 Office | `shlex` 拆分命令；`--headless --convert-to --outdir`；超时终止 | 注入 runner 验证 argv/输出/超时/缺命令/无输出 | 待配置：真实 LibreOffice |
| 远程对象 | S3/远程流式落地临时文件，结束后清理 | 临时文件命名与清理 | 待配置：真实 S3 + 解析服务 |

## 关系数据库驱动（问数）

驱动与方言差异在 `app/analysis/{drivers,executor,datasources}.py`。PostgreSQL（`psycopg`）随默认依赖安装；MySQL/Oracle/SQL Server 为按需安装，未安装时 `ANALYSIS_DRIVER_UNAVAILABLE`（503），不尝试其他驱动。所有查询仍经过只读 SQL 策略与结果上限，不因驱动不同而放宽。

| 数据库 | 代码实现 | 自动验证（`tests/connectors/test_datasource_drivers.py`，17 项） | 真实联调 |
| --- | --- | --- | --- |
| `POSTGRESQL` | `postgresql+psycopg`；默认依赖 | URL 构建；只读事务；SQL 策略 | 待配置：真实 PostgreSQL（本机无） |
| `SQLITE` | `sqlite+aiosqlite`；测试与本地文件库 | URL 构建；只读策略；策略拒绝写语句 | 自动验证即真实运行（本地文件库） |
| `MYSQL` | `mysql+asyncmy`；`charset=utf8mb4`；`SET SESSION TRANSACTION READ ONLY` + `MAX_EXECUTION_TIME` | 缺驱动 503；URL 参数；方言只读守卫 | 待配置：安装 `asyncmy` + 真实 MySQL |
| `ORACLE` | `oracle+oracledb`；`service_name`；`SET TRANSACTION READ ONLY` | 缺驱动 503；URL 参数；方言只读守卫 | 待配置：安装 `oracledb` + 真实 Oracle |
| `SQLSERVER` | `mssql+aioodbc`；ODBC Driver 18；`SET LOCK_TIMEOUT` | 缺驱动 503；URL 参数；方言只读守卫 | 待配置：安装 `aioodbc` + ODBC 驱动 + 真实 SQL Server |
| 其他类型（如 `MONGODB`） | 明确不支持 | `ANALYSIS_DRIVER_UNSUPPORTED`（400） | 非本期范围 |

## 真实联调所需条件

以下测试位于 `backend/tests/connectors/test_real_services.py`，均标记 `external_service`；未设置对应环境变量时以中文原因跳过，不冒充通过。设置后运行：

```bash
cd backend
uv run pytest tests/connectors/test_real_services.py -q -m external_service
```

| 测试 | 环境变量 | 还需要 |
| --- | --- | --- |
| Milvus | `LANGCHAT_TEST_MILVUS_URI`、可选 `LANGCHAT_TEST_MILVUS_TOKEN` | 可写的 Milvus 实例 |
| S3 | `LANGCHAT_TEST_S3_ENDPOINT`、`LANGCHAT_TEST_S3_BUCKET`、`LANGCHAT_TEST_S3_ACCESS_KEY`、`LANGCHAT_TEST_S3_SECRET_KEY`、可选 `LANGCHAT_TEST_S3_REGION` | 测试桶与最小权限凭据 |
| Docling | `LANGCHAT_TEST_DOCLING_URL`、可选 `LANGCHAT_TEST_DOCLING_API_KEY` | 运行中的 Docling HTTP 服务 |
| MySQL | `LANGCHAT_TEST_MYSQL_URL` | 只读测试账号 |
| Oracle | `LANGCHAT_TEST_ORACLE_URL` | 只读测试账号 |
| SQL Server | `LANGCHAT_TEST_SQLSERVER_URL` | 只读测试账号与 ODBC Driver 18 |

## 可选服务默认状态

`compose.yaml` 只包含一期必需服务（PostgreSQL + pgvector、Redis、迁移/初始化、API、Nginx）。Milvus、S3/MinIO、Docling、LibreOffice、额外数据库驱动均**不在默认启动集合**内；启用方式、环境变量与真实连接步骤见 `deploy/optional-services.md`。这与 `docs/03-local-capacity.md` 的“重组件按需或外接运行”一致。
