# 二期定制交付包（Customization Package）

## 签收区块

| 项目 | 内容 |
| --- | --- |
| 包版本 | 1.0.0（对应 `phase2-m8`，2026-12-04） |
| 需求边界签收人 | **未签收（待 owner 确认签收人）** |
| 签收状态 | **未签收** |
| 签收日期 | — |
| 备注 | 本文第 10 节“未决项”未获批准前，不视为需求已冻结；未决项一律标“未决/待 owner”。 |

> 本包描述的是**已实现的二期能力**与**待 owner 决策的边界**。已确认项映射到 WS / migration / API / owner / 验收；未决项不得被解读为已批准或已实现。

---

## 1. 需求清单（签字版，待签收）

优先级：P0 = 二期验收必需；P1 = 应有；P2 = 可选增强。

| # | 需求 | 优先级 | 验收标准 | 状态 |
| --- | --- | --- | --- | --- |
| R1 | 部门 / 数据范围 / RBAC | P0 | 部门树 CRUD；资源按 org/department/self 范围过滤；内置角色不可删改 | 已实现 |
| R2 | Agent 应用类型与不可变提示词修订 | P0 | CHAT 应用可创建/上下架；修订不可变；模板复用 | 已实现 |
| R3 | 工作流编排与持久运行 | P0 | 保存/发布/运行；checkpoint 可恢复/回放；节点/边/深度上限生效 | 已实现 |
| R4 | 连接器（OpenAPI / 自定义 / A2A / MCP） | P0 | operation 审批；SSRF 防护；超时/响应体上限；未知权限拒绝 | 已实现 |
| R5 | 知识处理与检索 | P0 | 上传→解析→分段→索引；解析指纹；pgvector 检索；keyword 镜像 | 已实现（真实 embedding 待配） |
| R6 | 长期记忆 | P1 | CRUD / 擦除 / 用户设置；组织共享需管理员显式开启 | 已实现（真实向量待配） |
| R7 | 治理（路由/配额/内容安全/成本/安全审计） | P0 | 配额与策略生效；外部审核 fail-closed；安全事件只增；成本告警 | 已实现 |
| R8 | 智能问数与查询审核 | P0 | 语义模型；prepare→approve→execute；只读 SQL 策略；行范围 | 已实现 |
| R9 | 工作区与沙箱 | P1 | 文件树/产物下载；沙箱默认关闭，启用需真实 Docker + seccomp + 镜像白名单 | 已实现（沙箱默认关） |
| R10 | 媒体任务（图片/视频） | P2 | 默认关闭；无 provider 返回明确 503；启用需注册适配器 | 已实现（默认关） |
| R11 | 品牌 token 与主题 | P1 | 六类 token；登录/工作台/市场浅暗双色；仅消费设计系统 | 已实现 |
| R12 | 三角色指南 + 演示脚本 + 验收表 | P1 | 管理员/用户/开发者三份，路径真实可复演 | 已实现 |
| R13 | 升级/备份/恢复 runbook 与演练 | P0 | 当前 HEAD=0035；0011→0021 为历史演练，Wave 5 自动化演练含 0032→0033 回环；0034/0035 经真实 PG upgrade/downgrade 验证；向量/OSS 部分 SKIP 注明 | 已实现（部分 SKIP） |
| R14 | IdP / 联邦身份（SSO） | P2 | **未实现**；不存在 `0022_federated_identity`（0022 实为 `0022_accounts_membership`）；启用需 owner 选型并另行设计迁移 | **未决/待 owner** |
| R15 | 信创库（达梦/金仓/OceanBase） | P2 | 驱动 + 实例 + 只读账号接入 | **未决/待 owner** |
| R16 | 媒体/模型计费 | P2 | 计费口径、通知渠道 | **未决/待 owner** |

---

## 2. 架构 / 模块图

