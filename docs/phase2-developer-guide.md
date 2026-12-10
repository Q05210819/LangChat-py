# 开发者指南（二期）

## 1. 定位

面向 **二次开发者 / 集成方 / 前端与后端工程师**：如何调用二期 API、鉴权、处理统一信封与 SSE、扩展模型/向量/存储/解析/数据源、接入连接器与 MCP。契约以离线导出为准：`docs/contracts/openapi.json`（OpenAPI 3.1.0，147 paths）与 `docs/contracts/sse-events.md`。

## 2. 前置 / 权限

- 后端代码根：`backend/`（FastAPI + SQLAlchemy + Alembic，Python 3.12，`uv` 管理）。
- 前端：`frontend/apps/langnexa/`（Vben + Naive UI）。
- 鉴权：登录 `POST /api/v1/auth/login` 获取 `tokenValue`，请求头 `Authorization: <tokenValue>`；Agent 程序化调用可用 Agent API Key 走 `/v1/chat/completions`。
- 统一错误信封：`{code, message, data, requestId}`（`backend/app/api/errors.py:38-57`）。
- 迁移单链：`0001 → … → 0021_media_tasks → … → 0035_knowledge_hnsw_index`；不得私增迁移或占用已有序号（SSO 未实现，无 `0022_federated_identity`）。

## 3. 分步操作清单

### 3.1 本地起服务

1. 配置项统一前缀 `LANGNEXA_`，读取 `.env`，未知键忽略（`backend/app/settings.py:9`）。
2. 起依赖与迁移：`docker compose up -d postgres redis` → `cd backend && uv run alembic upgrade head`。
3. 起 API：`uv run uvicorn app.main:app --reload`（compose 中为 `--workers 1`）。
4. 自检：`GET /health/live`、`GET /health/ready`。

### 3.2 调用约定

1. REST：`/api/v1/*`，`Content-Type: application/json`；成功信封 `{"code":0,"message":"ok","data":...,"requestId":"..."}`。
2. OpenAI 兼容：`POST /v1/chat/completions` 返回标准 `choices`，错误用 `{"error":{...}}`（不走统一信封）。
3. 分页：查询参数 `page`/`pageSize`；列表信封 `data.items`/`data.total`。
4. 幂等与租约：Job/索引类以 `generation`/租约字段防重复；重试前先读状态。

### 3.3 SSE 集成

1. 请求 `Accept: text/event-stream` 或请求体 `"stream": true`。
2. 线格式（`backend/app/api/sse.py:22-93`）：每条事件一个完整 JSON 置于单行 `data:`；自定义事件嵌在 `choices[0].delta.event`；心跳 `: ping`；结束 `data: [DONE]`。
3. 客户端必须：按 `\n\n` 切帧、忽略 `:` 注释行、收到 `[DONE]` 关闭、断线按 `Last-Event-ID`（若提供）或全量重试。
4. 参考实现与事件字段清单见 `docs/contracts/sse-events.md`。

### 3.4 连接器 / MCP / A2A

1. OpenAPI 连接器：`POST /api/v1/aigc/connectors/openapi` 上传/指向规范；operation 须审批后才可调用。
2. SSRF 防护：内网/回环地址默认拒绝；超时与响应体上限强制；未知权限拒绝。
3. MCP：`/api/v1/aigc/mcp` 注册 server 与工具；A2A peer 同理。调用失败显式返回原因，不静默。

### 3.5 扩展点

| 扩展点 | 位置 | 机制 / 环境变量 |
| --- | --- | --- |
| 模型供应商 | `app/models/adapters.py` | `ProviderProfile` + 适配器；未知供应商 400 |
| 向量后端 | `app/knowledge/vectorstore.py` | `LANGNEXA_VECTOR_BACKEND=PGVECTOR|MILVUS` |
| 文件存储 | `app/files/factory.py` | `LANGNEXA_FILE_STORAGE=LOCAL|S3` |
| 文档解析 | `app/knowledge/docling.py` | `BUILTIN|DOCLING|AUTO`；可扩 MinerU/OCR |
| 数据源驱动 | `app/analysis/drivers.py` | 按需装驱动；未装 503 |
| 媒体适配器 | `app/media/` | 启用时注册 `MediaAdapter` |
| 沙箱 | `settings.py` | 镜像白名单 + seccomp |
| Job 执行 | `settings.py`+jobs | inline worker（并发 2）或外接 Celery（现关闭） |
| 品牌 token | `docs/phase2-brand-tokens.json` + `brand-theme.css` | 改 token 即改主题 |

