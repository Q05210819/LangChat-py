# 前端契约与源码差异核查

固定上游提交：`2a6285a6b8c51d51cdc599771bb667a30bc03f5c`。本文为静态核查与设计要求；运行时契约仍需在实施任务 M0/M1 中以真实响应验证。

完整 Controller 静态索引见 [05-upstream-route-index.md](./05-upstream-route-index.md) 和 [upstream-routes.json](./upstream-routes.json)。共扫描 30 个 Controller 文件，提取 128 条方法映射；它不是展开所有 DTO 的 OpenAPI。

## 1. 接口兼容规则

- 平台路径 `/api/v1/...`，前端 API baseURL 默认 `/api`；前端 API 模块大多传入 `/v1/...`。
- 对外 OpenAI 入口单独保持 `/v1/chat/completions`。
- 普通响应结构为 `{"code":"SUCCESS","message":"...","data":...,"requestId":"..."}`，对应 `ApiResponse.java`。错误也使用相同平台 envelope；HTTP 鉴权状态需与前端拦截器配合。
- 不能把 FastAPI 默认 422 的 `detail` 响应原样暴露给既有页面，应统一转换请求校验错误。
- 平台 DTO 使用 camelCase；`id` 是字符串，`createTime/updateTime` 采用与上游兼容的毫秒时间戳，内部可使用 UTC datetime。
- 列表按原前端消费方式返回数组；分页参数可以限制查询，但不擅自把数组变为 `{items,total}`。
- 通用 CRUD 的新建、更新、删除多数返回布尔值；上传、Agent API Key 创建、会话创建等返回实体，以具体 API 模块为准。
- 请求体里来源字段（owner、organization、creator、roles 等）不能覆盖服务器认证上下文。

## 2. 认证与动态路由

登录数据包括 `userId`、`username`、`displayName`、`tenantId`、`tokenName`、`tokenValue`、`roles`、`permissions`。前端直接将 `tokenValue` 放入 `tokenName` 指定的头，不自动加 Bearer。

一期保持平台 `Authorization: <opaque-session-token>`，返回 `tokenName=Authorization`；对外应用 API 使用独立 `Authorization: Bearer <agent-api-key>`。两种入口分别认证，不能把平台会话 token 当成应用密钥。

平台 token 使用随机高熵值，数据库只保存查找散列和会话元数据；用户密码使用 Argon2id。默认有效期及退出失效由配置决定。默认保持原前端 `enableRefreshToken=false`，无需为了一个未启用的前端函数增加刷新体系。

已核查：前端声明 `/v1/auth/refresh`，`AuthController` 没有对应方法；`langchat-ui/packages/@core/preferences/src/config.ts` 明确默认关闭 refresh。只有决定启用刷新后才完整实现 cookie、CSRF/同源行为及刷新生命周期。

动态路由的每个节点包括 `children`、`component`、`meta`、`name`、`path`、`redirect`；meta 包括 `activePath`、`icon`、`hideInMenu`、`keepAlive`、`link`、`openInNewWindow`、`order`、`title`。组件标识沿用原菜单种子和前端 glob 映射，不能用 Python 模块路径代替。

## 3. 已确认的接口缺口

`src/api/aigc/chat.ts` 调用以下接口，但当前 `ChatController.java` 未提供这些方法：

| 方法 | 平台完整路径 | Python 应实现的行为 |
| --- | --- | --- |
| POST | `/api/v1/chat/conversations` | 创建当前用户会话，返回会话实体 |
| PUT | `/api/v1/chat/conversations/{conversationId}` | 修改本人会话（例如标题），返回布尔值 |
| DELETE | `/api/v1/chat/conversations/{conversationId}` | 删除本人会话，按策略处理消息和运行记录，返回布尔值 |

必须同时保留原有 GET 会话列表、GET 消息列表和 POST completions。不能因为原后端缺方法，就让前端操作继续失败。

## 4. SSE 的真实线格式

上游 `AgentStreamFluxUtil` 发送的是 `data: <JSON>\n\n`，普通分片不设置 SSE `event:` 名称。前端从 JSON 内推断语义。

```text
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1796000000,"model":"configured-model","choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1796000000,"model":"configured-model","choices":[{"index":0,"delta":{"content":"你好"},"finish_reason":null}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1796000000,"model":"configured-model","choices":[{"index":0,"delta":{"event":{"name":"tool.before","type":"tool","request_id":"call-...","tool_name":"example","arguments":"{}","status":"running"}},"finish_reason":null}]}

data: [DONE]

```

上面是示意样例，不代表只有这些事件。

