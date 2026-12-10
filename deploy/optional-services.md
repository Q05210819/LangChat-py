# 可选外部服务部署说明（T13 / M7）

一期默认部署（`compose.yaml`）只启动 PostgreSQL + pgvector、Redis、迁移/初始化、API 与 Nginx。本文件描述 Milvus、S3/MinIO、Docling、LibreOffice 旧版 Office 转换与额外数据库驱动的按需启用方式。**这些服务默认不启动**，启用前请对照 `docs/03-local-capacity.md` 的本机预算，优先外接已有服务。

所有新增配置都通过 `LANGNEXA_` 前缀的环境变量注入；密钥只放 `.env` 或部署平台的 secret 存储，不写入镜像与仓库。未配置完整时相关能力应显式失败（见 `docs/integration-matrix.md` 的错误码），不会静默回退到本地实现。

## 1. Milvus（向量存储，可选）

默认 `LANGNEXA_VECTOR_BACKEND=PGVECTOR`，使用 PostgreSQL + pgvector，无需额外服务。切换到 Milvus：

```bash
LANGNEXA_VECTOR_BACKEND=MILVUS
LANGNEXA_MILVUS_URI=http://milvus:19530      # 或 https://...
LANGNEXA_MILVUS_TOKEN=<可选，Zilliz/鉴权实例的 token>
LANGNEXA_MILVUS_TIMEOUT_SECONDS=10
```

本机试用可用官方 standalone compose（etcd + MinIO + Milvus，内存占用明显高于默认集合，**不要加入默认 `compose.yaml`**）：

```bash
# 在一个单独目录中执行，避免与业务卷混用
curl -fsSLO https://github.com/milvus-io/milvus/releases/download/v2.5.4/milvus-standalone-docker-compose.yml
docker compose -f milvus-standalone-docker-compose.yml up -d
# 健康检查
curl -fsS http://127.0.0.1:9091/healthz
```

接入后验证：

```bash
cd backend
LANGNEXA_TEST_MILVUS_URI=http://127.0.0.1:19530 \
  uv run pytest tests/connectors/test_real_services.py -q -m external_service -k milvus
```

注意：

- 集合按索引代际命名，重建索引会产生新集合；旧集合由既有清理流程处理，不要手工删除正在使用的集合。
- Milvus 只存向量与过滤字段，正文与权限状态仍以 PostgreSQL 为准；检索命中后会回 SQL 校验启用状态与 revision。
- 若 Milvus 不可用，检索与索引任务按 `KNOWLEDGE_VECTOR_*` 错误失败，不会退化为无向量检索。

## 2. S3 / MinIO（对象存储，可选）

默认 `LANGNEXA_FILE_STORAGE=LOCAL`，文件写入 `LANGNEXA_FILE_ROOT` 持久卷。切换到 S3 兼容存储：

```bash
LANGNEXA_FILE_STORAGE=S3
LANGNEXA_S3_ENDPOINT=https://s3.example.com        # MinIO 例：http://minio:9000
LANGNEXA_S3_REGION=us-east-1
LANGNEXA_S3_BUCKET=langnexa-files
LANGNEXA_S3_ACCESS_KEY=<access-key>
LANGNEXA_S3_SECRET_KEY=<secret-key>
LANGNEXA_S3_PREFIX=langnexa                         # 可选
LANGNEXA_S3_FORCE_PATH_STYLE=true                   # MinIO 通常为 true
LANGNEXA_S3_TIMEOUT_SECONDS=30
```

MinIO 本机示例（单独启动，不加入默认集合）：

```bash
docker run -d --name langnexa-minio \
  -p 9000:9000 -p 9001:9001 \
  -e MINIO_ROOT_USER=langnexa -e MINIO_ROOT_PASSWORD='<strong-password>' \
  -v langnexa-minio-data:/data \
  minio/minio:latest server /data --console-address ':9001'
# 创建桶（也可在 http://127.0.0.1:9001 控制台操作）
docker run --rm --network host --entrypoint sh minio/mc:latest -c \
  "mc alias set local http://127.0.0.1:9000 langnexa '<strong-password>' && mc mb -p local/langnexa-files"
```

接入后验证：

```bash
cd backend
LANGNEXA_TEST_S3_ENDPOINT=http://127.0.0.1:9000 \
LANGNEXA_TEST_S3_BUCKET=langnexa-files \
LANGNEXA_TEST_S3_ACCESS_KEY=langnexa \
LANGNEXA_TEST_S3_SECRET_KEY='<strong-password>' \
  uv run pytest tests/connectors/test_real_services.py -q -m external_service -k s3
```

注意：

