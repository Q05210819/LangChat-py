# 备份、保留与恢复演练（M2）

本文件描述**部署级**备份工具：一条命令生成加密备份与 manifest，按天保留，自动在 scratch
库上做恢复演练。它不替代应用内的租户导出/恢复（`app.tenancy.backup`），后者是产品功能；
本工具是运维工具，依赖宿主机上的 `pg_dump`/`pg_restore` 或数据库容器。

历史证据：2026-12-02/04 的 0011 数据级与 0011→0021 schema 级隔离演练记录仍见
`docs/restore-report.md`（其中依赖真实 embedding/S3 的部分为 SKIP）。M2 起以本文件的
自动演练报告作为持续证据。

## 1. 备份范围与设计要点

必须一起备份的三样东西：

1. **PostgreSQL 数据库**：用户、角色、Agent 修订、会话/消息、知识库/分段、索引代际、数据源、API Key 元数据、调用记录。
2. **文件卷**：`compose.yaml` 中的 `files` 卷（容器内 `/data/files`），包含原始上传文件与技能快照。使用 S3 时改为备份对应桶/前缀。
3. **加密密钥材料**：完整密钥环 `LANGCHAT_ENCRYPTION_KEYS` + `LANGCHAT_ENCRYPTION_ACTIVE_VERSION`（旧部署为 `LANGCHAT_ENCRYPTION_MASTER_KEY` + `LANGCHAT_ENCRYPTION_KEY_VERSION`）。它加密供应商凭据、Agent API Key 原文并派生文件签名密钥。**丢失任一仍在使用的版本等于丢失对应密文**；泄露任一版本等于泄露对应凭据。轮换步骤见 `docs/phase2-upgrade-runbook.md` §4.1。

只恢复数据库或只恢复文件卷会造成引用悬空：消息附件/知识文档存在但文件 404，或文件存在但无记录。

设计要点：

- **一条命令**：`deploy/backup.py` 封装 PostgreSQL、文件卷、S3 三类来源。
- **静态加密**：每份 payload 在写盘前加密；manifest 只含元数据。默认 AES-256-GCM 流式
  加密（`cryptography`，已有依赖）；安装了 `age` 且配置了 recipient 时自动改用 `age`。
  没有可用加密器时工具拒绝运行，**任何情况下不落明文**。
- **revision 取自代码**：manifest 的 `alembicRevision` 在运行时从 Alembic script
  directory 读取 head，不再硬编码。
- **原子发布**：备份先写入隐藏的 `.tmp` 目录，manifest 写完后整体 rename；崩溃不会留下
  看起来有效的半份备份。
- **只读导出**：数据库用 `pg_dump -Fc`；文件卷以 `:ro` 挂载进一次性容器；不写任何
  Docker volume（`pgdata`、`redisdata`、`files` 均不修改）。

产物布局（`LANGCHAT_BACKUP_ROOT`，默认 `backend/data/backups`）：

```text
<root>/20261208T031500Z-ab12cd/
    manifest.json                # 元数据：revision、时间、大小、SHA256、加密方式
    database.dump.enc           # pg_dump --format=custom 的密文
    files.tar.gz.enc            # 文件卷 tar.gz 的密文（host/docker 来源时）
    s3-inventory.ndjson.enc     # 仅 S3：对象键与大小清单
    s3-objects.tar.gz.enc       # 仅 S3：对象字节归档
```

本工具不备份以下内容（见 §8）：WAL/PITR、Redis 卷、`pgdata` 原始卷。

## 2. 配置

所有配置只通过环境变量或 `.env` 提供，**变量名**如下；真实值不要提交、不要打印：

| 变量 | 作用 |
| --- | --- |
| `LANGCHAT_BACKUP_ENCRYPTION_KEY` | **必需**（使用 AES 时）。64 位十六进制或 base64 编码的 32 字节密钥。只从环境读取。 |
| `LANGCHAT_BACKUP_ENCRYPTOR` | `auto`（默认）/ `aes-256-gcm` / `age`。 |
| `LANGCHAT_BACKUP_AGE_RECIPIENT` | 使用 age 时的 public recipient。 |
| `LANGCHAT_BACKUP_AGE_IDENTITY` | 恢复/校验 age 备份时的私钥文件路径。 |
| `LANGCHAT_BACKUP_ROOT` | 备份根目录，默认 `data/backups`。 |
| `LANGCHAT_BACKUP_PG_CONTAINER` | 在数据库容器内执行 `pg_dump`/`pg_restore`，例如 `langchat-postgres-1`。Compose 未发布 5432 时必须设置。 |
| `LANGCHAT_BACKUP_FILES_SOURCE` | `auto` / `none` / `host:<路径>` / `docker:<卷名>`。 |
| `LANGCHAT_BACKUP_FILES_VOLUME` | 文件卷名；默认 `${COMPOSE_PROJECT_NAME:-langchat}_files`。 |
| `LANGCHAT_BACKUP_SCRATCH_PREFIX` | 恢复演练 scratch 库名前缀。 |
| `LANGCHAT_BACKUP_ALERT_COMMAND` | 演练失败时执行的 argv（非 shell）；报告路径追加为最后一个参数。 |
| `LANGCHAT_RETENTION_BACKUP_DAYS` | 保留天数，默认 30。 |

