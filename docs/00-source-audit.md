# LangNexa Python 复刻：原项目核查基线

状态：原项目静态核查记录，保留事实和证据；需求访谈已结束，最终选择以 01-design-decisions.md 和 langnexa-python-design.md 为准。

## 1. 来源与版本

- 上游：https://github.com/LangChat/langchat
- 固定提交：`2a6285a6b8c51d51cdc599771bb667a30bc03f5c`
- 提交时间：2026-09-27T22:23:50+08:00
- 提交说明：`docs: 更新知识库功能截图`
- 本地源码：`reference/langchat/`，为浅克隆。最终方案、契约和验收均应针对固定提交，不应跟随浮动 HEAD。
- 核查方式：阅读公开源码、前端 API 类型、Java Controller、数据库脚本和部署文件；尚未运行 Java 后端或前端，未完成运行时兼容验证。

## 2. 已核实的产品范围

README 同时介绍开源产品和商业产品。不能把商业版宣传内容当作当前开源仓库的实现承诺。以下是在开源源码中找到对应入口的模块，具体行为仍需继续追踪 Service 与前端调用。

| 模块 | 主要证据 |
| --- | --- |
| 登录、当前用户、动态路由 | `langchat-auth/.../controller/AuthController.java`；`langchat-ui/apps/langchat/src/api/core/auth.ts`、`menu.ts` |
| 用户、角色、菜单及授权 | `langchat-auth/.../controller/Aigc*Controller.java`；前端 `src/api/auth/` |
| 模型管理 | `langchat-aigc/langchat-aigc-api/.../controller/AigcModelController.java`；前端 `src/api/aigc/model.ts` |
| Agent 配置、API Key | `AigcAgentController.java`、`AigcAgentApiKeyController.java`；前端 `agent.ts`、`agent-api-key.ts` |
| 会话、消息、运行事件 | `ChatController.java`、`AgentChatController.java`、`AigcMessageEventController.java`；前端 `chat.ts` |
| OpenAI 兼容入口 | `langchat-core/.../chat/controller/OpenAiAgentChatController.java` |
| 知识库、上传、解析、分段、索引 | `AigcKnowledgeController.java`、`AigcDocsController.java`、`KnowledgeIndexController.java`、`KnowledgeSegmentController.java` |
| 向量存储配置 | `AigcVectorStoreController.java`；前端 `vector-store.ts` |
| Skills 包上传、文件管理 | `AigcSkillController.java`；前端 `skill.ts` |
| MCP 配置 | `AigcMcpController.java`；前端 `mcp.ts` |
| 数据源与智能问数 | `langchat-datasource/.../controller/AigcDatasourceController.java`、`DataAnalysisController.java` |
| 图片能力 | `langchat-core/.../image/controller/ImageController.java`；前端 `image.ts` |
| 应用发现与监控 | `ExploreController.java`、`ModelCallMonitorController.java`；前端 `core/explore.ts`、`core/monitor.ts` |

这里的 `...` 表示 Java 包目录；交接时可按文件名在固定提交中定位，不应据此拼接不存在的完整路径。

## 3. 前端复用的实际约束

前端为 Vue 3 + TypeScript + Vben Admin + Naive UI + Pinia + Vue Router，采用 pnpm workspace。应用目录是 `langchat-ui/apps/langchat/`，依赖同一仓库的 `packages/` 和 `internal/`。只复制应用目录会丢失 workspace 依赖；能否裁剪需要另行验证。

运行要求见 `langchat-ui/package.json`：Node `^20.19.0 || ^22.18.0 || ^24.0.0`，pnpm `>=10.0.0`。

### 3.1 URL 与成功响应

- 前端多数调用使用 `/v1/...`，由 API baseURL 拼接；Java 平台接口多数位于 `/api/v1/...`。
- 对外 OpenAI 接口是独立的 `/v1/chat/completions`，不能机械地加上 `/api`。
- `src/api/request.ts` 将 `code === 'SUCCESS'` 作为成功条件，并取 `data`。Python 框架默认响应格式不满足这个约定。
- 通用 CRUD 的列表类型是数组，创建、更新、删除的前端类型多为布尔值；具体接口仍以对应前端类型和原实现为准，不能统一替换成框架分页结构。

### 3.2 认证与路由

