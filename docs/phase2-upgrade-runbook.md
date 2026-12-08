# 二期升级运维手册（Upgrade Runbook）

> 适用：LangChat-py 二期（phase2）从一期 0011 基线升级到当前默认 HEAD（`0036_content_check_keyver`）。
> 本轮演练执行：2026-12-04；工程版本：`phase2-m8` 分支（HEAD 见文末）。
> 本文所有命令中的 `<...>` 均为占位符，**不得**替换为真实生产凭据并提交到仓库。

## 1. 迁移链与 HEAD 判定

### 1.1 默认部署（未选 IdP）

默认单链，`alembic upgrade head` 走到 **HEAD = `0036_content_check_keyver`**。一期至二期 M8 的版本文件与顺序如下（`backend/migrations/versions/`）；0022–0036 见 §1.1.1：

| 序号 | revision | 文件 | 内容 |
| --- | --- | --- | --- |
| 11 | `0011_observability` | `0011_observability.py` | 观测维度与计费快照（一期基线） |
| 12 | `0012_departments_scopes` | `0012_departments_scopes.py` | 部门、数据范围及既有资源部门列 |
| 13 | `0013_apps_prompts` | `0013_apps_prompts.py` | Agent 应用类型与提示词模板 |
| 14 | `0014_workflows_runs` | `0014_workflows_runs.py` | 工作流、模板与持久运行状态 |
| 15 | `0015_connectors` | `0015_connectors.py` | OpenAPI 连接器、自定义工具、A2A、技能动作 |
| 16 | `0016_knowledge_retrieval` | `0016_knowledge_retrieval.py` | 解析指纹、检索配置、关键词检索镜像 |
| 17 | `0017_memory` | `0017_memory.py` | 长期记忆、向量、会话摘要与用户设置 |
| 18 | `0018_governance` | `0018_governance.py` | 模型路由、配额、内容安全、成本告警、安全审计 |
| 19 | `0019_analysis_semantics` | `0019_analysis_semantics.py` | 语义层、查询审核/执行、数据源行范围、业务连接器 |
| 20 | `0020_workspace_sandbox` | `0020_workspace_sandbox.py` | 工作区文件树与沙箱执行记录（M6 WS7） |
| 21 | `0021_media_tasks` | `0021_media_tasks.py` | 图片/OCR/视频媒体任务（M6 WS4） |

> **命名更正**：`docs/08-phase2-plan.md` §3.1（约 779/787 行）把该迁移写作 `0016_knowledge_processing.py` 且称“均是待新增文件”，均为**起草期过时表述**。实际文件名是 `0016_knowledge_retrieval.py`，且 0001–0021 全部已存在于仓库。本手册以实际代码为准；按 Q8 不修改计划文档。

#### 1.1.1 后续迁移（0022–0036）

SaaS 五波、索引优化与 M1 主密钥轮换新增以下迁移；**均为实际存在**，`alembic heads` 只应输出 0036 一个 head。

| 序号 | revision | 文件 |
| --- | --- | --- |
| 22 | `0022_accounts_membership` | `0022_accounts_membership.py` |
| 23 | `0023_sessions_tenant_binding` | `0023_sessions_tenant_binding.py` |
| 24 | `0024_child_org_columns` | `0024_child_org_columns.py` |
| 25 | `0025_child_org_backfill` | `0025_child_org_backfill.py` |
| 26 | `0026_signup_invitations` | `0026_signup_invitations.py` |
| 27 | `0027_organization_profiles_flags` | `0027_organization_profiles_flags.py` |
| 28 | `0028_account_password_relocation` | `0028_account_password_relocation.py` |
| 29 | `0029_tenant_rls` | `0029_tenant_rls.py` |
| 30 | `0030_account_not_null` | `0030_account_not_null.py` |
| 31 | `0031_billing_entitlements` | `0031_billing_entitlements.py` |
| 32 | `0032_billing_lifecycle` | `0032_billing_lifecycle.py` |
| 33 | `0033_tenant_lifecycle` | `0033_tenant_lifecycle.py` |
| 34 | `0034_model_call_create_time` | `0034_model_call_create_time_index.py` |
| 35 | `0035_knowledge_hnsw_index` | `0035_knowledge_hnsw_index.py` |
| 36 | `0036_content_check_keyver` | `0036_content_check_keyver.py` |