生成备份加密密钥（只生成一次；写入权限 `0600` 的 secret 文件，**不要在终端回显**）：

```bash
umask 077
uv run --project backend python -c "import secrets; print(secrets.token_hex(32))" \
  > /secure/langchat-backup.key
```

**丢失该密钥 = 所有备份不可读**；它不能从应用加密密钥（密钥环或旧主密钥）推导，两者用途
不同，必须分别保管。

**应用加密密钥材料**同样必须单独备份：

- 从部署平台的 secret 存储导出**整个** `LANGCHAT_ENCRYPTION_KEYS`（所有版本，不只是 active）
  与 `LANGCHAT_ENCRYPTION_ACTIVE_VERSION`；旧部署导出 `LANGCHAT_ENCRYPTION_MASTER_KEY` +
  `LANGCHAT_ENCRYPTION_KEY_VERSION`。存入与数据库/文件**分离**的加密备份位置。
- 备份 `.env` 中的非密钥配置（数据库地址、端口、可选服务开关）；不要明文提交到仓库。
- 记录当前镜像/代码版本：`git rev-parse HEAD` 与 `docker compose images`。

manifest 中的 `encryptionKeyVersion` 记录本次备份**实际写入新密文**所用的版本，即
`LANGCHAT_ENCRYPTION_ACTIVE_VERSION`（未配置时回退到旧版 `LANGCHAT_ENCRYPTION_KEY_VERSION`）。
字段名沿用历史命名以保持旧 manifest 可读；恢复时仍应以完整密钥环和目标库中各行
`key_version` 为准。

## 3. 备份

从 `backend/` 目录运行，复用该目录的 `uv` 环境与 `.env`：

```bash
cd backend

# 生成一份备份，成功后按保留策略清理过期备份
LANGCHAT_BACKUP_ENCRYPTION_KEY=... \
LANGCHAT_BACKUP_PG_CONTAINER=langchat-postgres-1 \
uv run python ../deploy/backup.py backup

# 只备份、不清理；或只演练清理决策
uv run python ../deploy/backup.py backup --no-prune
uv run python ../deploy/backup.py backup --prune-dry-run

# 显式指定来源
uv run python ../deploy/backup.py backup --files-source docker:langchat_files
uv run python ../deploy/backup.py backup --files-source none
```

输出是一个 JSON 摘要（stdout），包含 `backup` 目录名、`alembicRevision`、
`databaseRevision`、每个产物的 `storedBytes`/`plaintextBytes`/`sha256`、`skipped` 项与
保留结果。**摘要不含密文内容与任何密钥**。失败时退出码非 0，便于 cron/systemd 告警。

来源选择规则：

- `auto`：`LANGCHAT_FILE_STORAGE=S3` → S3；否则 `LANGCHAT_FILE_ROOT` 可读 → host tar；
  否则若对应 Docker 卷存在 → 只读挂载 tar；都没有则记录 `skipped`（备份仍成功）。
- 数据库：默认使用 host `pg_dump`；Compose 未发布端口时设置 `LANGCHAT_BACKUP_PG_CONTAINER`
  （`docker compose ps -q postgres` 可确认容器名/ID）。
- S3：用现有存储客户端分页列出对象，生成 NDJSON 清单并流式打包对象字节；未配置 S3 时
  在 manifest 的 `skipped` 中记录原因。

## 4. 校验

```bash
uv run python ../deploy/backup.py verify            # 默认最新一份
uv run python ../deploy/backup.py verify --backup-dir data/backups/20261208T031500Z-ab12cd
```

逐个产物比对密文大小/SHA256，解密后比对明文大小/SHA256，并核对 manifest 的
`alembicRevision` 等于**当前代码**的 Alembic head。任何一项不一致即 FAIL（退出码 1）。
超过 `LANGCHAT_BACKUP_MAX_AGE_HOURS`（默认 48 小时）的备份同样 FAIL，除非显式加
`--allow-stale`。校验只在内存中解密，不落明文文件；失败时触发与 `drill` 相同的告警命令。

## 5. 保留

```bash
uv run python ../deploy/backup.py prune --dry-run    # 只报告
uv run python ../deploy/backup.py prune              # 删除过期备份
```

