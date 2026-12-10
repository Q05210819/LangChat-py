# 恢复演练报告（T14 / M8）

状态（M8 / WS12，2026-12-04）：**已完成 0011→0021 升级与恢复演练（隔离库，schema 级）**，见第 6 节。第 3 节为 **2026-12-02 的 0011 历史演练**，继续作为历史证据保留，**不代表本轮复验结果**。本轮数据级一致性（media/workspace OSS、memory 向量、checkpoint、在途 Job）因无真实 embedding/S3/业务数据，按 SKIP 记录，详见第 6 节。

状态（Wave 5，2026-12-05）：迁移演练已**自动化并覆盖到 `0033_tenant_lifecycle`**，见第 7 节。第 6 节的 0011→0021 手工演练作为历史证据保留，升级回环以第 7 节的自动化演练为准。2026-12-06 的 `0034`/`0035`（索引迁移）另在真实 PostgreSQL 隔离库完成 `upgrade head` → `downgrade -1` → `upgrade head` 回环，HNSW 索引随 downgrade 清理、随 upgrade 重建。

历史状态（2026-12-02）：已在本地 Docker 隔离环境完成 0011 演练。演练在独立数据库 `langnexa_restore`（完整性校验）与 `langnexa_restore_app`（应用功能验证）、独立文件卷 `langnexa-restore-files` 和独立 API 容器上进行，未触碰其他项目资源。操作步骤见 `deploy/backup-restore.md`。

## 1. 结论

- 已完成：真实 PostgreSQL 逻辑备份与恢复；文件卷 tar 备份与恢复；同一主密钥下凭据解密；恢复后管理员登录、历史会话读取、文件下载、Agent API Key 鉴权与调用；恢复库迁移版本核对与 `alembic upgrade head`。
- 未完成：知识检索引用（受控环境中没有可用的真实 embedding 服务，恢复库 `aigc_segment_vector` 为 0 行，无法产生真实向量检索）；S3 场景恢复（当前部署使用 `LOCAL` 文件存储，未配置 S3）。
- 环境：Docker Compose 项目 `langnexa`，PostgreSQL 16 + pgvector 0.8.0，Redis 7.4.2；恢复侧使用镜像 `langnexa-backend:local`，仅绑定 `127.0.0.1:18091`，未接入 Nginx。

## 2. 演练范围

同时恢复并验证：

1. PostgreSQL 数据库（`pg_dump --format=custom`）；
2. 文件卷 `langchat_files`（`tar -czf`，恢复目标为独立卷 `langnexa-restore-files`）；
3. `LANGNEXA_ENCRYPTION_MASTER_KEY` 与密钥版本（`v1`）。

## 3. 演练记录

数据量：源库 18 MB、32 张表；备份时文件卷 9 个文件、25,981 字节；逻辑备份 114,765 字节（约 112 KiB），文件卷压缩包 968 字节。