- `message.start`：通过 `delta.role=assistant` 推断。
- `message.delta`：通过 `delta.content` 推断。
- `message.stop`：通过 `choice.finish_reason` 推断。
- `log.delta/tool.before/tool.executed/rag.retrieved/analysis.table/analysis.echart/message.completed/error/timeout`：从 `choices[0].delta.event.name` 识别。
- `message.completed` 的 event 包括 `conversation_id`、`message_id`、`finish_reason`、`status`、`usage`。
- 初始 `log.delta` 的 `detail` 包含 `conversation_id`；前端外层事件通过该处识别会话。
- 成功流结束应按上游的语义发送完成元数据、停止分片和 `[DONE]`；error/timeout 后也结束流。浏览器主动断开时无法保证还能写出 `[DONE]`，必须在服务端完成取消收尾。
- 使用 LF 双换行作为分片边界；前端先按 `\n\n` 分块。需要测试中文跨 UTF-8 分片、同包多个事件、末尾不足一个网络块以及空心跳。
- API 与 Nginx 禁用 SSE 缓冲；心跳使用注释行，不占用正常事件语义。

内部 RunEvent 可包含 run_id/seq/schema_version，但必须经过适配器输出上述结构，不能直接把 LangGraph 的内部事件送给原前端。

## 5. 对外 OpenAI 入口的行为修正

原 `OpenAiAgentChatController` 为每个 API Key 固定使用一个会话，只取最后一个用户消息，并从固定会话的最后一条 assistant 消息获取用量。并发调用和多个调用方共用密钥时，这不适合作为新的会话边界。

Python 设计：API Key 绑定 Agent 和服务主体；未显式传入扩展 conversation_id 的请求默认无状态，按本次完整 messages 处理；如提供会话 ID，必须在密钥/资源范围内验证归属。每次响应和用量从本次 run_id 聚合，不能读“该密钥最近一条消息”。

流式与非流式响应均按 Chat Completions 的核心格式输出。对外流不暴露平台内部日志、工具结果或 RAG 正文事件；这些信息保留在获授权的平台运行日志中。核心必需字段为 messages、stream、temperature、top_p、max_tokens；model 按 Agent 绑定映射，实施时记录可接受值。stream_options.include_usage 可用时按本次 run 汇总。不将此入口宣传为所有 OpenAI API 的完整替代。

## 6. 模型支持不能只看 README

- README 提及的供应商、AiProviderType 的枚举、前端选择器和模型工厂不是同一集合。
- 模型工厂显式处理聊天/向量的 OPENAI、DEEPSEEK、OPENAI_COMPATIBLE、OLLAMA、DASHSCOPE、ZHIPU、GEMINI；Azure/Anthropic 在枚举中存在，但此工厂未提供相应构建分支。
- 前端 `views/models/model-meta.ts` 还列出 VOLCENGINE、MINIMAX。其 enum 回退到 OpenAI 兼容不能证明其专有配置和所有能力均可用。
- DeepSeek 被前端标记为文本模型；不能因为后端经过通用 embedding 分支，就认定它提供向量能力。
- 模型名称列表只是上游示例，未向供应商验证当前可用性。本机也不能运行菜单中的所有 Ollama 示例。

实施阶段建立“供应商 + 协议 + 模型能力”的显式映射。对兼容协议正确使用对应端点；专有参数需要明确适配。不支持的组合保存/调用时返回可理解的错误，不能静默转到其他协议。

## 7. 文档、向量和数据源

- 原文档类型包含 FILE/TEXT/MARKDOWN/QA；文件扩展包括 PDF、doc/docx、xls/xlsx/csv、ppt/pptx、md/markdown、txt/text。
- 原解析模式 BUILTIN/DOCLING/AUTO 已经有前端选项与 Docling HTTP 适配。因此一期保留外接服务能力；默认内置解析，未配置时显式 DOCLING 应返回清楚的配置错误，AUTO 可以回退并记录来源。
- 原向量存储存在 PGVECTOR 和 MILVUS。PostgreSQL 是默认存储不等于移除 Milvus 接入能力。
- 原数据源支持 MYSQL/POSTGRESQL/ORACLE/SQLSERVER。按需安装驱动和连接外部测试库即可，不要求在本机同时运行四套数据库。

## 8. 为已确认的资源规则所需的前端补充

原知识库 DTO 没有 visibility 字段。Agent 状态枚举为 ENABLED/DRAFT/DISABLED，后端还接受 PUBLISHED/ARCHIVED 别名。启用状态与组织可见性需要分别建模，不能把 ENABLED 自动解释为向所有人公开。

用户已确认个人私有、显式共享。实现需给 Agent/知识库增加轻量的“仅自己/组织内共享”控件，沿用原页面组件和布局；其余页面保持原设计。下拉选项、菜单和路由按一期范围配置；图片页面可以保留源码，但本期不暴露尚未交付的入口。

平台基础设施凭据不在普通列表响应中返回。应用 API Key 保留原页面的复制功能：散列用于认证查询，加密原文用于授权读取；列表默认掩码，复制按钮改为调用 `GET /api/v1/aigc/agents/api-keys/{id}/secret` 受权限控制的读取操作，返回平台 envelope，data 中为 apiKey。真实值仅返回给创建者/有专用管理权限者，不进入列表公共 DTO 或日志；不能让按钮复制掩码。该操作是已明确允许的最小前端兼容改动。