- 凭据需具备该桶的 `PutObject/GetObject/HeadObject/DeleteObject` 最小权限；不要使用根账号长期凭据。
- 上传会为 SigV4 计算负载哈希而缓冲至 `LANGNEXA_MAX_FILE_BYTES`；超大文件请提高该上限前先评估内存。
- 切换存储后端不会自动迁移既有文件；需另行复制 `FILE_ROOT` 中的对象到桶内相同对象键。
- 预签名预览 URL 与对象存储签名相互独立，仍由平台自身的文件签名密钥签发。

## 3. Docling（文档解析，可选）

默认 `LANGNEXA_DOCUMENT_PARSER=BUILTIN`，完全本地解析。启用 Docling：

```bash
LANGNEXA_DOCUMENT_PARSER=DOCLING      # 或 AUTO：Docling 不可用时回退内置解析
LANGNEXA_DOCLING_URL=http://docling:5001
LANGNEXA_DOCLING_API_KEY=<可选>
LANGNEXA_DOCLING_TIMEOUT_SECONDS=120
```

Docling Serve 本机示例（单独启动）：

```bash
docker run -d --name langnexa-docling -p 5001:5001 \
  quay.io/docling-project/docling-serve:latest
curl -fsS http://127.0.0.1:5001/health
```

平台调用 `POST {DOCLING_URL}/v1/convert/file`，读取 `document.md_content`。接入后验证：

```bash
cd backend
LANGNEXA_TEST_DOCLING_URL=http://127.0.0.1:5001 \
  uv run pytest tests/connectors/test_real_services.py -q -m external_service -k docling
```

注意：

- `AUTO` 只在“未配置/不可达/超时”时回退，并在解析结果写入 `DOCLING_FALLBACK:` warning；认证失败、限流、响应格式错误、空文档不会回退。
- 解析结果为空一律视为失败（`DOC_NO_TEXT`），不会生成“已索引的空文档”。
- 大文件解析耗时较长，需同时调整 `LANGNEXA_DOCLING_TIMEOUT_SECONDS` 与任务侧超时。

## 4. LibreOffice（旧版 Office 转换，可选）

`.doc/.xls/.ppt` 需要先转换为 OOXML。未配置转换命令时接口返回 `DOC_CONVERTER_UNAVAILABLE`（503），不会假装解析成功。

```bash
LANGNEXA_OFFICE_CONVERTER_COMMAND=/usr/bin/libreoffice   # Windows 例：C:\Program Files\LibreOffice\program\soffice.exe
LANGNEXA_OFFICE_CONVERSION_TIMEOUT_SECONDS=120
```

容器内启用时，需在 API/worker 镜像中安装 LibreOffice（会显著增大镜像），或把转换服务作为独立受控进程外接。注意：

- 命令按 `shlex` 拆分后追加 `--headless --convert-to <fmt> --outdir <tmp> <source>`；不要在此变量中拼接 shell 管道。
- 转换在临时目录进行，结束后删除；转换无输出即使退出码为 0 也按失败处理。
- 只支持 `.doc/.xls/.ppt`；`.docx/.xlsx/.pptx` 走内置解析器，不需要 LibreOffice。

## 5. 其他关系数据库驱动（问数，可选）

PostgreSQL 驱动（`psycopg`）随默认依赖安装。MySQL/Oracle/SQL Server 需按需安装，未安装时连接测试返回 `ANALYSIS_DRIVER_UNAVAILABLE`（503），不会尝试其他驱动。

```bash
cd backend
uv pip install asyncmy        # MySQL / MariaDB
uv pip install oracledb       # Oracle
uv pip install aioodbc        # SQL Server（另需系统 ODBC Driver 18 for SQL Server）
```

数据源连接串仍由平台按类型构建，用户在页面上填写主机/端口/库名/账号。真实联调：

```bash
cd backend
LANGNEXA_TEST_MYSQL_URL='mysql+asyncmy://user:pass@127.0.0.1:3306/testdb' \
  uv run pytest tests/connectors/test_real_services.py -q -m external_service -k mysql
# 同理：LANGNEXA_TEST_ORACLE_URL、LANGNEXA_TEST_SQLSERVER_URL
```

注意：

- 测试账号应为只读；平台在会话级设置只读事务/执行时限，但数据库侧的最小权限仍是第一道防线。
- SQL Server 需要 `ODBC Driver 18 for SQL Server`；`TrustServerCertificate=yes` 仅用于内网自签证书环境。
- 驱动是进程级依赖，安装后需重启 API/worker 才生效。

## 6. 启用检查清单

1. 只启用实际需要的服务，并在 `.env` 中写全该服务的配置项。
2. 先用受控健康检查确认服务可达（Milvus `/healthz`、Docling `/health`、MinIO 控制台）。
3. 运行对应 `external_service` 测试；跳过不等于通过。
4. 把 `docs/integration-matrix.md` 中该项的“真实联调”从“待配置”改为实测结果，并记录版本与日期。
5. 可选服务不加入默认 `compose.yaml`；如需常驻，单独维护一份 compose override，避免影响默认启动时间与内存预算。
