# 备份与恢复（T14 / M8）

状态：**已完成隔离演练**（2026-12-02 完成 0011 数据级恢复演练；2026-12-04 完成 0011→0021 schema 级升级/备份/恢复回环），详见 `docs/restore-report.md`。数据级一致性中依赖真实 embedding/S3 的部分仍为 SKIP，未记通过。

## 必须一起备份的三样东西

1. **PostgreSQL 数据库**：用户、角色、Agent 修订、会话/消息、知识库/分段、索引代际、数据源、API Key 元数据、调用记录。
2. **文件卷**：`compose.yaml` 中的 `files` 卷（容器内 `/data/files`），包含原始上传文件与技能快照。使用 S3 时改为备份对应桶/前缀。
3. **加密主密钥**：`LANGCHAT_ENCRYPTION_MASTER_KEY`（以及 `LANGCHAT_ENCRYPTION_KEY_VERSION`）。它加密供应商凭据、Agent API Key 原文并派生文件签名密钥。**丢失主密钥等于丢失所有已保存凭据**；泄露主密钥等于泄露全部凭据。

只恢复数据库或只恢复文件卷会造成引用悬空：消息附件/知识文档存在但文件 404，或文件存在但无记录。

## 备份

### 1. 数据库（逻辑备份）

```bash
# 在项目根目录；输出到宿主机当前目录
docker compose exec -T postgres \
  pg_dump -U langchat -d langchat --format=custom --no-owner \
  > "langchat-db-$(date +%Y%m%d-%H%M%S).dump"
```

`--no-owner` 便于恢复到不同角色名；如部署使用独立数据库账号，恢复时再授权。

### 2. 文件卷

```bash
docker run --rm \
  -v langchat_files:/data:ro \
  -v "$PWD":/backup \
  alpine:3.20 \
  tar -czf "/backup/langchat-files-$(date +%Y%m%d-%H%M%S).tar.gz" -C /data .
```

卷名以 `docker volume ls` 为准（Compose 项目名默认为 `langchat`）。使用 S3 时用桶的版本控制/生命周期或 `mc mirror` 备份，并确认对象键前缀 `LANGCHAT_S3_PREFIX`。

### 3. 主密钥与配置

- 从部署平台的 secret 存储导出 `LANGCHAT_ENCRYPTION_MASTER_KEY`，存入与数据库/文件**分离**的加密备份位置。
- 备份 `.env` 中的非密钥配置（数据库地址、端口、可选服务开关）；不要明文提交到仓库。
- 记录当前镜像/代码版本：`git rev-parse HEAD` 与 `docker compose images`。

### 4. 备份完整性

```bash
pg_restore --list langchat-db-*.dump | head        # 能列出目录即结构可读
tar -tzf langchat-files-*.tar.gz | head            # 能列出文件
```

至少保留一份异地副本；定期做恢复演练而不是只做备份。

### 5. 迁移演练（自动化，覆盖到 0033）

在真实 PostgreSQL + pgvector 上验证 `0032 → 0033` 升级、回滚、再升级的完整回环，并断言
各租户数据不丢失、所有租户表都有 RLS 策略、迁移不引入新的 autogenerate 漂移：

```bash
uv run --project backend python -m app.tenancy.drill \
  --database-url 'postgresql+psycopg://langchat:langchat@127.0.0.1:55432/langchat_drill_manual' \
  --scale small
```

测试容器可用 `docker compose -f deploy/test-postgres.compose.yaml up -d` 启动。脚本拒绝
目标等于应用配置库、拒绝复用已存在数据库、默认演练结束即删除 scratch 库。结果与限制
见 `docs/restore-report.md` 第 7 节。

## 恢复（隔离环境）

> 绝不在生产业务卷上做破坏性演练。以下命令假设新建隔离 Compose 项目名 `langchat-restore` 与独立卷。

1. **准备隔离目录与配置**：复制 `compose.yaml` 与 `.env`，修改 `COMPOSE_PROJECT_NAME`/卷名与端口，使用**同一主密钥**（恢复生产数据时）。
2. **只启动数据库**：

   ```bash
   docker compose -p langchat-restore up -d postgres
   ```

3. **恢复数据库**：

   ```bash
   docker compose -p langchat-restore exec -T postgres \
     createdb -U langchat langchat_restore
   docker compose -p langchat-restore exec -T postgres \
     pg_restore -U langchat -d langchat_restore --no-owner --clean --if-exists \
     < langchat-db-YYYYMMDD-HHMMSS.dump
   ```

   若 `LANGCHAT_DATABASE_URL` 指向 `langchat` 库，可先恢复为临时库再改名，或直接恢复到空库。

4. **恢复文件卷**：

   ```bash
   docker volume create langchat-restore_files
   docker run --rm \
     -v langchat-restore_files:/data \
     -v "$PWD":/backup \
     alpine:3.20 \
     tar -xzf /backup/langchat-files-YYYYMMDD-HHMMSS.tar.gz -C /data
   ```

5. **启动迁移与 API**（迁移应为 no-op 或向前兼容）：

   ```bash
   docker compose -p langchat-restore up -d migrate init api nginx
   docker compose -p langchat-restore logs -f api
   ```

6. **验证清单**（逐项记录结果）：
   - 使用原管理员账号登录；角色/菜单与恢复前一致。
   - 打开一个既有会话，历史消息可读。
   - 打开一个知识库文档，预览/下载成功（证明文件卷与数据库记录一致）。
   - 触发一次知识检索，命中引用且无越权。
   - 使用既有模型配置发起一次聊天；若配置了真实模型则验证凭据可解密（证明主密钥正确），无凭据时至少验证“解密失败会显式报错”而非静默 401。
   - 使用既有 Agent API Key 调用 `/v1/chat/completions`（无真实模型时验证鉴权与路由，不伪造模型成功）。
   - 检查 `GET /health/ready` 为就绪。

7. **切换**（仅在演练通过后）：停止生产写入 → 做最终增量备份 → 按上述步骤恢复到生产卷 → 启动并重复验证。

## 恢复后的注意

- **主密钥不一致**会导致凭据解密失败（`AUTH_*`/凭据错误），不要通过重新生成主密钥“修复”，应找回原密钥。
- 恢复旧数据库后，若代码已升级，先运行 `alembic upgrade head`；不要跳过迁移。
- 文件卷恢复后检查属主/权限；容器内以 uid 10001 运行，必要时 `chown -R 10001:10001`。
- 恢复不会自动重放中断的索引任务；等待租约过期后的 reconciler 重试，或重新触发索引。
- 清理隔离环境：`docker compose -p langchat-restore down -v`（确认卷名后再执行）。

## 待完成

- 在隔离卷上完整执行一次“备份 → 恢复 → 验证”并记录耗时、数据量、失败项到 `docs/restore-report.md`。
- 验证使用 S3 时的文件恢复流程（桶镜像/版本回滚）。
- 验证主密钥丢失场景的显式失败提示与运维手册。