```text
浏览器 (Vben + Naive UI + vxe)
  │  REST /api/v1/*（统一信封 {code,message,data,requestId}）
  │  SSE  /api/v1/aigc/*（OpenAI chunk + delta.event）
  ▼
FastAPI (backend/app)
  ├─ api/            errors.py（信封） sse.py（SSE 线格式）
  ├─ auth/           RBAC、部门、数据范围、菜单/路由
  ├─ agents/ prompts/ 应用类型、不可变修订
  ├─ workflows/      编排、运行、checkpoint
  ├─ connectors/ a2a/ mcp/  OpenAPI/自定义/A2A/MCP
  ├─ knowledge/      解析、分段、检索（pgvector/Milvus）
  ├─ memory/         长期记忆、摘要、向量
  ├─ governance/     路由/配额/审核/成本/安全事件
  ├─ analysis/       语义层、只读 SQL、查询审核
  ├─ workspace/ sandbox/  文件树、容器执行
  ├─ media/          图片/OCR/视频任务
  ├─ models/         供应商适配器
  └─ jobs/ observability/
  ▼
PostgreSQL 16 + pgvector  ←→  Redis（租约/心跳）
  │                              │
  ├─ LOCAL 文件卷 / 可选 S3       └─ 内联 Job worker（默认 2 并发）
  └─ 可选 Milvus / Docling / MinerU / OCR / 信创库 / IdP
```

---

## 3. 实体字段 / 权限矩阵

### 3.1 核心实体（字段为节选，完整定义见 `docs/contracts/openapi.json`）

| 实体 | 关键字段 | 说明 |
| --- | --- | --- |
| `Organization` | `id`, `name` | 默认 `org_default` |
| `Department` | `id`, `organization_id`, `parent_id`, `name` | 部门树 |
| `User` / `UserRole` | `id`, `department_id`, `role_id` | 用户与角色 |
| `Role` / `Menu` | `id`, `code`, `permission` | 内置角色不可编辑/删除 |
| `Agent` / `AgentRevision` | `id`, `app_type`, `status`, 修订不可变 | CHAT 等应用 |
| `Prompt` / `PromptRevision` | `id`, 不可变修订 | 模板 |
| `Workflow` / `WorkflowRun` / `WorkflowCheckpoint` | `id`, `status`, `run_id`, `node`, `state` | checkpoint 保留 7d |
| `Connector` / `McpServer` / `A2APeer` | `id`, `operations`, `approved` | 审批 + SSRF 防护 |
| `Knowledge` / `Docs` / `Segment` / `SegmentVector` | `id`, `content_revision`, `generation` | 索引代际 |
| `Memory` / `MemoryEmbedding` | `id`, `user_id`, `model_id`, `dimension` | 长期记忆 |
| `GovQuota` / `SecurityEvent` / `CostAlert` | `id`, `scope`, `severity` | 治理 |
| `DataSource` / `SemanticModel` / `QueryReview` | `id`, `row_scope`, `status` | 问数 |
| `WorkspaceNode` / `SandboxExecution` | `id`, `path`, `status` | 工作区/沙箱 |
| `MediaTask` | `id`, `kind`, `status`, `provider` | 媒体任务 |

### 3.2 权限矩阵（资源 × 角色 × 数据范围）

| 资源 | ADMIN | OPS | ANALYST | USER | 数据范围 |
| --- | --- | --- | --- | --- | --- |
| 用户/角色/菜单/部门 | 全部 | 读 | 读 | 本人 | org / department / self |
| Agent / 提示词 | 全部 | 读 | 读 | 用 | org / department |
| 知识库 | 全部 | 读 | 读 | 读/用 | org / department / private |
| 工作流 | 全部 | 读 | 读 | 用 | org / department |
| 连接器 / MCP / 数据源 | 全部 | 管理 | 读 | 无 | org |
| 治理（配额/审核/成本/安全） | 全部 | 管理 | 无 | 无 | org |
| 记忆 | 全部 | 无 | 无 | 本人 | private（组织共享需显式开启） |
| 工作区 / 沙箱 | 全部 | 读 | 读 | 本人 | self |
| 媒体任务 | 全部 | 读 | 无 | 用（默认关） | org / self |

> 角色授权由 `backend/app/auth/seed.py` 的 `_ROLE_MENUS` 落地（`role_admin` 为全部权限；`role_user` / `role_ops` / `role_analyst` 见代码）。

---

## 4. API / SSE 契约

- OpenAPI 离线导出：`docs/contracts/openapi.json`（OpenAPI 3.1.0，**147 paths**，355,567 bytes；由 `app.main.app.openapi()` 离线生成，未启动服务）。
- SSE 线格式：`docs/contracts/sse-events.md`（依据 `backend/app/api/sse.py:22-93`）。
- 统一信封：`{code, message, data, requestId}`（`backend/app/api/errors.py:38-57`）；`/v1/...` OpenAI 兼容面使用 `{"error": {...}}`。
- SSE：每个事件是完整 JSON，放在单条 `data:` 行；自定义事件嵌套在 `choices[0].delta.event`；心跳 `: ping`；结束 `data: [DONE]`。

