# 远端 MCP STDIO Engine 部署说明

本文档说明 LangChat Python 后端如何运行 `STDIO` / `DOCKER` 类型的 MCP 服务，以及为什么
它默认关闭、必须显式配置后才可用。网络型（`HTTP` / `SSE`）MCP 不依赖本文档。

## 1. 结论先行

- **默认不可用。** `LANGCHAT_MCP_ENGINE_ENABLED` 默认为 `false`。未启用时任何 STDIO/DOCKER
  服务都会在连接阶段返回 `MCP_STDIO_NOT_CONFIGURED`（HTTP 400），不会尝试启动容器。
- **不连本机 Docker socket。** `LANGCHAT_MCP_ENGINE_DOCKER_HOST` 只接受 `tcp://` 或
  `ssh://`，`unix:///var/run/docker.sock` 之类的本地 socket 会被拒绝并返回
  `MCP_STDIO_NOT_CONFIGURED`。API 进程与 Docker daemon 必须跨主机或经 SSH 访问。
- **镜像白名单。** 只有 `LANGCHAT_MCP_ENGINE_ALLOWED_IMAGES` 中列出的镜像可以运行，否则
  返回 `MCP_ENGINE_IMAGE_DENIED`（HTTP 400）。白名单为空时一律拒绝。
- **不引入独立 runner 服务。** 引擎就在 API 进程内，用 Docker CLI 拉起一次性容器；没有额外
  的调度服务或常驻容器。
- **并发固定为 1。** `LANGCHAT_MCP_ENGINE_CONCURRENCY` 默认 1（上限 4），超出时返回
  `MCP_ENGINE_BUSY`（HTTP 429）。本机预算约束下请保持 1。

## 2. 配置项

所有变量使用 `LANGCHAT_` 前缀（见 `backend/app/settings.py`）。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `LANGCHAT_MCP_ENGINE_ENABLED` | `false` | 总开关；关闭时 STDIO/DOCKER 一律不可用 |
| `LANGCHAT_MCP_ENGINE_DOCKER_HOST` | 空 | Docker daemon 地址，仅 `tcp://` / `ssh://` |
| `LANGCHAT_MCP_ENGINE_CERT_PATH` | 空 | 远端 TLS 证书目录（含 `ca.pem` / `cert.pem` / `key.pem`） |
| `LANGCHAT_MCP_ENGINE_TLS_VERIFY` | `true` | `tcp://` 时强制校验；无有效证书目录则拒绝启动 |
| `LANGCHAT_MCP_ENGINE_ALLOWED_IMAGES` | 空 | 镜像白名单（逗号分隔或 JSON 列表） |
| `LANGCHAT_MCP_ENGINE_MEMORY_LIMIT` | `512m` | 容器内存上限 |
| `LANGCHAT_MCP_ENGINE_CPUS` | `1.0` | 容器 CPU 上限 |
| `LANGCHAT_MCP_ENGINE_PIDS_LIMIT` | `256` | 容器进程数上限 |
| `LANGCHAT_MCP_ENGINE_CONCURRENCY` | `1` | 同时运行的 STDIO 容器数上限 |
| `LANGCHAT_MCP_CONNECT_TIMEOUT_SECONDS` | `15` | 建连 / 初始化 / 工具发现超时 |
| `LANGCHAT_MCP_TOOL_TIMEOUT_SECONDS` | `30` | 单次 MCP 工具调用超时 |
| `LANGCHAT_MCP_MAX_TOOLS_PER_SERVER` | `100` | 单个服务最多注册的工具数 |

`tcp://` + `TLS_VERIFY=true` 时，`CERT_PATH` 必须存在且目录非空，否则
`MCP_STDIO_NOT_CONFIGURED`。`ssh://` 方式由 Docker CLI 自行使用 SSH 密钥，不需要证书目录。

## 3. 容器启动方式

后端把每个 STDIO 服务转成一条固定形态的 Docker 命令（见 `backend/app/tools/mcp_stdio.py`）：

