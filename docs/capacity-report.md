# 容量与负载报告（T14 / M8）

状态：**已完成真实测量（2026-12-02）**。测量对象为本机 `docker compose` 业务栈（PostgreSQL 16 + pgvector、Redis、API、Nginx、受控 OpenAI 兼容上游 stub），客户端运行在同一 Docker 网络的独立容器中。所有数字来自 `.local/accept/capacity/` 下的原始 JSON/CSV，本文件只做汇总，未修改目标或把跳过项写成通过。

## 1. 结论摘要

- 1/3/5 路 × 600 秒流式负载：**28,107 请求，0 失败，平台错误率 0%**；首事件 p95 分别为 **61.5 / 122.1 / 370.5 ms**，均低于 500 ms 目标。
- 吞吐在并发 3 时达到最高 **20.05 rps**；并发 5 降为 **16.8 rps**。原因是单个 Agent API Key 对应一个 principal，`principal_run_limit=2`，并发 3/5 实际只有 2 路同时在跑，其余排队。这是配置上限，不是平台故障；测得更公平的扩展性需要多把 Key/多个 principal。
- 20,000 分段：上传 2.44 MB，索引请求 20.82 s（首次冷跑），服务端 embedding 12.75 s，落库 **20,000 分段、0 失败、0 重试**；向量表（含主键索引）**4,920 kB**，无 HNSW 索引。
- 并行索引：3 路聊天负载下重建 20,000 分段耗时 30.9 s / 45.7 s；同期聊天 2,803 请求 0 失败，首事件 p95 从 122 ms 升至 **379 ms**，总延迟 p95 从 198 ms 升至 **640 ms**，吞吐从 20.05 降至 **9.34 rps**。
- 取消/名额：10 次中途断开 0 失败，断开后连续 2 次普通请求均 200（108/96 ms），**名额可复用**。
- 监控聚合 10 万行：冷查询 **8.52 s**，热查询中位数 **2.32 s**（最小 1.89 s），响应体 5,062 B。该项未设验收目标，但冷/热延迟均偏高，列为已知性能问题。
- 验收目标中“真实模型延迟”仍未测：本轮只有受控 stub，真实供应商 Key 不在范围内，保持待测。

## 2. 测量环境

| 项 | 实际值 |
| --- | --- |
| 主机 | i7-13620H，15.8 GiB 内存，Docker Desktop 可用内存 7.653 GiB |
| 磁盘 | 测量时 C: 131 GB 可用、D: 116 GB 可用 |
| 业务栈 | `langchat` compose：PostgreSQL 16 + pgvector 0.8.0、Redis 7.4.2、API（单 worker）、Nginx |
| 模型 | `langchat-upstream-stub`（OpenAI 兼容受控上游，固定回复，非真实模型），embedding 维度 8、模型名 `stub-embedding` |
| 客户端 | `langchat-backend:local` 容器，`--network langchat_default`，与 API 分离进程但同机 |
| 并发环境 | 测量期间 `w2e-agent-eval` 栈同时在运行（按要求未停止/未触碰）；并发 5 档启动时 Docker 正在拉取/解压 Oracle、SQL Server 镜像，`docker run` 启动被推迟约 40 s |
| 数据规模 | 20,000 分段知识库 1 个；监控聚合临时灌入 70,000 行合成 `aigc_model_call`，测量后删除 |

## 3. 流式负载（1/3/5 路 × 600 秒）

原始文件：`.local/accept/capacity/capacity-{1,3,5}.json`、`stats-{1,3,5}.csv`、`summary.json`。

| 并发 | 请求数 | 成功 | 平台错误率 | 首事件 p95 | 总延迟 p95 | 吞吐 | API CPU 峰值 | API RAM 峰值 | 栈 CPU 峰值 | 栈 RAM 峰值 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 6,001 | 6,001 | 0% | 61.5 ms | 117.8 ms | 10.00 rps | 64.75% | 238.3 MiB | 80.71% | 527.5 MiB |
| 3 | 12,029 | 12,029 | 0% | 122.1 ms | 198.5 ms | 20.05 rps | 102.11% | 240.4 MiB | 161.25% | 610.8 MiB |
| 5 | 10,077 | 10,077 | 0% | 370.5 ms | 436.6 ms | 16.80 rps | 102.56% | 247.9 MiB | 151.81% | 624.5 MiB |

补充分位：