校验命令：

```bash
cd backend
uv run alembic heads       # 预期仅一行：0036_content_check_keyver (head)
uv run alembic current     # 升级前记录起始 revision
uv run alembic upgrade head
uv run alembic current     # 升级后预期：0036_content_check_keyver（升级前记录实际值）
```

### 1.2 SSO / 联邦身份（未实现，无 0022_federated_identity）

- **SSO / 联邦身份未实现**；仓库中不存在 `0022_federated_identity`。`0022` 实际是 `0022_accounts_membership`（SaaS 账户与成员关系），不得被 IdP 迁移占用。
- 若 owner 决定启用 IdP，须先完成选型与对接设计，再**从当前 head（0036）追加**新迁移，并单独执行升级 + 恢复演练、记录到 `docs/restore-report.md`。
- 判定条件与决策人：由产品/业务 owner 在 `docs/phase2-customization-package.md` 的“未决项”中签收；未签收前保持默认单链 0036。

## 2. 镜像版本表

| 组件 | 镜像 / 产物 | tag / 版本 | 来源 |
| --- | --- | --- | --- |
| 后端 API | `langchat-backend` | `local`（构建自 `backend/Dockerfile`，基础镜像 `python:3.12-slim`） | `compose.yaml:19` |
| 数据库 | `pgvector/pgvector` | `0.8.0-pg16` | `compose.yaml:32` |
| 缓存/队列 | `redis` | `7.4.2-alpine` | `compose.yaml:58` |
| 反向代理/静态站 | `nginx` | `1.27.4-alpine` | `compose.yaml:149` |
| 前端 | `frontend/apps/langchat` 构建产物 `dist/`（打包为 `dist.zip`） | 随代码版本，无独立镜像 tag | 构建命令见 §6 |

> API 默认以 `--workers "1"` 启动（`compose.yaml:118`）；当前无独立 Celery worker 服务（`celery_enabled=False`），重任务与 API 同进程竞争，容量影响见 `docs/capacity-report.md`。

## 3. 环境变量迁移表

环境变量统一前缀 `LANGCHAT_`（`backend/app/settings.py:9`，`env_prefix="LANGCHAT_"`，读取 `.env`）。一期已有变量保持兼容；下表为二期新增/需关注的变量（默认值即“不配置时的行为”）。