```text
docker -H <host> run --rm -i \
  --name langchat-mcp-<server>-<random> \
  --label langchat.mcp=1 \
  --memory <limit> --cpus <cpus> --pids-limit <pids> \
  --security-opt no-new-privileges \
  [-e KEY=VALUE ...] \
  <image> [args...]
```

约束：

- 不挂载任何卷（没有 `-v`），容器看不到宿主机文件系统或 Docker socket。
- `-i` 保持 stdin 打开，MCP 走容器内进程的 stdio。
- `args` 与 `env` 来自服务的 `mcpJson`，分别限制 32 项 / 每项 500 字符，拒绝控制字符。
- 容器名带随机后缀，避免并发或残留冲突。

## 4. 生命周期与清理

- 每个 run 独立建立连接；run 结束（正常、超时、取消、异常）都会在 `finally` 中关闭会话。
- 关闭时先结束 MCP 会话，再 `docker rm -f <container>` 兜底清理，超时 5 秒，失败只记日志。
- 没有跨 run 的会话缓存：修改了 header / 端点 / 镜像后，下一次 run 必然使用新配置，
  不同授权上下文的凭据不会复用。

## 5. 网络型 MCP 的映射（诚实说明）

- 前端配置里的 `HTTP` 与 `SSE` 两种传输，后端**都**通过官方 Python SDK 的
  Streamable HTTP 客户端（`mcp.client.streamable_http`）连接同一个 `sse_url`。
- **没有实现旧版 HTTP+SSE 双端点握手**（`GET /sse` + `POST /messages`）。如果上游只支持
  旧协议，需要单独适配；当前不伪造成功，连接会失败并记录 `MCP_CONNECT_FAILED`。
- 鉴权头由服务配置的 `headers` 提供；握手返回 401/403 时映射为 `MCP_AUTH_FAILED`（403）。

## 6. 错误码

| 错误码 | HTTP | 场景 |
| --- | --- | --- |
| `MCP_STDIO_NOT_CONFIGURED` | 400 | 引擎未启用、host 为空/本地 socket、白名单为空、tcp 无证书 |
| `MCP_ENGINE_IMAGE_DENIED` | 400 | 镜像不在白名单 |
| `MCP_ENGINE_BUSY` | 429 | 并发已满 |
| `MCP_CONFIG_INVALID` | 400 | 传输类型、端点、`mcpJson`、`args`/`env` 不合法 |
| `MCP_AUTH_FAILED` | 403 | 握手 401/403 |
| `MCP_CONNECT_TIMEOUT` | 504 | 建连 / 初始化 / 工具发现超时 |
| `MCP_CONNECT_FAILED` | 502 | 其他连接失败（运行时会跳过该服务并继续回答） |
| `MCP_TOOL_TIMEOUT` | 504 | 工具调用超时，作为失败的工具结果回给模型 |
| `MCP_TOOL_FAILED` | 502 | 工具返回错误，作为失败的工具结果回给模型，不自动重试 |
| `AGENT_MCP_NOT_FOUND` | 400 | Agent 绑定了不存在的 MCP 服务 |

## 7. 自动验证 vs 真实联调

自动验证（本机可跑，`backend/tests/integration/test_mcp_sessions.py`）：

- 用官方 SDK 的 `MCPServer` 起真实 Streamable HTTP 服务（uvicorn + 随机端口），验证工具发现、
  调用、参数校验、鉴权失败、建连超时、工具超时/报错、每 run 独立会话、配置指纹轮换、
  端到端工具循环与 `tool.before` / `tool.executed` 事件。
- STDIO 侧验证未配置即失败、本地 socket 被拒、镜像白名单、固定启动参数、无卷挂载。

真实联调待配置（本机没有远端 Docker daemon / 证书，未执行）：

- 真实 `tcp://` + mTLS 或 `ssh://` 的 Docker daemon；
- 白名单中的真实 MCP 镜像；
- 容器创建、`docker rm -f` 清理与并发 1 的实际行为；
- 旧版 HTTP+SSE 上游（如确实存在）的兼容性结论。

这些项在 `docs/implementation-progress.md` 的连接矩阵中单独标注为「待联调」，不以自动化
测试冒充通过。