主要路由前缀（来自 OpenAPI）：

| 前缀 | path 数 | 能力 |
| --- | --- | --- |
| `/api/v1/aigc` | 87 | agents/prompts/knowledge/memory/workspace/workflows/connectors/mcp/media/... |
| `/api/v1/auth` | 16 | 登录、路由、菜单、角色、部门 |
| `/api/v1/datasources` | 12 | 数据源与语义模型 |
| `/api/v1/core` | 9 | 核心能力（数据分析等） |
| `/api/v1/query-reviews` | 5 | 查询审核 |
| `/api/v1/departments` | 3 | 部门 |
| `/api/v1/chat` | 4 | 会话 |
| `/api/v1/market` | 2 | 应用市场 |
| `/api/v1/image`、`/api/v1/video`、`/api/v1/media` | 各 1–2 | 媒体 |
| `/api/v1/monitor`、`/api/v1/explore` | 各 1 | 监控/概览 |
| `v1/chat/completions` | 1 | OpenAI 兼容入口 |

---

## 5. 可配置项 / 扩展点

| 扩展点 | 位置 | 机制 |
| --- | --- | --- |
| 模型供应商 | `app/models/adapters.py` | `ProviderProfile` + 适配器；未知供应商显式 400 |
| 向量后端 | `app/knowledge/vectorstore.py` | `LANGNEXA_VECTOR_BACKEND=PGVECTOR|MILVUS` |
| 文件存储 | `app/files/factory.py` | `LANGNEXA_FILE_STORAGE=LOCAL|S3` |
| 文档解析 | `app/knowledge/docling.py` | `BUILTIN|DOCLING|AUTO`；可扩展 MinerU/OCR |
| 数据源驱动 | `app/analysis/drivers.py` | 按需安装驱动；未装显式 503 |
| 媒体适配器 | `app/media/` | 启用时注册 `MediaAdapter` |
| 沙箱镜像 | `settings.py` | 镜像白名单 + seccomp profile |
| Job 执行 | `settings.py` + jobs | inline worker 或外接 Celery（当前关闭） |
| 品牌 token | `docs/phase2-brand-tokens.json` + `brand-theme.css` | 改 token 即改主题，不动页面 |

---

## 6. 第三方依赖与环境

| 类别 | 依赖 | 当前状态 | 启用条件 |
| --- | --- | --- | --- |
| 数据库 | PostgreSQL 16 + pgvector 0.8.0 | 默认包含 | `compose.yaml` |
| 缓存 | Redis 7.4.2 | 默认包含 | `compose.yaml` |
| 模型供应商 | OpenAI/DeepSeek/DashScope/智谱/火山/MiniMax/Gemini/Ollama | **无凭据，SKIP** | Key + 模型 |
| 向量库 | Milvus | 未启用（默认 pgvector） | `LANGNEXA_VECTOR_BACKEND=MILVUS` + URI |
| 对象存储 | MinIO/S3 | 未启用（默认 LOCAL） | `LANGNEXA_FILE_STORAGE=S3` + 桶/凭据 |
| 解析 | Docling / MinerU | 未部署 | `DOCLING_URL` / `MINERU_URL` |
| OCR | 本地/远程 OCR | 未部署 | `OCR_URL` / `REMOTE_OCR_URL` |
| 关系库 | MySQL / Oracle / SQL Server / 信创库 | 仅自动测试；未联真实实例 | 驱动 + 只读账号 |
| IdP | OIDC/SAML | 未选型 | owner 签收后建 0022 |
| 媒体 | image/video provider | 默认关闭 | `MEDIA_ENABLED` + provider 适配器 |

---

## 7. 数据迁移 / 回滚策略

- 默认单链：`0001 → … → 0021_media_tasks → … → 0035_knowledge_hnsw_index`；`alembic upgrade head` 到 **0035**（以 `alembic heads` 为准）。
- SSO / 联邦身份**未实现**：不存在 `0022_federated_identity`；`0022` 实际是 `0022_accounts_membership`。如需 IdP，须 owner 选型后另行设计迁移，不得占用已有序号。
- 升级前备份：数据库（`pg_dump -Fc --no-owner`）+ 文件卷（`tar`）+ 主密钥/版本，三者同时点。
- 回滚边界：只承诺 schema 可逆部分；数据回退用备份恢复或 forward fix；不默认重建库。
- 完整步骤见 `docs/phase2-upgrade-runbook.md`；演练结果见 `docs/restore-report.md`（2026-12-04 schema 级 PASS；向量/OSS/在途 Job 数据级 SKIP）。