| 并发 | 首事件 p50 / p99 / max | 总延迟 p50 / p99 / max |
| --- | --- | --- |
| 1 | 42.8 / 80.0 / 1,850.8 ms | 95.2 / 149.6 / 1,899.7 ms |
| 3 | 83.6 / 194.9 / 729.6 ms | 140.1 / 287.0 / 1,075.9 ms |
| 5 | 201.4 / 467.0 / 5,808.3 ms | 264.6 / 605.4 / 5,869.7 ms |

说明：

- 平台错误率 0%，未出现 OOM、连接中断或事件丢失；API 内存 238–248 MiB，远低于 768 MiB 限制。
- 并发 5 的 max 约 5.8 s 属排队尾部（principal 上限 2 + 同机 CPU 争抢），不是错误；p95 仍为 370 ms。
- CPU 峰值 >100% 表示单容器跨多核；PostgreSQL 在并发 5 时峰值 108.64%，是聚合/写入的主要竞争者。
- 受控上游固定回复，首事件延迟主要反映平台调度、鉴权、名额与网络，不含真实模型首 token 时间。

## 4. 20,000 分段装载与索引

原始文件：`.local/accept/capacity/load-20k.json`。

| 指标 | 结果 |
| --- | --- |
| 文档 | 1 个 `.txt`，2,439,999 B（2.4M 字符） |
| 目标/实际分段 | 20,000 / **20,000** |
| 上传耗时 | 0.089 s |
| 索引请求耗时（含同步切分） | 20.82 s（首次冷跑；并行轮次为 5.16–6.17 s） |
| 服务端 embedding 耗时 `costMs` | 12,748 ms |
| 轮询到完成耗时 | 15.886 s |
| 提交结果 | 1 文档，0 失败，0 重试；状态 PENDING → completed |
| embedding 批大小/次数 | 配置 16/批，20,000 段对应 **1,250 批**；`aigc_model_call` 只记录 CHAT 调用，embedding 次数无法从该表独立核对 |
| 向量表 | `idx_4d6bb276aaaf4649be7f00359b4a2fd3`，总 4,920 kB（堆 3,408 kB + 主键 1,472 kB） |
| 向量索引 | 仅 `segment_id` 主键 btree，**无 HNSW/IVF**；当前 pgvector 路径为精确扫描 |
| 数据库大小 | 装载 20k 分段后约 398 MB（含历史数据；灌入 10 万监控行时 410 MB） |
| 失败与重试 | 0 / 0 |

## 5. 并行索引（3 路聊天 + 重建 20,000 分段）

原始文件：`.local/accept/capacity/load-20k-parallel.json`、`load-20k-parallel-2.json`、`parallel-chat-2.json`。

| 轮次 | 索引请求 | 服务端 embedding | 轮询到完成 | 分段 | 失败 |
| --- | --- | --- | --- | --- | --- |
| 并行 1 | 6.168 s | 27,331 ms | 30.931 s | 20,000 | 0 |
| 并行 2 | 5.163 s | 42,049 ms | 45.683 s | 20,000 | 0 |

并行期间的聊天负载（同一 3 路脚本，300 秒）：

| 指标 | 无索引基线（600 s） | 并行索引期间（300 s） |
| --- | --- | --- |
| 请求数 / 失败 | 12,029 / 0 | 2,803 / 0 |
| 吞吐 | 20.05 rps | **9.34 rps** |
| 首事件 p95 | 122.1 ms | **379.2 ms** |
| 总延迟 p95 | 198.5 ms | **640.1 ms** |
| 总延迟 p99 / max | 287.0 / 1,075.9 ms | 2,288.3 / 7,701.6 ms |

结论：索引任务未被软/硬超时终止，可完成；但 embedding 计算与聊天争抢同一 API 进程/CPU，聊天吞吐下降约 53%，首事件 p95 升至 379 ms（仍低于 500 ms），尾部延迟明显变长。生产上应把索引放到独立 worker 或限制索引并发。

## 6. 取消与名额复用

原始文件：`.local/accept/capacity/cancel-check.json`。

| 指标 | 结果 |
| --- | --- |
| 中途断开次数 | 10 |
| 断开失败 | 0 |
| 首个 SSE 事件耗时 | 28.86–328.35 ms（中位数约 35 ms） |
| 断开后普通请求 | 2/2 HTTP 200，108.04 / 95.69 ms |
| 名额可复用 | **是** |

说明：脚本读取首个 SSE 事件后立即断开，随后用同一 API Key 连续发 2 个非流式请求；若名额泄漏，`principal_run_limit=2` 会阻塞，实测未阻塞。

## 7. 监控聚合（约 10 万行）

原始文件：`.local/accept/capacity/monitor-100k.json`。