| 变量 | 默认 | 何时必须配置 | 说明 |
| --- | --- | --- | --- |
| `LANGCHAT_DATABASE_URL` | 本机 langchat | 总是 | 升级/备份/恢复的目标库；含密码时用占位符注入，不入库 |
| `LANGCHAT_REDIS_URL` | `redis://localhost:6379/0` | 总是 | Job 租约/心跳/队列 |
| `LANGCHAT_ENCRYPTION_MASTER_KEY` | 空 | 旧部署兼容 | 单密钥主密钥；**必须与备份一起保存**，丢失则密文不可解。与 `LANGCHAT_ENCRYPTION_KEYS` 互斥 |
| `LANGCHAT_ENCRYPTION_KEY_VERSION` | `v1` | 旧部署兼容 | 单密钥模式下的密钥版本标签；**不参与解密选择**（解密按每行保存的 `key_version`） |
| `LANGCHAT_ENCRYPTION_KEYS` | 空 | 轮换/多版本时 | 密钥环，格式 `v1:<fernet_key>,v2:<fernet_key>`；每个版本都可解密，只有 active 版本加密新值 |
| `LANGCHAT_ENCRYPTION_ACTIVE_VERSION` | 空 | 使用密钥环时 | 当前加密版本，必须存在于 `LANGCHAT_ENCRYPTION_KEYS` 中；不配置时回退到 `LANGCHAT_ENCRYPTION_KEY_VERSION` |
| `LANGCHAT_FILE_ROOT` | `data/files` | 总是 | LOCAL 文件根目录（工作区/媒体/技能） |
| `LANGCHAT_FILE_STORAGE` | `LOCAL` | 用 S3 时 | `LOCAL` / `S3` |
| `LANGCHAT_S3_ENDPOINT` / `_BUCKET` / `_ACCESS_KEY` / `_SECRET_KEY` | 空 | `FILE_STORAGE=S3` 时 | S3/MinIO 对象存储 |
| `LANGCHAT_VECTOR_BACKEND` | `PGVECTOR` | 用 Milvus 时 | `PGVECTOR` / `MILVUS` |
| `LANGCHAT_MILVUS_URI` / `_TOKEN` | 空 | `VECTOR_BACKEND=MILVUS` 时 | 向量库连接 |
| `LANGCHAT_DOCUMENT_PARSER` | `BUILTIN` | 用外部解析时 | `BUILTIN` / `DOCLING` / `AUTO` |
| `LANGCHAT_DOCLING_URL` / `LOCAL_DOCLING_URL` / `MINERU_URL` | 空 | 启用对应解析器时 | 空 = 未部署；选择该 profile 会显式失败，不回退 |
| `LANGCHAT_OCR_URL` / `REMOTE_OCR_URL` | 空 | 启用 OCR 时 | 空 = 未部署 |
| `LANGCHAT_RERANKER_URL` | 空 | 启用重排时 | 检索重排服务 |
| `LANGCHAT_CONTENT_MODERATION_URL` | 空 | 启用外部审核时 | **fail-closed**：空则需外部审核的请求被拒绝 |
| `LANGCHAT_JOBS_INLINE_WORKER` | `True` | 独立 worker 时改 `False` | 当前默认在 API 进程内跑 Job |
| `LANGCHAT_JOB_INLINE_CONCURRENCY` | `2` | 调容量时 | API 内并发 Job 数 |
| `LANGCHAT_CELERY_ENABLED` | `False` | 接 Celery 时 | 当前未启用 |
| `LANGCHAT_SANDBOX_ENABLED` | `False` | 启用沙箱时 | 默认关闭；启用仍需真实 Docker + seccomp + 镜像白名单 |
| `LANGCHAT_MEDIA_ENABLED` / `_PROVIDER` / `_MODEL` | `False` / 空 | 启用媒体时 | 默认关闭；无 provider 时返回 `MEDIA_PROVIDER_UNAVAILABLE` |
| `LANGCHAT_MEMORY_ORG_SHARING_ENABLED` | `False` | 组织级共享记忆时 | 需管理员显式开启 |

升级前用 `uv run python -c "from app.settings import Settings; Settings()"` 做一次配置加载自检。**缺必需 secret（主密钥、库/缓存连接）时停止升级并列出缺项**，不要带病上线。

## 4. 备份 / 升级 / 恢复步骤

完整步骤与历史见 `deploy/backup-restore.md`、`docs/restore-report.md`。核心三件套必须**同一时点整体备份**：

1. **数据库**：`pg_dump --format=custom --no-owner`
2. **文件卷**：`tar` 打包 `LANGCHAT_FILE_ROOT`（LOCAL）或 S3 bucket 快照
3. **密钥材料与版本**：整个密钥环 `LANGCHAT_ENCRYPTION_KEYS`（或旧的 `LANGCHAT_ENCRYPTION_MASTER_KEY` + `LANGCHAT_ENCRYPTION_KEY_VERSION`）+ `LANGCHAT_ENCRYPTION_ACTIVE_VERSION`（以及 `.env` 的非机密键）。**环里所有版本都要备份**，否则旧 `key_version` 的密文不可解