---

## 8. 部署 / 联调计划

| 形态 | 组成 | 适用 |
| --- | --- | --- |
| 默认轻量 compose | PostgreSQL+pgvector、Redis、API（1 worker）、Nginx | 一期/二期默认；重任务内联 |
| 解析器 profile | + Docling / MinerU / OCR | 需要复杂文档解析时 |
| 向量 profile | + Milvus standalone（etcd+MinIO） | 大规模向量 |
| 对象存储 profile | + MinIO/S3 | 多实例/共享存储 |
| GPU / worker profile | + 独立 worker（Celery）、+ GPU 媒体/embedding | 重任务隔离、媒体生成 |

联调顺序：配置加载自检 → 迁移 → 健康检查 → 登录/权限 → 各能力域 smoke → 真实外部服务（有环境才跑）。缺口时**停止并列出缺项**。

---

## 9. 里程碑 / 估算假设

| 里程碑 | 内容 | 状态 |
| --- | --- | --- |
| M1 基础/权限 | 部门、范围、RBAC | 完成 |
| M2 工作流 | 编排、运行、checkpoint | 完成 |
| M3 连接器 | OpenAPI/A2A/MCP | 完成（自动验证） |
| M4 知识/解析 | 解析、检索、OCR/MinerU 接入点 | 完成（真实解析器待部署） |
| M5 治理/问数 | 治理、语义、审核 | 完成 |
| M6 工作区/沙箱/媒体 | 工作区、沙箱、媒体 | 完成（沙箱/媒体默认关） |
| M7 前端整合 | 二期页面/菜单/E2E | 完成（E2E 11 passed 2026-12-02） |
| M8 交付验收 | 文档、品牌、回归、演练 | 本轮 |

估算假设：工作量为已完成实现的盘点，不含未决项（IdP/信创库/媒体计费）的增量开发；真实外部联调时间取决于 owner 提供环境的时间。

---

## 10. 风险 / 未决项（未决不伪装已批准）

| # | 事项 | 状态 | 影响 | 需谁决策 |
| --- | --- | --- | --- | --- |
| U1 | IdP / 联邦身份（SSO） | **未决/待 owner** | **SSO / 联邦身份未实现**；不存在 `0022_federated_identity`（0022 为 `0022_accounts_membership`）；单链保持 0035 | 产品/安全 owner |
| U2 | 信创库（达梦/金仓/OceanBase） | **未决/待 owner** | 问数不支持信创库 | 业务 owner / 采购 |
| U3 | 媒体/模型计费口径与通知渠道 | **未决/待 owner** | 媒体默认关闭；费用不按 0 伪造 | 产品/财务 owner |
| U4 | 真实模型/媒体/OCR/MinerU 联调 | **未决/待环境** | 相关项保持 SKIP | 运维/业务 owner |
| U5 | 沙箱启用（Docker + seccomp + 镜像白名单） | **未决/待环境** | 默认关闭，拒绝执行 | 运维/安全 owner |
| U6 | 备份/保留矩阵中 workspace/media/OSS 90d、backup 30d 是否入代码强制 | **未决/待 owner** | 当前为计划约定，未强制 | 产品/合规 owner |
| U7 | 需求边界签收人 | **未签收** | 本包不能视为冻结 | 产品/业务 owner |

已知风险：

- 后端全量回归 **346 passed / 10 skipped / 0 failed**（2026-12-04 修复后复跑；同轮首跑曾 1 failed：`test_crud_routes_menu_tree_and_cross_org_relations` 的 `/studio` 旧断言，经 owner 批准仅改测试后转绿，历史见 `docs/integration-matrix.md`）。
- 向量检索：`0035` 已为现有 pgvector collection 建 HNSW 余弦索引（新集合由 `VectorStore` 懒建）；可设 `LANGNEXA_KNOWLEDGE_VECTOR_HNSW_ENABLED=False` 回退精确扫描；超 2000 维仍为精确扫描。
- 重任务与 API 同进程（单 worker、内联 Job 并发 2），索引会拖慢聊天（实测吞吐 -53%）。
- 前端 E2E 仅覆盖一期页面与部分二期菜单，二期深层页面未做逐页权限回归。