| 项 | 计划 | 实际 | 结果 |
| --- | --- | --- | --- |
| 备份数据库 | `pg_dump --format=custom --no-owner` | `langnexa` → 114,765 B dump，约 1 s | 通过 |
| 备份文件卷 | `tar -czf`（alpine:3.20） | 9 文件 / 25,981 B → 968 B，1 s | 通过 |
| 备份主密钥 | secret 存储导出 | 主密钥与 `v1` 版本复制到 `.local/` 下的临时目录（已被 `.gitignore` 忽略），未写入仓库或报告 | 通过 |
| 恢复数据库到隔离库 | `createdb langnexa_restore` + `pg_restore --no-owner` | 1 s，退出码 0，0 条错误 | 通过 |
| 恢复文件卷到隔离卷 | 新建 `langnexa-restore-files` + `tar -xzf` | 1 s，9 个文件；恢复前后文件清单 SHA-256 汇总均为 `d649eb317c78cde1e4a6c154460c857cd40fbdeba2bf9b785ca7f4f1ba174248` | 通过 |
| 启动迁移/API | `alembic current` + `alembic upgrade head` + 隔离 API 容器 | `0011_observability (head)`；`upgrade head` 无变更，约 1.6 s；容器启动后 4 s 内 ready | 通过 |
| 管理员登录 | 原账号密码 | `POST /api/v1/auth/login` 200，`GET /api/v1/auth/me`、`access-routes`、`menus/tree` 均 200 | 通过 |
| 历史会话可读 | 打开既有会话 | 会话列表 3 条；`GET /api/v1/chat/conversations/{id}/messages` 200，返回 12 条消息 | 通过 |
| 文件预览/下载 | 知识文档与聊天附件 | `GET /api/v1/aigc/oss/{id}/content` 200；下载内容 SHA-256 `0951abc8…b010b1e` 与 `aigc_oss.sha256` 一致 | 通过 |
| 知识检索引用 | 触发检索并核对来源 | 未执行：恢复库 `aigc_segment=23`、`aigc_segment_vector=0`，无可用真实 embedding 服务；仅核对分段与索引状态 | 部分（分段/状态通过，检索未验证） |
| 模型凭据解密 | 发起聊天或读取配置 | 恢复库内 6 条凭据均可用备份主密钥解密（错误密钥对每条均被拒绝）；API Key 密钥接口返回原文，SHA-256 与 `key_hash` 一致 | 通过 |
| Agent API Key 调用 | `/v1/chat/completions` | 有效 Key 返回 200，内容为受控上游固定回复“这是受控上游的固定回复，用于一期验收。”；无效 Key 返回 401 | 通过 |
| 健康检查 | `GET /health/ready` | 200，`database=up`、`redis=up` | 通过 |
| S3 恢复（可选） | 桶镜像/版本回滚 | 未配置 S3，使用本地卷 | 不适用 |

校验明细：

- 恢复库与源库均为 32 张表，`alembic_version = 0011_observability`，且 `vector` 扩展均存在。
- 逐表行数完全一致（`diff` 无差异）：`aigc_agent=2`、`aigc_agent_api_key=2`、`aigc_conversation=3`、`aigc_message=14`、`aigc_model=2`、`aigc_model_call=7`、`aigc_knowledge=3`、`aigc_docs=2`、`aigc_segment=23`、`aigc_oss=11`、`aigc_datasource=1`、`credentials=6`、`aigc_mcp=1`、`aigc_skill=1`、`aigc_job=5` 等。
- 关键内容校验：`credentials` 校验和 `2a32f0a8…`、Agent API Key `d9306a75…`、知识文档 `7de6c611…`、消息表 `107d58ad…` 在源库与恢复库完全一致。
- 文件对象 `425c61a1…_e2e-knowledge.txt` 恢复后 SHA-256 与 `aigc_oss.sha256` 一致（`0951abc8f069fe4a21c123cd97a6edeb4cb0020e2a53065ab69ac8855b010b1e`）。
- 应用功能验证在 `langnexa_restore_app`（同一 dump 的独立副本）上执行，避免写入完整性校验库；`langnexa_restore` 保持恢复时状态。
- 受控上游为本地验收用 OpenAI 兼容 stub，不是真实模型供应商；本次仅验证恢复后的凭据解密、API Key 鉴权和调用链路。

## 4. 已完成的替代验证

在 `backend/`：

- `uv run pytest tests/integration/test_migrations.py -q`：2 passed（SQLite 全量升降级、`alembic check` 与 ORM 一致、PostgreSQL 离线 DDL）。
- `uv run pytest tests/integration/test_file_access.py -q`：5 passed（签名、过期、撤销、越权、临时文件清理）。
- `uv run pytest tests/integration/test_credentials.py -q`：覆盖凭据往返、错误主密钥拒绝、留空保留、显式清除。

这些证明相关代码路径与迁移结构可用，本次演练进一步在真实 PostgreSQL 与真实文件卷上验证。

## 5. 风险与注意