```bash
# 占位符仅示意，实际值由密钥管理系统注入
export PGPASSWORD='<DB_PASSWORD>'
pg_dump -h <DB_HOST> -U <DB_USER> -d <DB_NAME> \
  -Fc --no-owner -f /backup/langchat_$(date +%Y%m%d).dump

tar -C <FILE_ROOT_PARENT> -czf /backup/files_$(date +%Y%m%d).tar.gz <FILE_ROOT_BASENAME>
# 主密钥单独加密保存，不与数据库 dump 放在同一可读位置

# 升级
cd backend
uv run alembic current          # 记录起始 revision
uv run alembic upgrade head     # 到 0036_content_check_keyver
uv run alembic current          # 记录结束 revision 与耗时
```

恢复（隔离库/独立卷验证，不覆盖生产）：

```bash
createdb -h <DRILL_HOST> -U <DRILL_USER> langchat_restored
pg_restore -h <DRILL_HOST> -U <DRILL_USER> -d langchat_restored --no-owner langchat_<date>.dump
tar -C <RESTORE_PARENT> -xzf /backup/files_<date>.tar.gz
# 用备份时的主密钥/版本启动一个只读实例，核对后再切换流量
```

### 4.1 主密钥轮换 runbook（key ring）

目标：在不中断旧密文可解的前提下，把新写入切换到新密钥，再把存量密文批量重加密，最后安全退役旧密钥。**任何步骤都不把密钥、明文或密文值写入日志、工单或文档。**

前置条件：

1. 已按 §4 完成数据库 + 文件卷 + **完整密钥环**备份；
2. 已记录当前 active 版本（下文以 `v1` → `v2` 为例，实际版本标签自定）；
3. 新密钥由密钥管理系统生成，满足 Fernet 要求（urlsafe base64 编码的 32 字节密钥）；
4. 若需要文件下载 URL 在轮换后继续有效，先设置稳定的 `LANGCHAT_FILE_SIGNING_SECRET`（否则文件签名密钥由 active 主密钥派生，切换 active 会使旧签名 URL 失效）。

步骤：

```bash
# 1) 配置密钥环：旧版本必须保留，否则旧密文立刻不可解
#    LANGCHAT_ENCRYPTION_KEYS="v1:<OLD_KEY>,v2:<NEW_KEY>"
#    LANGCHAT_ENCRYPTION_ACTIVE_VERSION="v2"
#    同时移除旧的 LANGCHAT_ENCRYPTION_MASTER_KEY（两者互斥，启动会报错）
cd backend
uv run python -c "from app.settings import Settings; Settings()"   # 启动自检：active 必须在环中

# 2) 只统计待迁移行数，不修改数据
uv run python -m app.tenancy.rekey --from v1 --to v2 --dry-run

# 3) 分批重加密（每批独立提交；输出只有计数与版本标签）
uv run python -m app.tenancy.rekey --from v1 --to v2 --batch 200

# 4) 重跑 dry-run，确认 affected 全为 0（幂等）
uv run python -m app.tenancy.rekey --from v1 --to v2 --dry-run

# 5) 清理历史明文配置（MCP / connector / custom tool / A2A），只输出迁移/跳过计数
uv run python -m app.tenancy.secret_audit --fix
uv run python -m app.tenancy.secret_audit --report-only
```

切换 active 后：新写入立即用 `v2`；旧行仍按自身 `key_version` 用 `v1` 解密，所以**轮换期间两把钥匙都必须留在环里**。`rekey` 覆盖 `credentials`、`aigc_query_review.bind_params_ciphertext`、`aigc_content_check.payload_ciphertext` 三处；失败行会保留原密文并以非零退出，修好数据后重跑即可（只处理仍在 `--from` 的行）。

回滚（尚未退役旧密钥时）：

1. 把 `LANGCHAT_ENCRYPTION_ACTIVE_VERSION` 改回 `v1` 并重启——新写入回到旧密钥；
2. 已重加密到 `v2` 的行仍可解（`v2` 还在环中）；
3. 如需要，再执行 `rekey --from v2 --to v1` 把行迁回。**在回滚窗口结束前不要把任何版本移出密钥环。**