规则：只考虑根目录下**带本工具 manifest** 的目录；按 manifest 的 `createdAt` 计算是否超过
`LANGCHAT_RETENTION_BACKUP_DAYS`；`--dry-run` 只列出 `would-remove`。非本工具的目录、符号
链接、损坏的 manifest 一律跳过且不删除。`backup` 默认在成功后执行同样的清理，可用
`--no-prune` 关闭。

建议在保留期之外再做**异地副本**：加密备份可以直接用 `rclone`/`rsync` 复制到对象存储或
另一台主机（保持目录结构，包含 `manifest.json`）。**不要把备份密钥与备份放在一起。**
定期从异地副本取回一份执行 `verify` 与 `drill`，验证副本不是“只写成功、读不回来”。

## 6. 自动恢复演练

```bash
uv run python ../deploy/backup.py drill              # 恢复最新备份并跑 smoke
uv run python ../deploy/backup.py drill --keep       # 保留 scratch 库供人工检查
uv run python ../deploy/backup.py drill --allow-empty  # 明确确认这是空部署
uv run python ../deploy/backup.py drill --strict     # 跳过项一律失败（优先于 --allow-empty）
```

行为：

1. 生成本地校验过的 scratch 库名（前缀 + UTC 时间 + 随机 token，仅 `[a-z0-9_]`），并与源库
   及 `postgres`/`template0`/`template1` 比较；已存在则拒绝覆盖。
2. 备份默认必须足够新：超过 `LANGCHAT_BACKUP_MAX_AGE_HOURS`（默认 48 小时）直接 FAIL，
   用于发现“备份任务已悄悄停止”。确认要使用旧备份时显式加 `--allow-stale`；也可用
   `--max-age-hours` 覆盖上限。`verify` 在选择“最新一份”时执行同样的检查。
3. `CREATE DATABASE` 后，**在内存中解密**数据库产物并流式送入 `pg_restore` stdin；不落明文
   dump 文件。随后比对解密后的大小/SHA256 与 manifest；manifest 含备份密钥指纹，
   与当前配置不匹配时在解密前就失败（指纹可公开，不含密钥）。
4. 检查恢复库的 `alembic_version` 等于 manifest 的代码 head，然后执行 smoke：
   - `session-read`：会话 JOIN 用户/账户可读（**空表默认 FAIL**）；
   - `file-download`：取一条有效文件记录，从 files/S3 tar 中流式读取对象并比对 size/SHA256
     （**空表默认 FAIL**）；
   - `credential-decrypt`：取一条凭据，用该行 `key_version` 对应的钥匙实际解密
     （**空表默认 FAIL**）。
   空部署必须显式加 `--allow-empty` 才会通过；`--strict` 会覆盖 `--allow-empty`。
5. 默认在 `finally` 删除 scratch 库（`DROP DATABASE ... WITH (FORCE)`，失败时降级重试）；
   `--keep` 保留。
6. 报告写入 `<LANGCHAT_BACKUP_ROOT>/drill-reports/<UTC>-<pass|fail>.json`，同名 `.log` 摘要。
   报告只含库名、revision、摘要、状态与耗时，**不含凭据/密文/连接串**。失败时若配置了
   `LANGCHAT_BACKUP_ALERT_COMMAND`（或 `--alert-command`），执行该 argv 并把报告路径作为
   末位参数。`backup` 与 `verify` 失败时同样触发告警，失败摘要写入
   `<LANGCHAT_BACKUP_ROOT>/backup-reports/`。
7. 只有状态 PASS 才退出 0；FAIL/异常退出 1（包括陈旧备份与空数据）。

建议每周至少一次演练。RTO/RPO 的实测值以报告的 `elapsedSeconds` 为准。

## 7. 调度

**选择 cron/systemd，而不是 Celery beat。** 原因：备份需要 `pg_dump`/`pg_restore`（或
docker CLI/套接字）；生产 worker 镜像基于 `python:3.12-slim`，不包含这些二进制，给 worker
挂载 Docker 套接字又会扩大攻击面。Celery beat 适合应用任务，不适合宿主机运维工具。用
systemd timer 还能复用 `EnvironmentFile`（root 可读的密钥文件）与 journal 退出码告警。

systemd（推荐，密钥文件权限 `0600`，仅 root/运维用户可读）：

> 若使用 `LANGCHAT_BACKUP_PG_CONTAINER`/Docker 卷来源，运行用户必须能访问 Docker 套接字
> （例如加入 `docker` 组）；若使用宿主机 `pg_dump`，则保证该用户 PATH 中有 PostgreSQL 客户端。

```ini
# /etc/systemd/system/langchat-backup.service
[Unit]
Description=LangChat encrypted deployment backup
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
User=langchat
WorkingDirectory=/srv/langchat/backend
EnvironmentFile=/etc/langchat/backup.env
ExecStart=/usr/bin/uv run python ../deploy/backup.py backup
ExecStartPost=/usr/bin/uv run python ../deploy/backup.py drill
```