| 指标 | 结果 |
| --- | --- |
| 窗口 | 7 天 |
| 行数 | 104,959（原有 34,959 + 合成 70,000） |
| 冷查询 | 8,519.5 ms |
| 热查询 | 2,620.3 / 2,411.5 / 1,890.5 / 2,223.2 ms；中位数 **2,317.3 ms**，最小 1,890.5 ms |
| 响应体 | 5,062 B |
| 返回 callCount | 10.50 万 |

说明：合成行使用真实存在的 `run_id`/`organization_id` 满足外键，`id` 前缀 `perf-`，测量后已全部删除（`aigc_model_call` 恢复为 34,959 行）。该查询未建 `create_time` 索引，冷查询 8.5 s、热查询约 2.3 s，属于已知性能缺口；本期未改表结构，列入下一步。

## 8. 验收目标对照

| 目标 | 结果 | 判定 |
| --- | --- | --- |
| 无 OOM、无丢失事件、无越权 | 全部负载 0 失败，API 内存 < 250 MiB | 达成 |
| 平台自身错误率 < 1% | 0% | 达成 |
| 受控上游首事件额外延迟 p95 < 500 ms | 61.5 / 122.1 / 370.5 ms | 达成（1/3/5 路） |
| 取消后 2 秒内名额可复用 | 10/10，后续请求 96–108 ms | 达成 |
| 真实模型延迟单独记录 | 未测（无真实供应商 Key，按约束不伪造） | 未完成，保持待测 |
| 监控 10 万行聚合性能 | 冷 8.52 s / 热 2.32 s | 未设目标；记录为性能缺口 |

## 9. 限制与未覆盖

- 客户端与服务器同机，CPU/内存相互影响，结果只能作为本机下限参考；测量期间另有 `w2e-agent-eval` 负载，未停止它。
- 单 Agent API Key 的 principal 上限为 2，3/5 路并未形成真正的 3/5 路并行；更高并发需多把 Key 或多个主体。
- 受控上游是固定回复 stub，不代表真实模型的首 token、限流与配额行为；真实模型延迟仍待有凭据时补测。
- 只测了 TEXT 切分 + 20,000 段；未测 200 文档、5 GiB 原始文件的混合解析场景。
- pgvector 当前已有 HNSW 余弦索引（`0035`，2026-12-06）；本行测量时尚无 ANN 索引，检索为精确扫描，本轮只测写入/索引，未做大规模检索延迟对比（后续 20000×32d 抽样：HNSW 3.64ms vs 精确 8.07ms，recall@10≈0.89）。
- 监控聚合使用合成行，分布与真实流量不同；结论只用于量级评估。

## 10. 复现

```bash
cd backend
# 1/3/5 路 × 600 秒（API Key 需在 .env/本地文件中，不写入仓库）
uv run python tests/load/scenarios.py \
  --base-url http://127.0.0.1:8080 --api-key "$LANGCHAT_LOAD_API_KEY" \
  --model e2e-agent --concurrency 3 --duration 600 --sample-interval 1 \
  --out capacity-3.json
```

20,000 分段与监控聚合脚本位于 `.local/accept/`（本机验收辅助脚本，未纳入产品代码）：`load_20k.py`、`monitor_perf.py`、`cancel_check.py`、`summarize_capacity.py`。容器 CPU/RAM 由 `docker stats --no-stream` 每秒采样后汇总。

## 11. 二期容量补充（M8 / WS12，2026-12-04）

> 第 3–10 节为 2026-12-02 的真实测量。以下二期项**多数未做针对性压测**，仅依据配置与既有测量做预算说明；无测量处明确标“未测”。

### 11.1 Job worker 并发

| 项 | 实际配置/事实 | 含义 |
| --- | --- | --- |
| `LANGCHAT_JOBS_INLINE_WORKER` | `True`（`settings.py`） | Job 在 API 进程内执行，无独立 worker |
| `LANGCHAT_JOB_INLINE_CONCURRENCY` | `2` | 单 API 进程最多 2 个内联 Job 并发 |
| `LANGCHAT_CELERY_ENABLED` | `False` | 未启用 Celery/外部队列 worker |
| API 进程数 | `--workers "1"`（`compose.yaml:118`） | 全栈仅 1 个 API worker |
| 租约/心跳/超时 | `job_lease_seconds=120`、`job_heartbeat_seconds=15`、`job_soft_timeout_seconds=540`、`job_hard_timeout_seconds=600` | 回收与超时边界 |
| 结论 | 重任务（索引、媒体、沙箱）与聊天**同进程竞争 CPU/内存** | 与 §5 并行索引实测一致：聊天吞吐下降约 53% |