失败恢复：

- **启动报 active 不在环中 / 密钥环格式错误**：修正环境变量；不要临时删版本绕过校验。
- **rekey 有失败行**：保持双密钥配置，按输出的计数定位并修复对应行（不要打印值），重跑；全部成功前不得移除旧密钥。
- **密钥丢失**：只能用备份中的完整密钥环恢复；不要重新生成密钥“修复”，那会让既有密文永久不可解。
- **迁移 0036 的标签回填**：该迁移按当时的 `LANGCHAT_ENCRYPTION_KEY_VERSION`（默认 `v1`）回填 `aigc_content_check.payload_key_version`。如果历史上改过版本标签，需在移除对应旧密钥前，把这些行的 `payload_key_version` 修正为实际加密密钥的标签。
- **A2A 清理语义**：`secret_audit --fix` 会把 URL userinfo 迁成 `a2a:<peerId>` 凭据并从 URL 移除；A2A 客户端以 `Authorization: Bearer` 发送该凭据。若原 userinfo 是 Basic 认证语义，迁移后需由 owner 确认/重配为正确的 Bearer 值。

退役旧密钥：确认 `rekey --from v1 --to v2 --dry-run` 为 0、备份保留期已过、回滚窗口结束后，从 `LANGCHAT_ENCRYPTION_KEYS` 删除 `v1` 并重启自检。删除前再次备份密钥环。

### 4.2 历史隔离演练实测（2026-12-04，覆盖到 0021）

环境：本机 Docker（v29.10.1），临时容器 `m8-drill-pg`（`pgvector/pgvector:0.8.0-pg16`）+ 独立 volume，端口 55433，**未触碰**运行中的 `langchat-*` 栈。命令：在本机空库上 `alembic upgrade 0011_observability` → `pg_dump -Fc` → `alembic upgrade head` → `pg_restore` 到第二库 → 再 `alembic upgrade head`。

| 检查点 | 结果 |
| --- | --- |
| 起始 revision | `0011_observability`，public 表数 29 |
| 0011 备份 | `pg_dump --format=custom --no-owner`，92,584 bytes |
| 升级到 head | `0021_media_tasks`，public 表数 72，耗时约 1s（空库、本机） |
| 恢复到隔离库 | revision 回到 `0011_observability`，public 表数 29 |
| 恢复库再升级 | `0021_media_tasks`，public 表数 72 |

结论：**schema 级 0011→0021 升级与 pg_dump/pg_restore 回环 PASS**。这是**空库**演练，不含业务数据；行数与引用一致性见 §5，数据级/向量/OSS 检查为 SKIP（原因见 §5、`docs/restore-report.md`）。

> 本节数字为 **2026-12-04 历史证据**，不代表当前 head。Wave 5 自动化演练见 `docs/restore-report.md` §7；`0034`/`0035` 已在真实 PostgreSQL 隔离库完成 `upgrade head` → `downgrade -1` → `upgrade head` 回环（HNSW 索引随 downgrade 清理、随 upgrade 重建）。

## 5. 升级后一致性核对

### 5.1 checkpoint（工作流持久状态）

- 表：`workflow_checkpoints`（`0014_workflows_runs` 创建，保留策略见 `settings.py` 的 `workflow_checkpoint_retention_seconds`，默认 7 天）。
- 核对：升级后 `select count(*) from workflow_checkpoints;` 与升级前一致；抽查 `run_id` 能对应到 `workflow_runs`；过期清理任务未误删未终止 run 的 checkpoint。
- 本轮：空库，行数 0/0 一致（trivial PASS）；**有真实 run 的 checkpoint 一致性未验证 → SKIP**。

### 5.2 向量（pgvector / Milvus）与内容引用