- 主密钥与数据必须分离备份；丢失主密钥将导致所有已保存凭据不可解密。
- 只恢复数据库或只恢复文件卷会产生悬空引用（文件 404 或记录缺失）。
- 恢复旧库后必须先运行迁移再启动 API；不要跳过 `alembic upgrade head`。
- 恢复后不要重放中断的工具调用；索引任务由租约/reconciler 恢复。
- 演练必须在隔离项目名与独立卷上进行，禁止在生产业务卷执行 `down -v` 或 `pg_restore --clean`。
- 本次演练使用本地文件存储；启用 S3 后需另做桶级恢复演练。

## 6. 2026-12-04 0011→0021 升级与恢复演练（M8 本轮）

### 6.1 环境与范围

- 时间：2026-12-04；环境：本机 Docker（v29.10.1）。
- 使用**临时容器** `m8-drill-pg`（镜像 `pgvector/pgvector:0.8.0-pg16`）+ **独立 volume**，宿主端口 55433；**未触碰**运行中的 `langnexa-api/postgres/redis/nginx` 栈，也未操作其他项目容器。
- 演练对象为**空库**（无业务数据）：目标是在隔离环境验证 0011→0021 的迁移链、`pg_dump --format=custom --no-owner` 备份、`pg_restore` 恢复到独立库、以及恢复库再次升级的能力。

### 6.2 步骤与实测结果

| 步骤 | 命令 | 结果 | 判定 |
| --- | --- | --- | --- |
| 建 0011 基线 | `alembic upgrade 0011_observability` | revision=`0011_observability`，public 表 29 | PASS |
| 备份 0011 | `pg_dump -Fc --no-owner` | 92,584 bytes（空库 schema） | PASS |
| 升级到 HEAD | `alembic upgrade head` | revision=`0021_media_tasks`，public 表 72，约 1 s | PASS |
| 恢复到独立库 | `createdb langnexa_restored` + `pg_restore --no-owner`（dump 经 stdin 流入容器） | 退出 0；revision=`0011_observability`，public 表 29 | PASS |
| 恢复库再升级 | `alembic upgrade head`（指向恢复库） | revision=`0021_media_tasks`，public 表 72 | PASS |

> 说明：首次执行时 `pg_restore` 误把宿主路径传给容器内进程，导致“文件不存在”、恢复库为空；改为通过 stdin 流式恢复后通过。该问题是演练脚本路径问题，不是产品缺陷，已修正并复跑成功。本报告采用修正后的结果。

### 6.3 数据级一致性核对

空库演练**无法**验证真实数据的行数/引用/代际一致性。逐项如实记录：

| 核对项 | 本轮结果 | 判定 | 原因 |
| --- | --- | --- | --- |
| media/workspace OSS 对象引用 | 未验证 | **SKIP** | `LANGNEXA_FILE_STORAGE=LOCAL`，无真实 S3，且演练库无媒体/工作区产物 |
| memory 向量一致性 | 未验证 | **SKIP** | 无真实 embedding 服务，`memory_embedding_model_id`/维度未配置 |
| checkpoint 表可用性 | schema 存在（`0021` 表 72 含 checkpoint 表） | **PASS**（schema）/ **SKIP**（数据） | 无真实 run/checkpoint 行 |
| Job 状态一致性 | schema 存在 | **PASS**（schema）/ **SKIP**（在途） | 演练库无运行中 Job |
| 逐表行数与代际核对 | 0 行 vs 0 行 | 不适用 | 空库 |

**不得**用 2026-12-02 的 18 MB/32 表/逐表行数冒充本轮结果；那组数据对应 0011 历史演练，与本轮 0011→0021 schema 演练是两件事。

### 6.4 结论

- **schema 级 0011→0021 升级 + 备份 + 恢复回环：PASS**（空库、隔离环境）。
- **数据级/向量/OSS/在途 Job 一致性：SKIP**（无真实数据与外部服务）。
- 若 owner 启用 IdP，需另行设计迁移并从当前 head 做升级/恢复演练；SSO / 联邦身份未实现，无 `0022_federated_identity`。

