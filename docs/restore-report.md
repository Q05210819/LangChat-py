# 恢复演练报告（T14 / M8）

状态：**未演练**。本文是演练记录模板与当前已完成的替代验证；在隔离卷上完成“备份 → 恢复 → 验证”前，不得宣称恢复能力验收通过。操作步骤见 `deploy/backup-restore.md`。

## 1. 当前结论

- 已完成：迁移在 SQLite 上全量升降级、`alembic check` 与 ORM 精确比对；PostgreSQL 离线 DDL 生成；文件访问/签名/越权测试；凭据加解密与主密钥错误测试。
- 未完成：真实 PostgreSQL 逻辑备份/恢复；文件卷 tar 备份/恢复；使用同一主密钥恢复后凭据可解密；恢复后聊天、知识引用、文件访问、Agent API Key 的端到端验证；S3 场景恢复。
- 原因：本机未启动 PostgreSQL/Docker 业务栈，按约束不在业务卷做破坏性操作，也不伪造演练结果。

## 2. 演练范围

必须同时恢复并验证：

1. PostgreSQL 数据库（`pg_dump --format=custom`）；
2. 文件卷 `/data/files`（或 S3 桶/前缀）；
3. `LANGCHAT_ENCRYPTION_MASTER_KEY` 与密钥版本。

## 3. 演练记录（待填）

| 项 | 计划 | 实际 | 结果 |
| --- | --- | --- | --- |
| 备份数据库 | `pg_dump --format=custom` | 待执行 | |
| 备份文件卷 | `tar -czf` | 待执行 | |
| 备份主密钥 | secret 存储导出 | 待执行 | |
| 恢复数据库到隔离库 | `pg_restore --no-owner` | 待执行 | |
| 恢复文件卷到隔离卷 | `tar -xzf` | 待执行 | |
| 启动迁移/API | `alembic upgrade head` + compose | 待执行 | |
| 管理员登录 | 原账号密码 | 待执行 | |
| 历史会话可读 | 打开既有会话 | 待执行 | |
| 文件预览/下载 | 知识文档与聊天附件 | 待执行 | |
| 知识检索引用 | 触发检索并核对来源 | 待执行 | |
| 模型凭据解密 | 发起聊天或读取配置 | 待执行 | |
| Agent API Key 调用 | `/v1/chat/completions` | 待执行 | |
| 健康检查 | `GET /health/ready` | 待执行 | |
| S3 恢复（可选） | 桶镜像/版本回滚 | 待执行 | |

记录：数据量（库大小、文件数/字节）、各步骤耗时、失败与修复、恢复后与备份前的差异。

## 4. 已完成的替代验证

在 `backend/`：

- `uv run pytest tests/integration/test_migrations.py -q`：2 passed（SQLite 全量升降级、`alembic check` 与 ORM 一致、PostgreSQL 离线 DDL）。
- `uv run pytest tests/integration/test_file_access.py -q`：5 passed（签名、过期、撤销、越权、临时文件清理）。
- `uv run pytest tests/integration/test_credentials.py -q`：覆盖凭据往返、错误主密钥拒绝、留空保留、显式清除。

这些证明相关代码路径与迁移结构可用，但**不能替代**真实卷上的恢复演练。

## 5. 风险与注意

- 主密钥与数据必须分离备份；丢失主密钥将导致所有已保存凭据不可解密。
- 只恢复数据库或只恢复文件卷会产生悬空引用（文件 404 或记录缺失）。
- 恢复旧库后必须先运行迁移再启动 API；不要跳过 `alembic upgrade head`。
- 恢复后不要重放中断的工具调用；索引任务由租约/reconciler 恢复。
- 演练必须在隔离项目名与独立卷上进行，禁止在生产业务卷执行 `down -v` 或 `pg_restore --clean`。