- `VECTOR_BACKEND=PGVECTOR`（默认）时，向量与分段同库；`MILVUS` 时向量在外部库。
- 核对：分段行数（如 `knowledge_chunks`）与向量条目数一致；`memory_embeddings` 的 `model_id/dimension` 与 `LANGCHAT_MEMORY_EMBEDDING_MODEL_ID`/`_DIMENSION` 一致。
- 本轮：**无真实 embedding 服务/Milvus，SKIP**。不得据 2026-12-02 历史数据冒充本轮结果。

### 5.3 OSS（LOCAL / S3）对象引用

- `FILE_STORAGE=LOCAL` 时核对 `LANGCHAT_FILE_ROOT` 下媒体/工作区/技能对象与 DB 引用（文件 id/路径）一一对应；`S3` 时核对 bucket key 与前缀 `LANGCHAT_S3_PREFIX`。
- 核对 media 任务产物、workspace 文件树节点、技能快照三类引用；孤儿对象与悬空引用都要列出。
- 本轮：`FILE_STORAGE=LOCAL`，**无真实 S3 与媒体产物数据，SKIP**（LOCAL 卷打包/解包仅做流程验证时同样需真实文件，本轮未造数据）。

### 5.4 Job 状态一致性

- 表：`jobs`（`0012` 起）。核对升级后处于 `RUNNING/LEASED` 的 Job：租约 `lease_expires_at` 是否仍有效，心跳是否恢复；`job_reconcile_seconds`/`job_stale_seconds` 会回收过期租约。
- 升级窗口内应**先停写入/暂停新 Job**，升级完成后再恢复，避免 `alembic` DDL 与运行中 Job 竞争。
- 本轮：空库，无运行中 Job（trivial PASS）；真实在途 Job 的一致性未验证 → SKIP。

## 6. 前端升级

```bash
cd frontend
pnpm install --frozen-lockfile
pnpm --filter @vben/web-naive typecheck
pnpm --filter @vben/web-naive build     # 产出 apps/langchat/dist 与 dist.zip
```

品牌主题由 `frontend/apps/langchat/src/main.ts:7` 在 `index.scss` 之后引入 `brand-theme.css`；token 唯一源为 `docs/phase2-brand-tokens.json`。构建后由 Nginx 提供静态资源，不涉及数据库迁移。

## 7. downgrade 边界

- **只承诺 schema 可逆部分**：`alembic downgrade <revision>` 仅用于隔离环境验证或紧急回退 schema。
- 二期的数据变更（新表写入、字段回填、向量/对象）**不能靠 downgrade 还原数据**。需要回退数据时，使用**升级前备份恢复**，或做 **forward fix**（前向修复迁移）。
- **不默认重建库**；重建仅在隔离环境、且确认无生产数据依赖时执行。
- SSO / 联邦身份未实现，无 `0022_federated_identity` 回滚项；回滚前仍需确认目标 revision 的数据兼容性（`0034`/`0035` 为纯索引；`0036` 只新增可空列并回填 `payload_key_version`，downgrade 会删除该列，重加密后的密文本身不依赖列值仍可解）。

## 8. 停止条件（何时不要继续）

遇到以下任一情况，停止升级并列出缺项，交 owner 决策：

- 缺密钥材料（`LANGCHAT_ENCRYPTION_KEYS`，或旧部署的 `LANGCHAT_ENCRYPTION_MASTER_KEY`），或 active 版本不在密钥环中 / 与存量 `key_version` 无法对应；
- 数据库/Redis 连接不可用，或 `alembic current` 不在预期 revision；
- 备份未完成或备份体积异常（远小于历史量级）；
- 选择了外部解析器/OCR/媒体/信创库/IdP profile 但对应 URL/凭据为空（应按“未部署”显式失败，而非静默回退）；
- 升级中出现迁移异常——保留现场日志，禁止手工改 `alembic_version` 蒙混。

---

_本轮执行：2026-12-04，`phase2-m8` 分支。历史 2026-12-02 的 PASS 仅作历史证据，本轮未复验的项均标 SKIP。_