## 7. 2026-12-05 自动化迁移演练（覆盖到 0033_tenant_lifecycle；当前 head 已到 0035）

第 6 节的手工 0011→0021 演练由本节的自动化演练取代：它使用真实的 Alembic 迁移链、
可重复的合成数据，并在同一隔离库里完成 **0032 → 0033 升级 → 回滚 0032 → 再升级 head**
的完整回环，同时在每个航点做行数/血缘/RLS/`alembic check` 断言。

### 7.1 命令与用途

```bash
# 需要一个隔离的 PostgreSQL（本地测试容器即可，见 deploy/test-postgres.compose.yaml）
uv run --project backend python -m app.tenancy.drill \
  --database-url 'postgresql+psycopg://langnexa:langnexa@127.0.0.1:55432/langnexa_drill_manual' \
  --scale small
```

用途：在任何一次涉及租户生命周期迁移（0033 及以后）的发布前，验证迁移链在真实
PostgreSQL + pgvector 上可升级、可回滚、可再升级，且不丢失各租户数据、不为租户表遗漏
RLS、不引入新的 autogenerate 漂移。脚本默认 **small**；`--scale medium` 仅在需要更大
数据量时手动执行；`--scale large` 只在 owner 明确要求时执行。

安全护栏（脚本强制）：

- `--database-url` 必须显式给出，且库名必须以 `langnexa_drill_` 开头；
- 拒绝与 `Settings().database_url`（应用配置库）相同的目标；
- 拒绝复用已存在的数据库；
- 结束（成功或失败）时默认 `DROP DATABASE ... WITH (FORCE)`；仅 `--keep` 保留现场。

### 7.2 本次结果（本地隔离容器，pgvector 0.8.0-pg16 / PG 16.10，宿主端口 55432）

| 项目 | small | medium |
| --- | --- | --- |
| `seededRows`（合成行） | 2,155 | 69,955 |
| `upgradeTo0032Seconds` | 3.39 s | 3.58 s |
| `upgradeSeconds`（0032→0033） | 1.83 s | 1.91 s |
| `downgradeSeconds`（0033→0032） | 1.62 s | 1.96 s |
| `reupgradeSeconds`（0032→head） | 1.89 s | 2.20 s |
| `newTables` | 5 | 5 |
| `tenantTables`（含 `organization_id NOT NULL`） | 81 | 81 |
| `rlsPolicies`（`<table>_tenant_isolation`） | 81 | 81 |
| `compositeIndexes`（`(organization_id, ...)`） | 81 | 81 |
| `cascadingOrgFks` | 78 | 78 |
| `alembicCheck` | `stable` | `stable` |

两档均 `passed: true`、`problems: []`：升/降/再升后逐表行数不变，0033 新建的 5 张表与
其 RLS 策略在回滚后消失、再升级后恢复。

### 7.3 已知限制（如实记录，未记为通过）

- 数据为合成行，不含真实业务数据、真实 embedding 或真实 S3 对象；数据级一致性仍以
  生产前另做的恢复演练为准。
- `alembic check` 在本仓库**不可能**做到“零差异”：`checkpoint_*` 四张 saver 表（0014
  原始 SQL 创建）与 `ix_aigc_segment_search_tsv` 表达式索引（0016）都不是 ORM 对象，
  autogenerate 必然报告为 removed。演练因此断言 head 差异**是已知漂移集合的子集**，
  任何集合外的差异才判失败；该已知集合在 `app/tenancy/drill.py` 的
  `KNOWN_PREEXISTING_DRIFT` 中固定列出。
- LangGraph saver 表不带 RLS（`AsyncPostgresSaver` 无法设置租户 GUC），checkpoint 的
  原始 SQL 隔离属已知开放项，见 `tests/integration/test_tenant_penetration_postgres.py`
  中的显式断言与说明。