**未测**：多 Job 并发下的 API 吞吐/延迟曲线；独立 worker 扩容后的线性度。生产建议：将索引/媒体等重任务迁到独立 worker，或至少限制内联并发。

### 11.2 沙箱资源预算

`sandbox_enabled=False`（默认关闭，owner 决策）。启用时的**预算上限**（非实测）：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `sandbox_cpu_limit` | `1.0` | 单次执行 CPU 核数上限 |
| `sandbox_memory_limit` | `256m` | 内存上限 |
| `sandbox_pids_limit` | `64` | 进程数上限 |
| `sandbox_disk_limit_mb` | `64` | 磁盘上限 |
| `sandbox_timeout_seconds` | `60` | 墙钟超时 |
| `sandbox_output_limit_bytes` / `sandbox_max_log_bytes` | 1 MiB / 1 MiB | 输出与日志上限 |
| `sandbox_max_script_bytes` | 256 KiB | 脚本大小上限 |

这些是**防护上限**，不是“已验承载量”。当前无真实 Docker 执行环境与 seccomp/镜像白名单，`test_phase2_m6_sandbox.py:242` 跳过。

### 11.3 重型解析器（Docling / MinerU）部署上限

- 测量环境 Docker 可用内存 **7.653 GiB**，且测量期间未运行重型解析器。
- **不能**把“7.653 GiB 可用内存”当作 Docling/MinerU 的已验上限；两者需独立部署并与 API 争内存。
- 预算假设（**未测**）：Docling/MinerU 单实例建议预留 2–4 GiB；GPU 场景另计显存。OCR 同理。
- 待测项：单文档大文件（>100 MB）、并发解析、解析失败回退（当前 `AUTO` 只在可用性错误回退，认证/格式错误不回退）。

### 11.4 向量 / checkpoint 增长

| 对象 | 真实数据 | 量级估算 |
| --- | --- | --- |
| pgvector，20,000 分段 | 4,920 kB（堆 3,408 + 主键 1,472），无 HNSW/IVF | 约 **0.25 kB/段**（含索引）；精确扫描，规模上升后检索延迟会线性增长 |
| 20k 分段时数据库 | 约 398 MB（含历史数据） | 向量占比小，正文/分段为主 |
| checkpoint | 无本轮实测 | 保留 `workflow_checkpoint_retention_seconds=7d`；按每 run 若干 checkpoint × 节点数估算，需以真实 run 采样后补测 |
| memory 向量 | 无真实 embedding | 依赖 `memory_embedding_dimension`；未配置真实模型，无法估算 |
| 监控 10 万行 | 约 410 MB（灌入合成行时） | 冷查询 8.5 s / 热 2.3 s（§7），属已知性能缺口 |

### 11.5 保留策略矩阵

| 数据 | 环境变量 | 默认 | 来源 |
| --- | --- | --- | --- |
| 运行事件 | `LANGCHAT_RUN_EVENT_RETENTION_SECONDS` | 90 天 | `settings.py` |
| 工作流 checkpoint | `LANGCHAT_WORKFLOW_CHECKPOINT_RETENTION_SECONDS` | 7 天 | `settings.py` |
| 长期记忆 | `LANGCHAT_MEMORY_DEFAULT_RETENTION_DAYS` | 180 天 | `settings.py` |
| 安全审计事件 | `LANGCHAT_SECURITY_EVENT_RETENTION_SECONDS` | 365 天 | `settings.py` |
| 内容标记 | `LANGCHAT_CONTENT_FLAG_RETENTION_SECONDS` | 7 天 | `settings.py` |
| workspace/media/OSS artifact | 90 天 | 计划 §5 默认矩阵（**未在代码中强制**） | `docs/08-phase2-plan.md` |
| 备份保留 | 30 天 | 计划 §5 默认矩阵（**运维约定**） | `docs/08-phase2-plan.md` |

> “约 3 GiB”若在其他材料出现，属**预算假设**，非本轮实测；本轮可复用的真实内存数字是 §2 的“Docker 可用 7.653 GiB”与流式负载 API 峰值 238–248 MiB。

### 11.6 本轮未测清单

- 多 Job 并发、独立 worker 扩容；
- 沙箱真实执行的资源占用与隔离效果；
- Docling/MinerU/OCR 真实解析吞吐与内存；
- 大规模向量检索延迟（测量时为无 ANN 索引；`0035` 后待按真实模型维度复测）；
- checkpoint/memory 在真实 run 下的增长速度；
- S3/MinIO 大对象传输与并发。
