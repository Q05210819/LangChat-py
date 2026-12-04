# 业务用户指南（二期）

## 1. 定位

面向 **普通用户（role_user）** 与 **数据分析师（role_analyst）**：使用市场应用、知识库、长期记忆、工作空间、工作流与图片创作。所有菜单路径均来自当前已交付前端（`backend/app/auth/seed.py`、`frontend/apps/langchat/src/router/routes/static/index.ts`）。

> 普通用户默认可见：智能应用（Agent/提示词/知识库/智能问数/工作流/记忆/工作空间/知识处理）、图片创作；分析师额外可见语义模型与数据源。若菜单缺失，是角色授权问题，请联系管理员。

## 2. 前置 / 权限

- 已登录：`/login`。
- 角色 `role_user` 或 `role_analyst`；数据范围由管理员配置（org / department / self / private）。
- 记忆默认仅本人可见（PRIVATE）；组织共享需管理员开启。
- 图片创作默认关闭（`media_enabled=False`），未启用时页面会明确提示不可用，不会伪造产物。

## 3. 分步操作清单

### 3.1 市场应用与对话

1. 进入 **应用市场**：`/market`（`GET /api/v1/market/agents`）。
2. 选择已上架应用，进入对话：`/market/:agentId/chat`；流式回复逐字显示，工具/检索事件以事件形式下发。
3. 也可在 **智能应用 → Agent管理** `/agents` 使用自己可用的 Agent；构建页 `/agents/:id/builder`。

### 3.2 知识库

1. **智能应用 → 知识库**：`/knowledges`（`GET/POST /api/v1/aigc/knowledges`）。
2. 文档列表：`/knowledge/docs`；上传：`/knowledge/docs/upload`（`POST /api/v1/aigc/docs/upload`）。
3. 预览：`/knowledge/docs/:docsId/preview`；分段查看/启停：`GET/PUT /api/v1/core/knowledges/{knowledge_id}/segments`。
4. 触发索引：`POST /api/v1/core/knowledges/{knowledge_id}/index`；轮询 `GET /api/v1/core/knowledges/{knowledge_id}/index-status`。
5. **知识处理** `/knowledge/processing` 查看解析/索引进度；解析失败会显示原因（如无文本 `DOC_NO_TEXT`），不会静默成功。

### 3.3 长期记忆

1. **智能应用 → 记忆管理**：`/memory`（`GET /api/v1/aigc/memory`）。
2. 查看候选记忆并确认：`POST /api/v1/aigc/memory/{memory_id}/confirm`。
3. 设置保留与开关：`GET/PUT /api/v1/aigc/memory/settings`；清空：`POST /api/v1/aigc/memory/clear`。
4. 默认保留 180 天；自动抽取默认关闭，需在设置中 opt-in。

### 3.4 工作空间与产物

1. **智能应用 → 工作空间**：`/workspace`（`GET/POST /api/v1/aigc/workspaces`）。
2. 文件树：`GET /api/v1/aigc/workspaces/{workspace_id}/files`；上传：`POST .../files`；删除：`DELETE .../files/{file_id}`。
3. 产物（图片/文档/导出）通过 OSS：`GET /api/v1/aigc/oss`，下载 `GET /api/v1/aigc/oss/{file_id}/content`。
4. 沙箱默认关闭；如需执行脚本，须管理员启用并配置镜像/seccomp。

### 3.5 工作流

1. **智能应用 → 工作流**：`/workflows`（`GET/POST /api/v1/aigc/workflows`）。
2. 从模板创建：`POST /api/v1/aigc/workflows/from-template`；校验 `POST .../validate`；发布 `POST .../publish`。
3. 试跑：`POST /api/v1/aigc/workflows/{workflow_id}/test-runs`；运行记录/修订：`GET .../revisions`。

### 3.6 智能问数（用户/分析师）

1. **智能应用 → 智能问数**：`/data-analysis`；目录 `GET /api/v1/core/data-analysis/catalog`。
2. 提问走流式：`POST /api/v1/core/data-analysis/chat/stream`；生成 SQL 若需审核，进入 **查询审核** `/analysis/query-reviews`（分析师可见审核入口）。
3. 分析师可在 `/analysis/semantic-models` 维护语义模型。

### 3.7 图片创作

1. **图片创作 → 图片生成** `/studio/image-generation`、**图片识别** `/studio/ocr`、**视频生成** `/studio/video`。
2. 媒体供应商未配置时返回明确不可用（`MEDIA_PROVIDER_UNAVAILABLE`/503），**不会**生成假图片/假视频。

## 4. 演示脚本（可复演）

```bash
BASE=http://127.0.0.1:8080
TOKEN='<TOKEN>'

# 市场应用
curl -s "$BASE/api/v1/market/agents" -H "Authorization: $TOKEN"

# 知识库 → 文档 → 索引状态
curl -s "$BASE/api/v1/aigc/knowledges" -H "Authorization: $TOKEN"
curl -s "$BASE/api/v1/aigc/docs" -H "Authorization: $TOKEN"
curl -s "$BASE/api/v1/core/knowledges/<KNOWLEDGE_ID>/index-status" -H "Authorization: $TOKEN"

# 记忆
curl -s "$BASE/api/v1/aigc/memory" -H "Authorization: $TOKEN"
curl -s "$BASE/api/v1/aigc/memory/settings" -H "Authorization: $TOKEN"

# 工作空间与产物
curl -s "$BASE/api/v1/aigc/workspaces" -H "Authorization: $TOKEN"
curl -s "$BASE/api/v1/aigc/oss" -H "Authorization: $TOKEN"

# 工作流
curl -s "$BASE/api/v1/aigc/workflows" -H "Authorization: $TOKEN"
```

流式对话（SSE）示例：

```bash
curl -N "$BASE/api/v1/chat/completions" \
  -H "Authorization: $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"<MODEL>","messages":[{"role":"user","content":"你好"}],"stream":true}'
```

## 5. 验收检查表

| # | 检查项 | 预期 | 通过判据 | 结果 |
| --- | --- | --- | --- | --- |
| U1 | 市场加载 | `/market` 列出应用 | 可进入对话 | ☐ |
| U2 | 流式对话 | 回复逐字出现，结束 `[DONE]` | 无断流/丢事件 | ☐ |
| U3 | 知识库 CRUD | `/knowledges` 可增删改 | 列表刷新正确 | ☐ |
| U4 | 文档上传/预览 | `/knowledge/docs/upload` → `/knowledge/docs/:id/preview` | 预览内容与原文一致 | ☐ |
| U5 | 索引状态 | `/knowledge/processing` 显示进度 | 完成/失败原因明确 | ☐ |
| U6 | 记忆 | `/memory` 可确认/清空 | 仅本人可见 | ☐ |
| U7 | 工作空间 | `/workspace` 文件树可上传/删除 | 产物可下载 | ☐ |
| U8 | 工作流 | `/workflows` 可创建/校验/发布 | 试跑成功或明确失败 | ☐ |
| U9 | 智能问数 | `/data-analysis` 返回结果/SQL | 需审核时进入审核 | ☐ |
| U10 | 图片创作 | `/studio/*` 打开 | 未配置时明确不可用，不伪造 | ☐ |
| U11 | 权限边界 | 普通用户不可见治理/系统管理 | URL 直达被拒 | ☐ |

> 记忆/检索的真实向量、占位媒体供应商、真实模型延迟等未配置项为 SKIP，见 `docs/integration-matrix.md`。