### 3.6 数据库迁移

1. 新增迁移：`cd backend && uv run alembic revision -m "..."`，放 `backend/migrations/versions/`。
2. `down_revision` 指向当前 head；保持**单链**，禁止多 head。
3. 迁移必须可 `upgrade` 且对旧数据向前兼容；破坏性变更需 owner 批准并附回滚说明。
4. 校验：`uv run alembic heads` 应仅输出一个 `0035_knowledge_hnsw_index`。

### 3.7 测试

1. 后端：`cd backend && uv run pytest -q -rs`；外部服务用 marker `external_service`，需 `LANGNEXA_TEST_*` 环境变量。
2. 连接器子集：`uv run pytest tests/connectors -q -rs`。
3. 前端类型检查/构建：`pnpm --filter @vben/web-naive typecheck` / `build`。
4. 已知：早前全量回归曾有 **1 failed**（`test_crud_routes_menu_tree_and_cross_org_relations` 的 `/studio` 旧断言），已于 2026-12-04 仅改测试修正并复跑转绿（346 passed / 10 skipped / 0 failed），详见 `docs/integration-matrix.md`。

## 4. 演示脚本（可复演）

```bash
BASE=http://127.0.0.1:8080

# 登录拿 token
TOKEN=$(curl -s -X POST "$BASE/api/v1/auth/login" \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"<ADMIN_PASSWORD>"}' | python -c 'import sys,json;print(json.load(sys.stdin)["data"]["tokenValue"])')

# 统一信封示例
curl -s "$BASE/api/v1/aigc/knowledges" -H "Authorization: $TOKEN"

# SSE 流式（观察 data: 行与 [DONE]）
curl -N "$BASE/api/v1/chat/completions" \
  -H "Authorization: $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"<MODEL>","messages":[{"role":"user","content":"你好"}],"stream":true}'

# OpenAPI 离线校验（本地不启服务）
cd backend && uv run python -c \
 'import json; from app.main import app; print(len(app.openapi()["paths"]))'
```

## 5. 验收检查表

| # | 检查项 | 预期 | 通过判据 | 结果 |
| --- | --- | --- | --- | --- |
| D1 | 登录与信封 | 200 且 `data.tokenValue` 存在 | `code=0` | ☐ |
| D2 | OpenAPI 导出 | 147 paths | 与 `docs/contracts/openapi.json` 一致 | ☐ |
| D3 | SSE 帧格式 | 单行 `data:`，`delta.event` 嵌套 | `[DONE]` 正常结束 | ☐ |
| D4 | 连接器审批 | 未审批 operation 拒绝 | 显式错误码 | ☐ |
| D5 | SSRF 防护 | 内网地址被拒 | 明确报错 | ☐ |
| D6 | 扩展点切换 | `VECTOR_BACKEND`/`FILE_STORAGE` 生效 | 重启后路径正确 | ☐ |
| D7 | 迁移单 head | `alembic heads` 仅 `0035_knowledge_hnsw_index` | 无多 head | ☐ |
| D8 | 后端回归 | 346 passed / 10 skipped / 0 failed | 与 `docs/integration-matrix.md` 一致 | ☐ |
| D9 | 前端构建 | typecheck/build 退出 0 | 产物可加载 | ☐ |

> 真实外部服务（模型/OCR/MinerU/信创库/IdP/媒体）本机未配置为 SKIP；详见 `docs/integration-matrix.md` 与 `docs/capacity-report.md`。