- 登录调用 `/v1/auth/login`，提交 `username` 与 `password`。
- 前端从返回数据读取 `tokenValue` 和 `tokenName`，转为内部 `accessToken`。
- 请求拦截器直接使用 token 字符串，不会自动加 `Bearer ` 前缀。
- 当前用户数据涉及 `userId`、`username`、`displayName`、`roles`、`permissions`、可选 `tenantId`。
- 动态路由入口为 `/api/v1/auth/access-routes`。
- 前端声明了 `/v1/auth/refresh`，但已查看的 `AuthController` 没有该方法；需进一步核查刷新开关与其他实现，不能假定此端点可用。
- 不能仅隐藏菜单实现权限；最终设计需明确服务端的资源访问边界。

### 3.3 数据序列化

前端 `src/api/aigc/_shared.ts` 中基础实体的 `id` 为字符串，时间字段 `createTime`、`updateTime` 为数字。兼容设计以毫秒时间戳和字符串 ID 设计；详细约定、空值和运行采样验证见 04-frontend-contracts.md。

### 3.4 SSE

前端 `src/api/aigc/chat.ts` 定义了以下事件名：

`message.start`、`message.delta`、`message.completed`、`message.stop`、`log.delta`、`tool.before`、`tool.executed`、`rag.retrieved`、`analysis.table`、`analysis.echart`、`done`、`error`、`timeout`。

前端还声明了外层事件对象和 OpenAI 风格 chunk 类型。最终方案需要根据实际解析器、服务端发送器和消费组件，记录事件名、payload、顺序、完成标识及异常路径。只有 token 文本相同不足以证明兼容。

## 4. 原部署与数据

`docker/docker-compose.yml` 的基础服务包括应用、MySQL 8、PostgreSQL 16 + pgvector、RustFS（S3 兼容对象存储）。最终选择是 PostgreSQL + pgvector 主存储、默认本地文件卷、可选 S3，并按本机预算配置 Redis/任务 worker，详见设计方案。

`docs/db/langnexa.sql` 包括会话、文档、知识库、日志、MCP、菜单、消息、消息事件、模型、模型调用日志、Agent、Agent API Key、Skill、角色、对象存储、角色菜单、分段、用户、用户角色、向量存储、数据源等表。

存在 `tenantId` 字段或相关类型不等于已经满足 SaaS 多租户隔离；如需多租户，必须另外审查查询、文件、向量检索、任务和凭据的隔离。

## 5. 复用说明

根目录为 Apache-2.0；`NOTICE` 说明 `langchat-ui` 包含 Vue Vben Admin 及其他 MIT 许可材料。复制源文件时保留适用的 LICENSE、NOTICE 和版权声明；具体文件以其许可为准。

## 6. 访谈后需要交付的实施材料

1. 已确认的功能清单、非目标和阶段顺序。
2. Python 技术选型及选择理由；与原 Java 模块的对应关系。
3. 前端契约清单：路径、方法、鉴权、请求、响应、枚举、错误与 SSE。
4. 数据模型、初始化及需要时的数据迁移方案。
5. Agent、RAG、工具、MCP、智能问数的具体执行流程与边界。
6. 文件、凭据、权限、任务恢复、取消及超时处理。
7. 部署与本地开发方式。
8. Claude Code 实施任务、依赖、完成条件与验收用例。
9. 上游已发现的不一致、明确允许的修复及前端变更清单。

## 7. 静态核查范围与实施阶段需验证的事实

- 前端实际使用的完整接口集合与服务端完整响应样例。
- SSE 消费器和发送器在成功、失败、取消等情况下的真实行为。
- Skills 文档读取和 MCP 实际传输已追踪到源码；网络/STDIO/权限的运行效果在实施阶段联调。
- 各模型、向量后端、数据源类型的实际支持情况。
- 文档解析格式、分段策略、索引任务状态机和重试行为。
- 原实现的资源归属规则、默认用户及初始化数据。

这些是源码研究任务，由设计方查证，不应让需求方猜测。

## 后续核查进展

本次已补充 Skills 文档读取、MCP 实际传输、Docling 适配、模型集合不一致、会话 API 缺口和 SSE 实际编码的源码证据。详见 04-frontend-contracts.md；静态提取 30 个 Controller 的 128 条映射，见 05-upstream-route-index.md。前端刷新默认关闭已核实；本机硬件与容量见 03-local-capacity.md。以上仍不替代运行验证。
