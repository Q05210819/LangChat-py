# Claude Code 交接入口：LangNexa Python 复刻 v1.0

**状态：Q1–Q13 需求决策已完成，设计交接版已形成。** 本包交付设计与实施指引；本次未编写产品代码。用户另行将本包和[启动提示词](./CLAUDE-IMPLEMENTATION-PROMPT.md)交给 Claude Code 开始实施，不需要重复访谈已确认选择。

## 用户目标与一期范围

将 [LangChat](https://github.com/LangChat/langchat) Java 后端重建为 Python，复用原 Vue 前端。参考提交固定为 `2a6285a6b8c51d51cdc599771bb667a30bc03f5c`。一期实现图一的多模型、标准 Agent、SSE/OpenAI 核心接口、RAG、Skills/MCP、自然语言问数和 RBAC，保留原市场入口与基础监控。

图二的工作流/Agentic/多 Agent、记忆与压缩、工作空间与产物、多媒体、A2A、组织/数据权限及治理后续开发。扩展方案有明确边界，不预先创建整套二期空实现。图二只有需求描述，不能假定可获取商业版源码。

## 阅读顺序

1. [决策记录](./docs/01-design-decisions.md)：Q1–Q13 已确认内容，区分用户选择与设计方参数。
2. [正式架构方案](./docs/langnexa-python-design.md)：技术栈、模块、数据模型、运行/权限/索引/工具/问数、部署与扩展。
3. [前端契约](./docs/04-frontend-contracts.md)：原接口、SSE、字段、认证及已发现缺口。
4. [硬件与容量](./docs/03-local-capacity.md)：实际机器预算和待验证目标。
5. [实施里程碑](./docs/06-implementation-tasks.md)及[逐任务执行计划](./docs/07-claude-execution-plan.md)：M0–M8、T1–T14 的文件/接口/验证步骤。
6. [扩展边界](./docs/02-extension-boundaries.md)、[统一术语](./CONTEXT.md)。
7. [上游核查记录](./docs/00-source-audit.md)、[静态路由索引](./docs/05-upstream-route-index.md)及[机器可读索引](./docs/upstream-routes.json)。

正式方案为架构与行为基准；执行计划细化文件和顺序，契约文档约束原前端线格式。若实际固定源码与静态描述不符，查证并同步文档，不能以“兼容”为由保留已明确修正的数据串读或缺失接口。

## 已确定的工程路线

- Python 3.12、FastAPI、Pydantic 2、SQLAlchemy 2/Alembic、LangGraph，模块化单体。
- PostgreSQL + pgvector 为业务/默认向量主存储；Celery + Redis，单并发文档 worker；默认本地文件卷，可选 S3。
- 单组织、多用户、RBAC，全新安装，Docker Compose，Windows + WSL2 开发、Linux 单机部署。
- **云端/远程聊天和 embedding 为主（Q12）**；Ollama 可选，不下载本地大模型作为启动前提。
- 会话私人；Agent/KB 默认私人、显式组织共享；**共享 Agent 只用同范围共享 KB（Q13）**，发布/绑定/运行/检索均检查，撤销后停止后续读取。
- Skills 只读文档并调用已注册工具/可信 MCP；任意脚本和安全沙箱后续开发。默认网络 MCP，可选运维配置的远端 Docker Engine mTLS 支持 STDIO，主 API 无宿主 socket。
- 复用 `langchat-ui` 整个 pnpm workspace。只允许已明确的最小改动：可见性控件、API Key 授权复制、必要协议/菜单兼容修正；保留原布局组件和设计。

## 本机预算与实现优先级

已读硬件：i7-13620H、15.8GiB RAM、RTX 4050 Laptop 6GB，Docker 内存视图约 7.65GiB。基础容器限制合计起点约 3GiB。默认 1 API worker、1 文档并发；日常目标 1–3 路对话，受控压测目标 5 路，20 账号/200 文档/20,000 分段用于验收集，不是证明过的容量上限。

先完成登录到 Agent 流式调试的纵向链路，再知识、工具、问数、对外 API/运营与可选连接。外部重服务按需接入，不同时在本机部署所有数据库/模型/解析器。

## 固定参考源码

当前工作区含 `reference/langchat/`。交接压缩包不包含源仓库，接收方若未获得源码，执行以下命令获取；已有目录先检查状态，不覆盖本地改动：

```sh
git clone --filter=blob:none --no-checkout https://github.com/LangChat/langchat.git reference/langchat
git -C reference/langchat fetch origin 2a6285a6b8c51d51cdc599771bb667a30bc03f5c
git -C reference/langchat checkout --detach 2a6285a6b8c51d51cdc599771bb667a30bc03f5c
git -C reference/langchat rev-parse HEAD
```

最后一行必须是该 SHA。实现放 `backend/` 和从 `langchat-ui/` 完整复制的 `frontend/`，不要改参考目录。根 Apache-2.0、前端 MIT 和适用 NOTICE 随复制保留。`reference/skills/` 是访谈参考，不是产品运行时 Skill 包，也不是实施依赖。

## 需要特别处理的上游差异

- 原前端调用了原 Java ChatController 缺少的会话 POST/PUT/DELETE，Python 必须补齐。
- SSE 是 `data: OpenAI风格JSON`，语义事件位于 `choices[0].delta.event`；不直接输出 LangGraph 事件。
- 平台 token 原样放入 Authorization；外部应用 API 才使用 Bearer。默认 refresh 关闭。
- 原 API Key 使用固定会话并只取最后 user 消息；新实现默认完整 messages、无状态，每次用量归属 run，避免请求串历史。
- 供应商列表/枚举/工厂不一致，MCP SSE 字段实际映射 Streamable HTTP；各连接必须区分代码实现、自动验证和真实服务联调。
- 分段编辑后不能混用新正文与旧向量；任务重复执行/旧 worker 恢复不能激活失效代次。

## 进度与交付规则

Claude Code 从 T1/M0 开始，每任务维护 `docs/implementation-progress.md`，以实际自动验证和页面操作说明完成度。缺真实模型密钥/数据库时继续完成不依赖它们的工作，记录待联调条件，不能将假响应或跳过测试写成已通过。

最终产品交付包括源码/迁移、完整前端及变更清单、锁文件、Compose/环境示例、自动测试、连接矩阵、容量/恢复报告与部署文档。可直接复制[独立启动提示词](./CLAUDE-IMPLEMENTATION-PROMPT.md)，无需把本会话完整聊天记录交给 Claude Code。

## 本设计包已核查与未核查

已静态研究固定源码，提取 30 个 Controller 的 128 条映射，读取实际本机硬件，并对设计包做文件/链接/JSON/来源一致性检查。静态路由索引不是完整 OpenAPI。最近一次文档检查结果见 [handoff-verification.json](./docs/handoff-verification.json)。

尚未启动原 Java/Vue 产品，也未实现 Python 产品；未做真实模型、数据库、MCP 或性能联调。所有容量数值是工程目标，实施后需更新为实测结果。文档交付完成不等于一期产品实现或验收完成。