`/etc/systemd/system/langchat-backup.timer`：

```ini
[Unit]
Description=Nightly LangChat backup + restore drill

[Timer]
OnCalendar=*-*-* 02:17:00 UTC
Persistent=true
RandomizedDelaySec=300

[Install]
WantedBy=timers.target
```

执行 `systemctl daemon-reload && systemctl enable --now langchat-backup.timer`。备份失败时
`ExecStartPost` 不会运行、systemd 记录非零退出码；演练失败则整个 unit 失败。

cron 等价写法（把密钥放在权限受限的 env 文件并由 shell 读取）：

```cron
17 2 * * * cd /srv/langchat/backend && set -a && . /etc/langchat/backup.env && set +a && /usr/bin/uv run python ../deploy/backup.py backup >> /var/log/langchat-backup.log 2>&1
```

无论哪种方式：备份与演练应串行（演练读取最新备份）；保留策略随 `backup` 自动执行；异地
复制作为单独的定时任务，且在本地备份成功之后运行。

## 8. 当前 RPO / RTO 与明确未覆盖项

- **RPO**：按每日一次调度，最坏约 24 小时；手动 `backup` 可以缩短间隔，但没有持续归档。
- **RTO**：取决于数据库与文件体量、解密与 `pg_restore` 速度以及 scratch 资源；当前**没有
  生产规模实测值**，以演练报告的 `elapsedSeconds` 为唯一可信数据。演练不替代真实切换
  演练，切换窗口还应计入 DNS/入口与缓存切换。
- **未覆盖：PITR / WAL 归档**。本工具只有逻辑快照，不能恢复到两次备份之间的任意时间点；
  需要分钟级 RPO 时应另配 WAL 归档与基础备份。
- **未覆盖：Redis 卷**。Celery 队列/结果与 beat 状态不备份；恢复后未完成任务丢失，需要
  由 reconciler/重试机制补做。Redis 不被视作业务事实来源。
- **未覆盖：`pgdata` 原始卷**。不对运行中的 PostgreSQL 数据目录做文件级热拷贝（不一致且
  危险）；恢复只使用逻辑 dump。
- 未覆盖：S3 服务端版本历史/生命周期；工具只导出运行时可见对象，桶策略由云侧管理。
- 未覆盖：应用密钥环/主密钥的托管本身；完整密钥环（旧部署为 `LANGCHAT_ENCRYPTION_MASTER_KEY`）与备份密钥必须由外部 secret 存储分别保管并演练找回。

## 9. 回滚

“回滚”指**恢复到上一份已知良好备份**，不是依赖 `alembic downgrade`：

1. 停止写入（停 API/worker，或切维护页），避免恢复期间产生新数据。
2. 选一份通过 `verify` 的备份；确认其 `alembicRevision` 与将要运行的代码版本兼容。若代码
   已前进，先恢复数据，再在该库上执行 `alembic upgrade head`（迁移应向前兼容）；不要跳过
   迁移。
3. 在隔离环境先演练：用 `drill` 或按旧版手工流程恢复到 scratch/隔离 Compose，跑 smoke，
   记录结果。
4. 生产恢复：`pg_restore`（或新建库后切换 `LANGCHAT_DATABASE_URL`）、恢复文件卷、保持
   原密钥环（或原有 `LANGCHAT_ENCRYPTION_MASTER_KEY`）不变；恢复目标里的旧 `key_version`
   需要环中对应版本。重启并重复 §6 的 smoke 清单。
5. 若新版本已写入不可回退的数据，优先**前滚修复**；只有在确认可接受数据丢失时才回退到
   旧备份。回退后重新启用调度，并立即做一次 `backup` + `drill` 建立新的基线。

更细的隔离恢复步骤（独立 Compose 项目、独立卷、逐项验证）仍可参考本文件旧版的
“恢复（隔离环境）”流程；生产切换前必须完成一次完整演练并保留报告。

## 10. 变更与轮换注意

- 轮换备份密钥后，旧备份仍需旧密钥才能读取；在旧备份全部过期前保留旧密钥（离线保管）。
- 轮换应用主密钥（密钥环）前，先备份**整个**环，再按 `docs/phase2-upgrade-runbook.md` §4.1
  完成 rekey；旧备份本身不受影响，但恢复旧备份后仍需其写入时版本的钥匙。
- 修改 `LANGCHAT_BACKUP_ROOT` 不会迁移旧备份；先手工移动并保留 manifest。
- manifest 的 `alembicRevision` 每次运行都会与当时代码 head 对齐；若备份后代码升级，
  `verify` 会报告 manifest 与当前 head 不一致——这表示“该备份对应旧代码”，不表示损坏，
  恢复时应按 §9 先恢复数据再升级。