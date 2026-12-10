# 平台 API 契约（Platform API）

> 生成日期：2026-12-06。迁移 HEAD：`0035_knowledge_hnsw_index`（见 `alembic heads`）。
>
> **唯一机器可读来源**：`docs/contracts/openapi.json`（OpenAPI 3.1.0，title `LangNexa Python`，version `0.1.0`）。
> 本文档的路由、方法与请求字段均由该文件直接导出（147 paths / 226 operations / 81 component schemas）。
> 鉴权、错误信封与 SSE 行为由真实代码核对；OpenAPI 未建模这些部分，不能从该文件推断。
>
> **不虚构响应字段**：OpenAPI 中所有 2xx 响应均未建模（无 `content.schema`），只有 422 引用
> `HTTPValidationError`。因此本文档只承诺“请求字段与路由”与 OpenAPI 一致；成功响应结构以代码为准，
> 并在涉及处注明，而不是伪装成规范保证。

## 1. 传输、信封与请求追踪

- 平台业务接口前缀 `/api/v1/`；外部 OpenAI 兼容接口前缀 `/v1/`；健康检查为 `/health/live`、`/health/ready`。
- 请求与响应均为 UTF-8 JSON（SSE 见 §6）。
- 请求追踪：读取请求头 `X-Request-Id`；缺省时生成 uuid4 十六进制。响应头回写 `X-Request-Id` 与
  `X-Trace-Id`，平台信封中的 `requestId` 亦为该值（`backend/app/api/errors.py:99-134`）。
- 平台成功信封：

```json
{"code": "SUCCESS", "message": "success", "data": {}, "requestId": "<id>"}
```

- 平台错误信封：

```json
{"code": "<CODE>", "message": "<message>", "data": null, "requestId": "<id>"}
```

- **外部 `/v1/...` 不使用平台信封**：错误为 `{"error": {"message", "type", "param", "code"}}`
  （`backend/app/api/errors.py:85-96`）。运行时通过路径前缀 `/v1/` 判定（`is_external_path`）。

### 1.1 HTTP 状态与错误信封的生成规则

| 来源 | 规则 | HTTP 状态 |
| --- | --- | --- |
| `PlatformError(code, message, http_status=None)` | `http_status` 为空时：`code` 以 `AUTH_` 开头 → 401，否则 → 400；显式传入则保留 | 401 / 400 / 显式值 |
| `RequestValidationError` | 平台路径 → `COMMON_400`；`/v1` → OpenAI `invalid_request_error` | 400 |
| `HTTPException` | 平台路径：401/403 → `AUTH_<status>`，其他 → `COMMON_<status>`；`/v1` → OpenAI 错误 | 原状态 |
| 未捕获异常 | 平台 → `COMMON_500`（`系统异常`，不泄露原始异常/SQL/凭据）；`/v1` → `api_error` | 500 |

> 注意：FastAPI 默认的 422 校验响应被本应用的异常处理器改写为 400（平台 `COMMON_400` / `/v1`
> `invalid_request_error`）。OpenAPI 自动生成的 422 `HTTPValidationError` 只是规范的静态产物，
> 不是本服务的运行时行为。

## 2. 鉴权

### 2.1 平台会话令牌（`/api/v1/...`）

1. `POST /api/v1/auth/login`，请求体 `LoginInput`（见 §4）。成功响应为平台信封，`data` 中含
   `tokenName` 与 `tokenValue`（`LoginDTO` 字段，camelCase 序列化）。
2. `tokenValue` 是**不透明会话令牌**（`secrets.token_urlsafe(32)`）；数据库只存其 SHA-256
   （`token_hash`），不存明文（`backend/app/auth/service.py:44-46,217-224`）。
3. 平台客户端把该值放进请求头：`Authorization: <tokenValue>`。
   **没有 `Bearer` 前缀，也不是 JWT**；服务端对请求头值直接做 SHA-256 后查会话
   （`backend/app/auth/service.py:301-320`）。不要把 `tokenValue` 误写成 `Bearer ...`。
4. 会话有 TTL（`session_ttl_seconds`）；无效/过期/被吊销时返回 `AUTH_401`。
5. 登录失败语义：`AUTH_1001`（用户名或密码错误，401）、`AUTH_1002`（账户锁定，423）、
   `AUTH_ORG_REQUIRED`（同一用户名跨组织歧义，409）、`AUTH_RATE_LIMITED`（登录过频，429）。
   登录限流在数据库与失败计数之前执行，避免“被限流”伪装成“密码错误”。

### 2.2 外部 Agent API Key（`/v1/...`）

1. 请求头：`Authorization: Bearer sk-lc-<...>`。`_bearer()` 大小写不敏感地剥离 `bearer ` 前缀
   （`backend/app/api/openai.py:151-156`）。
2. 服务端按 `key_hash`（SHA-256）查 Agent API Key，并要求：Key 状态 `ENABLED`、创建者用户仍有效、
   与 Key 同组织；Key 的授权集合必须含 `agent:run:<agent_id>`。
3. **模型名不决定 Agent**：`bound_agent_id(principal)` 从 Key 的授权中解析绑定的 Agent；
   缺少 `agent:run:<agent_id>` 授权时返回 `AUTH_403`（`backend/app/agents/api_keys.py:55,243-290`）。
   请求体中的 `model` 只用于回显与日志，不用于路由到别的 Agent。
4. 每次调用按组织套餐执行 RPM 限流（entitlements）；超限由限流器返回 429。
5. API Key 本身是机密：创建时仅返回一次明文（`sk-lc-` 前缀），之后只能看到摘要/元数据。

## 3. 路由清单（147 paths / 226 operations）

> 下表由 `docs/contracts/openapi.json` 直接生成，path、method、operationId 与请求模型名逐项一致。
> `Request body` 列中的模型名即该操作 `requestBody` 的 schema；`—` 表示无请求体。
> operationId 为 FastAPI 自动生成值，可能随代码重构变化；path 与 method 是稳定契约。

| 分组 | paths | operations |
| --- | --- | --- |
| 外部 OpenAI 兼容 `/v1` | 1 | 1 |
| 鉴权与会话 `/api/v1/auth` | 16 | 32 |
| 聊天 `/api/v1/chat` | 4 | 6 |
| AIGC / Agent / 知识库 `/api/v1/aigc` | 87 | 137 |
| 知识库核心 `/api/v1/core` | 9 | 11 |
| 数据源 `/api/v1/datasources` | 12 | 18 |
| 查询审核 `/api/v1/query-reviews` | 5 | 5 |
| 部门 `/api/v1/departments` | 3 | 6 |
| 图像 `/api/v1/image` | 2 | 2 |
| 视频 `/api/v1/video` | 1 | 1 |
| 媒体 `/api/v1/media` | 1 | 1 |
| 市场 `/api/v1/market` | 2 | 2 |
| 探索 `/api/v1/explore` | 1 | 1 |
| 监控 `/api/v1/monitor` | 1 | 1 |
| 健康检查 `/health` | 2 | 2 |
| **合计** | **147** | **226** |

### 外部 OpenAI 兼容 `/v1`（1 paths / 1 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/v1/chat/completions` | POST | POST `chat_completions_v1_chat_completions_post` | POST ChatCompletionRequest |

### 鉴权与会话 `/api/v1/auth`（16 paths / 32 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/auth/access-routes` | GET | GET `routes_api_v1_auth_access_routes_get` | GET — |
| `/api/v1/auth/business-permission-maps` | GET, PUT | GET `get_business_permission_maps_api_v1_auth_business_permission_maps_get`<br>PUT `set_business_permission_maps_api_v1_auth_business_permission_maps_put` | GET —<br>PUT array |
| `/api/v1/auth/login` | POST | POST `login_api_v1_auth_login_post` | POST LoginInput |
| `/api/v1/auth/logout` | POST | POST `logout_api_v1_auth_logout_post` | POST — |
| `/api/v1/auth/me` | GET | GET `me_api_v1_auth_me_get` | GET — |
| `/api/v1/auth/menus` | GET, POST | GET `menus_list_items_api_v1_auth_menus_get`<br>POST `menus_create_api_v1_auth_menus_post` | GET —<br>POST MenuInput |
| `/api/v1/auth/menus/tree` | GET | GET `menus_tree_api_v1_auth_menus_tree_get` | GET — |
| `/api/v1/auth/menus/{entity_id}` | GET, PUT, DELETE | GET `menus_detail_api_v1_auth_menus__entity_id__get`<br>PUT `menus_edit_api_v1_auth_menus__entity_id__put`<br>DELETE `menus_remove_api_v1_auth_menus__entity_id__delete` | GET —<br>PUT MenuInput<br>DELETE — |
| `/api/v1/auth/role-menus` | GET, POST, DELETE | GET `role_menus_api_v1_auth_role_menus_get`<br>POST `grant_menu_api_v1_auth_role_menus_post`<br>DELETE `revoke_menu_api_v1_auth_role_menus_delete` | GET —<br>POST RoleMenuInput<br>DELETE RoleMenuInput |
| `/api/v1/auth/roles` | GET, POST | GET `roles_list_items_api_v1_auth_roles_get`<br>POST `roles_create_api_v1_auth_roles_post` | GET —<br>POST RoleInput |
| `/api/v1/auth/roles/{entity_id}` | GET, PUT, DELETE | GET `roles_detail_api_v1_auth_roles__entity_id__get`<br>PUT `roles_edit_api_v1_auth_roles__entity_id__put`<br>DELETE `roles_remove_api_v1_auth_roles__entity_id__delete` | GET —<br>PUT RoleInput<br>DELETE — |
| `/api/v1/auth/roles/{role_id}/data-scopes` | GET, PUT | GET `get_role_data_scopes_api_v1_auth_roles__role_id__data_scopes_get`<br>PUT `set_role_data_scopes_api_v1_auth_roles__role_id__data_scopes_put` | GET —<br>PUT array |
| `/api/v1/auth/user-roles` | GET, POST, DELETE | GET `user_roles_api_v1_auth_user_roles_get`<br>POST `grant_role_api_v1_auth_user_roles_post`<br>DELETE `revoke_role_api_v1_auth_user_roles_delete` | GET —<br>POST UserRoleInput<br>DELETE UserRoleInput |
| `/api/v1/auth/users` | GET, POST | GET `users_list_items_api_v1_auth_users_get`<br>POST `users_create_api_v1_auth_users_post` | GET —<br>POST UserInput |
| `/api/v1/auth/users/{entity_id}` | GET, PUT, DELETE | GET `users_detail_api_v1_auth_users__entity_id__get`<br>PUT `users_edit_api_v1_auth_users__entity_id__put`<br>DELETE `users_remove_api_v1_auth_users__entity_id__delete` | GET —<br>PUT UserInput<br>DELETE — |
| `/api/v1/auth/users/{user_id}/departments` | GET, PUT | GET `get_user_departments_api_v1_auth_users__user_id__departments_get`<br>PUT `set_user_departments_api_v1_auth_users__user_id__departments_put` | GET —<br>PUT UserDepartmentsInput |

### 聊天 `/api/v1/chat`（4 paths / 6 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/chat/completions` | POST | POST `completions_api_v1_chat_completions_post` | POST ChatCompletionInput |
| `/api/v1/chat/conversations` | GET, POST | GET `list_conversations_api_v1_chat_conversations_get`<br>POST `create_conversation_api_v1_chat_conversations_post` | GET —<br>POST ConversationInput |
| `/api/v1/chat/conversations/{conversation_id}` | PUT, DELETE | PUT `rename_conversation_api_v1_chat_conversations__conversation_id__put`<br>DELETE `delete_conversation_api_v1_chat_conversations__conversation_id__delete` | PUT ConversationUpdate<br>DELETE — |
| `/api/v1/chat/conversations/{conversation_id}/messages` | GET | GET `conversation_messages_api_v1_chat_conversations__conversation_id__messages_get` | GET — |

### AIGC / Agent / 知识库 `/api/v1/aigc`（87 paths / 137 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/aigc/a2a/peers` | GET, POST | GET `list_a2a_peers_api_v1_aigc_a2a_peers_get`<br>POST `create_a2a_peer_api_v1_aigc_a2a_peers_post` | GET —<br>POST A2APeerInput |
| `/api/v1/aigc/a2a/peers/{peer_id}` | GET, DELETE | GET `get_a2a_peer_api_v1_aigc_a2a_peers__peer_id__get`<br>DELETE `delete_a2a_peer_api_v1_aigc_a2a_peers__peer_id__delete` | GET —<br>DELETE — |
| `/api/v1/aigc/a2a/peers/{peer_id}/discover` | POST | POST `discover_a2a_peer_api_v1_aigc_a2a_peers__peer_id__discover_post` | POST — |
| `/api/v1/aigc/agents` | GET, POST | GET `list_agents_api_v1_aigc_agents_get`<br>POST `create_agent_api_v1_aigc_agents_post` | GET —<br>POST AgentInput |
| `/api/v1/aigc/agents/api-keys/{key_id}` | PUT, DELETE | PUT `update_api_key_api_v1_aigc_agents_api_keys__key_id__put`<br>DELETE `delete_api_key_api_v1_aigc_agents_api_keys__key_id__delete` | PUT AgentApiKeyUpdate<br>DELETE — |
| `/api/v1/aigc/agents/api-keys/{key_id}/messages` | GET | GET `api_key_messages_api_v1_aigc_agents_api_keys__key_id__messages_get` | GET — |
| `/api/v1/aigc/agents/api-keys/{key_id}/secret` | GET | GET `api_key_secret_api_v1_aigc_agents_api_keys__key_id__secret_get` | GET — |
| `/api/v1/aigc/agents/{agent_id}` | GET, PUT, DELETE | GET `get_agent_api_v1_aigc_agents__agent_id__get`<br>PUT `update_agent_api_v1_aigc_agents__agent_id__put`<br>DELETE `delete_agent_api_v1_aigc_agents__agent_id__delete` | GET —<br>PUT AgentInput<br>DELETE — |
| `/api/v1/aigc/agents/{agent_id}/api-keys` | GET, POST | GET `list_api_keys_api_v1_aigc_agents__agent_id__api_keys_get`<br>POST `create_api_key_api_v1_aigc_agents__agent_id__api_keys_post` | GET —<br>POST AgentApiKeyInput |
| `/api/v1/aigc/connectors/openapi` | GET, POST | GET `list_openapi_connectors_api_v1_aigc_connectors_openapi_get`<br>POST `create_openapi_connector_api_v1_aigc_connectors_openapi_post` | GET —<br>POST OpenApiConnectorInput |
| `/api/v1/aigc/connectors/openapi/{connector_id}` | GET, DELETE | GET `get_openapi_connector_api_v1_aigc_connectors_openapi__connector_id__get`<br>DELETE `delete_openapi_connector_api_v1_aigc_connectors_openapi__connector_id__delete` | GET —<br>DELETE — |
| `/api/v1/aigc/connectors/openapi/{connector_id}/discover` | POST | POST `discover_openapi_connector_api_v1_aigc_connectors_openapi__connector_id__discover_post` | POST — |
| `/api/v1/aigc/connectors/openapi/{connector_id}/operations/{operation_key}` | PUT | PUT `update_openapi_operation_api_v1_aigc_connectors_openapi__connector_id__operations__operation_key__put` | PUT OpenApiOperationUpdate |
| `/api/v1/aigc/connectors/openapi/{connector_id}/test` | POST | POST `test_openapi_connector_api_v1_aigc_connectors_openapi__connector_id__test_post` | POST — |
| `/api/v1/aigc/content-policies` | GET, POST | GET `list_content_policies_api_v1_aigc_content_policies_get`<br>POST `create_content_policy_api_v1_aigc_content_policies_post` | GET —<br>POST ContentPolicyInput |
| `/api/v1/aigc/content-policies/{policy_id}` | PUT | PUT `update_content_policy_api_v1_aigc_content_policies__policy_id__put` | PUT ContentPolicyInput |
| `/api/v1/aigc/content-reviews` | GET | GET `list_content_reviews_api_v1_aigc_content_reviews_get` | GET — |
| `/api/v1/aigc/content-reviews/{check_id}/decision` | POST | POST `decide_content_review_api_v1_aigc_content_reviews__check_id__decision_post` | POST ContentReviewDecisionInput |
| `/api/v1/aigc/cost-alerts` | GET, POST | GET `list_cost_alerts_api_v1_aigc_cost_alerts_get`<br>POST `create_cost_alert_api_v1_aigc_cost_alerts_post` | GET —<br>POST CostAlertInput |
| `/api/v1/aigc/cost-alerts/{alert_id}` | PUT, DELETE | PUT `update_cost_alert_api_v1_aigc_cost_alerts__alert_id__put`<br>DELETE `delete_cost_alert_api_v1_aigc_cost_alerts__alert_id__delete` | PUT CostAlertInput<br>DELETE — |
| `/api/v1/aigc/custom-tools` | GET, POST | GET `list_custom_tools_api_v1_aigc_custom_tools_get`<br>POST `create_custom_tool_api_v1_aigc_custom_tools_post` | GET —<br>POST CustomToolInput |
| `/api/v1/aigc/custom-tools/{tool_id}` | GET, PUT, DELETE | GET `get_custom_tool_api_v1_aigc_custom_tools__tool_id__get`<br>PUT `update_custom_tool_api_v1_aigc_custom_tools__tool_id__put`<br>DELETE `delete_custom_tool_api_v1_aigc_custom_tools__tool_id__delete` | GET —<br>PUT CustomToolInput<br>DELETE — |
| `/api/v1/aigc/docs` | GET, POST | GET `list_docs_api_v1_aigc_docs_get`<br>POST `create_doc_api_v1_aigc_docs_post` | GET —<br>POST DocumentInput |
| `/api/v1/aigc/docs/upload` | POST | POST `upload_doc_api_v1_aigc_docs_upload_post` | POST Body_upload_doc_api_v1_aigc_docs_upload_post |
| `/api/v1/aigc/docs/{doc_id}` | GET, PUT, DELETE | GET `get_doc_api_v1_aigc_docs__doc_id__get`<br>PUT `update_doc_api_v1_aigc_docs__doc_id__put`<br>DELETE `delete_doc_api_v1_aigc_docs__doc_id__delete` | GET —<br>PUT DocumentInput<br>DELETE — |
| `/api/v1/aigc/docs/{doc_id}/reparse` | POST | POST `reparse_doc_api_v1_aigc_docs__doc_id__reparse_post` | POST ReparseInput |
| `/api/v1/aigc/jobs/{job_id}` | GET | GET `get_job_api_v1_aigc_jobs__job_id__get` | GET — |
| `/api/v1/aigc/knowledge/{knowledge_id}/retrieval-config` | GET, PUT | GET `get_retrieval_config_api_v1_aigc_knowledge__knowledge_id__retrieval_config_get`<br>PUT `update_retrieval_config_api_v1_aigc_knowledge__knowledge_id__retrieval_config_put` | GET —<br>PUT RetrievalConfigInput |
| `/api/v1/aigc/knowledges` | GET, POST | GET `list_knowledges_api_v1_aigc_knowledges_get`<br>POST `create_knowledge_api_v1_aigc_knowledges_post` | GET —<br>POST KnowledgeInput |
| `/api/v1/aigc/knowledges/{knowledge_id}` | GET, PUT, DELETE | GET `get_knowledge_api_v1_aigc_knowledges__knowledge_id__get`<br>PUT `update_knowledge_api_v1_aigc_knowledges__knowledge_id__put`<br>DELETE `delete_knowledge_api_v1_aigc_knowledges__knowledge_id__delete` | GET —<br>PUT KnowledgeInput<br>DELETE — |
| `/api/v1/aigc/knowledges/{knowledge_id}/retrieval-config` | GET, PUT | GET `get_retrieval_config_api_v1_aigc_knowledges__knowledge_id__retrieval_config_get`<br>PUT `update_retrieval_config_api_v1_aigc_knowledges__knowledge_id__retrieval_config_put` | GET —<br>PUT RetrievalConfigInput |
| `/api/v1/aigc/mcp` | GET, POST | GET `list_mcp_api_v1_aigc_mcp_get`<br>POST `create_mcp_api_v1_aigc_mcp_post` | GET —<br>POST McpInput |
| `/api/v1/aigc/mcp/{server_id}` | GET, PUT, DELETE | GET `get_mcp_api_v1_aigc_mcp__server_id__get`<br>PUT `update_mcp_api_v1_aigc_mcp__server_id__put`<br>DELETE `delete_mcp_api_v1_aigc_mcp__server_id__delete` | GET —<br>PUT McpInput<br>DELETE — |
| `/api/v1/aigc/memory` | GET | GET `list_memories_api_v1_aigc_memory_get` | GET — |
| `/api/v1/aigc/memory/cleanup-jobs/{job_id}` | GET | GET `get_cleanup_job_api_v1_aigc_memory_cleanup_jobs__job_id__get` | GET — |
| `/api/v1/aigc/memory/clear` | POST | POST `clear_memories_api_v1_aigc_memory_clear_post` | POST — |
| `/api/v1/aigc/memory/settings` | GET, PUT | GET `get_memory_settings_api_v1_aigc_memory_settings_get`<br>PUT `put_memory_settings_api_v1_aigc_memory_settings_put` | GET —<br>PUT MemorySettingInput |
| `/api/v1/aigc/memory/{memory_id}` | GET, PUT, DELETE | GET `get_memory_api_v1_aigc_memory__memory_id__get`<br>PUT `update_memory_api_v1_aigc_memory__memory_id__put`<br>DELETE `delete_memory_api_v1_aigc_memory__memory_id__delete` | GET —<br>PUT MemoryUpdateInput<br>DELETE — |
| `/api/v1/aigc/memory/{memory_id}/confirm` | POST | POST `confirm_memory_api_v1_aigc_memory__memory_id__confirm_post` | POST MemoryConfirmInput |
| `/api/v1/aigc/message-events` | GET | GET `message_events_api_v1_aigc_message_events_get` | GET — |
| `/api/v1/aigc/model-routes` | GET, POST | GET `list_model_routes_api_v1_aigc_model_routes_get`<br>POST `create_model_route_api_v1_aigc_model_routes_post` | GET —<br>POST ModelRouteInput |
| `/api/v1/aigc/model-routes/{route_id}` | PUT | PUT `update_model_route_api_v1_aigc_model_routes__route_id__put` | PUT ModelRouteInput |
| `/api/v1/aigc/models` | GET, POST | GET `list_models_api_v1_aigc_models_get`<br>POST `create_model_api_v1_aigc_models_post` | GET —<br>POST ModelInput |
| `/api/v1/aigc/models/{model_id}` | GET, PUT, DELETE | GET `get_model_api_v1_aigc_models__model_id__get`<br>PUT `update_model_api_v1_aigc_models__model_id__put`<br>DELETE `delete_model_api_v1_aigc_models__model_id__delete` | GET —<br>PUT ModelInput<br>DELETE — |
| `/api/v1/aigc/notifications` | GET | GET `list_notifications_api_v1_aigc_notifications_get` | GET — |
| `/api/v1/aigc/notifications/{notification_id}/read` | POST | POST `read_notification_api_v1_aigc_notifications__notification_id__read_post` | POST — |
| `/api/v1/aigc/oss` | GET | GET `list_files_api_v1_aigc_oss_get` | GET — |
| `/api/v1/aigc/oss/upload` | POST | POST `upload_api_v1_aigc_oss_upload_post` | POST Body_upload_api_v1_aigc_oss_upload_post |
| `/api/v1/aigc/oss/{file_id}` | GET, DELETE | GET `detail_api_v1_aigc_oss__file_id__get`<br>DELETE `remove_api_v1_aigc_oss__file_id__delete` | GET —<br>DELETE — |
| `/api/v1/aigc/oss/{file_id}/content` | GET | GET `content_api_v1_aigc_oss__file_id__content_get` | GET — |
| `/api/v1/aigc/prompts` | GET, POST | GET `list_prompts_api_v1_aigc_prompts_get`<br>POST `create_prompt_api_v1_aigc_prompts_post` | GET —<br>POST PromptInput |
| `/api/v1/aigc/prompts/{prompt_id}` | GET, PUT, DELETE | GET `get_prompt_api_v1_aigc_prompts__prompt_id__get`<br>PUT `update_prompt_api_v1_aigc_prompts__prompt_id__put`<br>DELETE `delete_prompt_api_v1_aigc_prompts__prompt_id__delete` | GET —<br>PUT PromptInput<br>DELETE — |
| `/api/v1/aigc/prompts/{prompt_id}/instantiate` | POST | POST `instantiate_prompt_api_v1_aigc_prompts__prompt_id__instantiate_post` | POST PromptInstantiateInput |
| `/api/v1/aigc/prompts/{prompt_id}/revisions` | GET | GET `list_revisions_api_v1_aigc_prompts__prompt_id__revisions_get` | GET — |
| `/api/v1/aigc/quotas` | GET, POST | GET `list_quotas_api_v1_aigc_quotas_get`<br>POST `create_quota_api_v1_aigc_quotas_post` | GET —<br>POST QuotaInput |
| `/api/v1/aigc/quotas/{quota_id}` | PUT, DELETE | PUT `update_quota_api_v1_aigc_quotas__quota_id__put`<br>DELETE `delete_quota_api_v1_aigc_quotas__quota_id__delete` | PUT QuotaInput<br>DELETE — |
| `/api/v1/aigc/runs/{run_id}` | GET | GET `get_run_api_v1_aigc_runs__run_id__get` | GET — |
| `/api/v1/aigc/runs/{run_id}/cancel` | POST | POST `cancel_run_api_v1_aigc_runs__run_id__cancel_post` | POST — |
| `/api/v1/aigc/runs/{run_id}/events` | GET | GET `list_run_events_api_v1_aigc_runs__run_id__events_get` | GET — |
| `/api/v1/aigc/runs/{run_id}/resume` | POST | POST `resume_run_api_v1_aigc_runs__run_id__resume_post` | POST WorkflowRunResumeInput |
| `/api/v1/aigc/sandbox/execute` | POST | POST `execute_api_v1_aigc_sandbox_execute_post` | POST SandboxExecuteInput |
| `/api/v1/aigc/sandbox/executions/{execution_id}` | GET | GET `execution_detail_api_v1_aigc_sandbox_executions__execution_id__get` | GET — |
| `/api/v1/aigc/security-events` | GET | GET `list_security_events_api_v1_aigc_security_events_get` | GET — |
| `/api/v1/aigc/skills` | GET | GET `list_skills_api_v1_aigc_skills_get` | GET — |
| `/api/v1/aigc/skills/upload/folder` | POST | POST `upload_folder_api_v1_aigc_skills_upload_folder_post` | POST Body_upload_folder_api_v1_aigc_skills_upload_folder_post |
| `/api/v1/aigc/skills/upload/package` | POST | POST `upload_package_api_v1_aigc_skills_upload_package_post` | POST Body_upload_package_api_v1_aigc_skills_upload_package_post |
| `/api/v1/aigc/skills/{skill_id}` | GET, PUT, DELETE | GET `get_skill_api_v1_aigc_skills__skill_id__get`<br>PUT `update_skill_api_v1_aigc_skills__skill_id__put`<br>DELETE `delete_skill_api_v1_aigc_skills__skill_id__delete` | GET —<br>PUT SkillInput<br>DELETE — |
| `/api/v1/aigc/skills/{skill_id}/download` | GET | GET `download_skill_api_v1_aigc_skills__skill_id__download_get` | GET — |
| `/api/v1/aigc/skills/{skill_id}/file` | GET, PUT | GET `read_file_api_v1_aigc_skills__skill_id__file_get`<br>PUT `write_file_api_v1_aigc_skills__skill_id__file_put` | GET —<br>PUT SkillFileInput |
| `/api/v1/aigc/skills/{skill_id}/files` | GET | GET `list_files_api_v1_aigc_skills__skill_id__files_get` | GET — |
| `/api/v1/aigc/skills/{skill_id}/versions` | POST | POST `append_skill_version_api_v1_aigc_skills__skill_id__versions_post` | POST SkillVersionInput |
| `/api/v1/aigc/skills/{skill_id}/versions/{version_no}/actions` | GET | GET `skill_actions_api_v1_aigc_skills__skill_id__versions__version_no__actions_get` | GET — |
| `/api/v1/aigc/usage/quotas` | GET | GET `quota_usage_api_v1_aigc_usage_quotas_get` | GET — |
| `/api/v1/aigc/workflow-templates` | GET, POST | GET `list_workflow_templates_api_v1_aigc_workflow_templates_get`<br>POST `create_workflow_template_api_v1_aigc_workflow_templates_post` | GET —<br>POST WorkflowTemplateInput |
| `/api/v1/aigc/workflow-templates/{template_id}` | GET, PUT, DELETE | GET `get_workflow_template_api_v1_aigc_workflow_templates__template_id__get`<br>PUT `update_workflow_template_api_v1_aigc_workflow_templates__template_id__put`<br>DELETE `delete_workflow_template_api_v1_aigc_workflow_templates__template_id__delete` | GET —<br>PUT WorkflowTemplateInput<br>DELETE — |
| `/api/v1/aigc/workflow-templates/{template_id}/revisions` | GET | GET `list_workflow_template_revisions_api_v1_aigc_workflow_templates__template_id__revisions_get` | GET — |
| `/api/v1/aigc/workflows` | GET, POST | GET `list_workflows_api_v1_aigc_workflows_get`<br>POST `create_workflow_api_v1_aigc_workflows_post` | GET —<br>POST WorkflowInput |
| `/api/v1/aigc/workflows/from-template` | POST | POST `workflow_from_template_api_v1_aigc_workflows_from_template_post` | POST WorkflowFromTemplateInput |
| `/api/v1/aigc/workflows/{workflow_id}` | GET, PUT, DELETE | GET `get_workflow_api_v1_aigc_workflows__workflow_id__get`<br>PUT `update_workflow_api_v1_aigc_workflows__workflow_id__put`<br>DELETE `delete_workflow_api_v1_aigc_workflows__workflow_id__delete` | GET —<br>PUT WorkflowInput<br>DELETE — |
| `/api/v1/aigc/workflows/{workflow_id}/publish` | POST | POST `publish_workflow_api_v1_aigc_workflows__workflow_id__publish_post` | POST WorkflowPublishInput |
| `/api/v1/aigc/workflows/{workflow_id}/revisions` | GET | GET `list_workflow_revisions_api_v1_aigc_workflows__workflow_id__revisions_get` | GET — |
| `/api/v1/aigc/workflows/{workflow_id}/revisions/{revision_id}` | GET | GET `get_workflow_revision_api_v1_aigc_workflows__workflow_id__revisions__revision_id__get` | GET — |
| `/api/v1/aigc/workflows/{workflow_id}/test-runs` | POST | POST `create_test_run_api_v1_aigc_workflows__workflow_id__test_runs_post` | POST WorkflowTestRunInput |
| `/api/v1/aigc/workflows/{workflow_id}/validate` | POST | POST `validate_workflow_api_v1_aigc_workflows__workflow_id__validate_post` | POST WorkflowValidateInput |
| `/api/v1/aigc/workspaces` | GET, POST | GET `list_workspaces_api_v1_aigc_workspaces_get`<br>POST `create_workspace_api_v1_aigc_workspaces_post` | GET —<br>POST WorkspaceInput |
| `/api/v1/aigc/workspaces/{workspace_id}/files` | GET, POST | GET `list_files_api_v1_aigc_workspaces__workspace_id__files_get`<br>POST `add_file_api_v1_aigc_workspaces__workspace_id__files_post` | GET —<br>POST — |
| `/api/v1/aigc/workspaces/{workspace_id}/files/{file_id}` | DELETE | DELETE `delete_file_api_v1_aigc_workspaces__workspace_id__files__file_id__delete` | DELETE — |

### 知识库核心 `/api/v1/core`（9 paths / 11 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/core/data-analysis/catalog` | GET | GET `catalog_api_v1_core_data_analysis_catalog_get` | GET — |
| `/api/v1/core/data-analysis/chat/stream` | POST | POST `chat_stream_api_v1_core_data_analysis_chat_stream_post` | POST AnalysisRequest |
| `/api/v1/core/knowledges/{knowledge_id}/index` | POST | POST `index_knowledge_api_v1_core_knowledges__knowledge_id__index_post` | POST IndexInput |
| `/api/v1/core/knowledges/{knowledge_id}/index-status` | GET | GET `index_status_api_v1_core_knowledges__knowledge_id__index_status_get` | GET — |
| `/api/v1/core/knowledges/{knowledge_id}/parse-preview` | POST | POST `parse_preview_api_v1_core_knowledges__knowledge_id__parse_preview_post` | POST PreviewInput |
| `/api/v1/core/knowledges/{knowledge_id}/segments` | GET, DELETE | GET `list_segments_api_v1_core_knowledges__knowledge_id__segments_get`<br>DELETE `delete_segments_api_v1_core_knowledges__knowledge_id__segments_delete` | GET —<br>DELETE SegmentBatchInput |
| `/api/v1/core/knowledges/{knowledge_id}/segments/{segment_id}` | PUT, DELETE | PUT `update_segment_api_v1_core_knowledges__knowledge_id__segments__segment_id__put`<br>DELETE `delete_segment_api_v1_core_knowledges__knowledge_id__segments__segment_id__delete` | PUT SegmentInput<br>DELETE — |
| `/api/v1/core/knowledges/{knowledge_id}/segments/{segment_id}/enabled` | PUT | PUT `set_segment_enabled_api_v1_core_knowledges__knowledge_id__segments__segment_id__enabled_put` | PUT SegmentEnabledInput |
| `/api/v1/core/knowledges/{knowledge_id}/segments/{segment_id}/reindex` | POST | POST `reindex_segment_api_v1_core_knowledges__knowledge_id__segments__segment_id__reindex_post` | POST — |

### 数据源 `/api/v1/datasources`（12 paths / 18 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/datasources` | GET, POST | GET `list_datasources_api_v1_datasources_get`<br>POST `create_datasource_api_v1_datasources_post` | GET —<br>POST DatasourceInput |
| `/api/v1/datasources/test` | POST | POST `test_connection_api_v1_datasources_test_post` | POST ConnectionInput |
| `/api/v1/datasources/{datasource_id}` | GET, PUT, DELETE | GET `get_datasource_api_v1_datasources__datasource_id__get`<br>PUT `update_datasource_api_v1_datasources__datasource_id__put`<br>DELETE `delete_datasource_api_v1_datasources__datasource_id__delete` | GET —<br>PUT DatasourceInput<br>DELETE — |
| `/api/v1/datasources/{datasource_id}/business-connectors` | GET, POST | GET `list_connectors_api_v1_datasources__datasource_id__business_connectors_get`<br>POST `create_connector_api_v1_datasources__datasource_id__business_connectors_post` | GET —<br>POST ConnectorInput |
| `/api/v1/datasources/{datasource_id}/business-connectors/{connector_id}` | PUT | PUT `update_connector_api_v1_datasources__datasource_id__business_connectors__connector_id__put` | PUT ConnectorInput |
| `/api/v1/datasources/{datasource_id}/business-connectors/{connector_id}/invoke` | POST | POST `invoke_connector_api_v1_datasources__datasource_id__business_connectors__connector_id__invoke_post` | POST ConnectorInvokeInput |
| `/api/v1/datasources/{datasource_id}/introspect` | POST | POST `introspect_datasource_api_v1_datasources__datasource_id__introspect_post` | POST — |
| `/api/v1/datasources/{datasource_id}/query/prepare` | POST | POST `prepare_query_api_v1_datasources__datasource_id__query_prepare_post` | POST QueryPrepareInput |
| `/api/v1/datasources/{datasource_id}/semantic-models` | GET, POST | GET `list_semantic_models_api_v1_datasources__datasource_id__semantic_models_get`<br>POST `create_semantic_model_api_v1_datasources__datasource_id__semantic_models_post` | GET —<br>POST SemanticModelInput |
| `/api/v1/datasources/{datasource_id}/semantic-models/{model_id}` | PUT | PUT `add_semantic_revision_api_v1_datasources__datasource_id__semantic_models__model_id__put` | PUT SemanticModelInput |
| `/api/v1/datasources/{datasource_id}/semantic-models/{model_id}/validate` | POST | POST `validate_semantic_model_api_v1_datasources__datasource_id__semantic_models__model_id__validate_post` | POST SemanticValidateInput |
| `/api/v1/datasources/{datasource_id}/structure` | GET, PUT | GET `get_structure_api_v1_datasources__datasource_id__structure_get`<br>PUT `save_structure_api_v1_datasources__datasource_id__structure_put` | GET —<br>PUT StructureInput |

### 查询审核 `/api/v1/query-reviews`（5 paths / 5 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/query-reviews` | GET | GET `list_reviews_api_v1_query_reviews_get` | GET — |
| `/api/v1/query-reviews/{review_id}` | GET | GET `get_review_api_v1_query_reviews__review_id__get` | GET — |
| `/api/v1/query-reviews/{review_id}/approve` | POST | POST `approve_review_api_v1_query_reviews__review_id__approve_post` | POST QueryApproveInput |
| `/api/v1/query-reviews/{review_id}/execute` | POST | POST `execute_review_api_v1_query_reviews__review_id__execute_post` | POST QueryExecuteInput |
| `/api/v1/query-reviews/{review_id}/reject` | POST | POST `reject_review_api_v1_query_reviews__review_id__reject_post` | POST QueryRejectInput |

### 部门 `/api/v1/departments`（3 paths / 6 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/departments` | GET, POST | GET `list_departments_api_v1_departments_get`<br>POST `create_department_api_v1_departments_post` | GET —<br>POST DepartmentInput |
| `/api/v1/departments/tree` | GET | GET `department_tree_api_v1_departments_tree_get` | GET — |
| `/api/v1/departments/{department_id}` | GET, PUT, DELETE | GET `get_department_api_v1_departments__department_id__get`<br>PUT `update_department_api_v1_departments__department_id__put`<br>DELETE `delete_department_api_v1_departments__department_id__delete` | GET —<br>PUT DepartmentInput<br>DELETE — |

### 图像 `/api/v1/image`（2 paths / 2 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/image/generate` | POST | POST `image_generate_api_v1_image_generate_post` | POST ImageGenerateInput |
| `/api/v1/image/recognition` | POST | POST `image_recognition_api_v1_image_recognition_post` | POST ImageRecognitionInput |

### 视频 `/api/v1/video`（1 paths / 1 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/video/generate` | POST | POST `video_generate_api_v1_video_generate_post` | POST VideoGenerateInput |

### 媒体 `/api/v1/media`（1 paths / 1 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/media/tasks/{task_id}` | GET | GET `media_task_api_v1_media_tasks__task_id__get` | GET — |

### 市场 `/api/v1/market`（2 paths / 2 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/market/agents` | GET | GET `market_agents_api_v1_market_agents_get` | GET — |
| `/api/v1/market/agents/{agent_id}/stats` | GET | GET `agent_stats_api_v1_market_agents__agent_id__stats_get` | GET — |

### 探索 `/api/v1/explore`（1 paths / 1 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/explore/overview` | GET | GET `explore_api_v1_explore_overview_get` | GET — |

### 监控 `/api/v1/monitor`（1 paths / 1 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/api/v1/monitor/model-calls/overview` | GET | GET `model_call_overview_api_v1_monitor_model_calls_overview_get` | GET — |

### 健康检查 `/health`（2 paths / 2 operations）

| Path | Methods | operationId | Request body |
| --- | --- | --- | --- |
| `/health/live` | GET | GET `live_health_live_get` | GET — |
| `/health/ready` | GET | GET `ready_health_ready_get` | GET — |

## 4. 关键请求模型

> 仅列核心模型；`必填` 列为“是”即该字段在 OpenAPI `required` 中。完整 81 个组件见 `components.schemas`。
> 命名差异是真实契约：平台接口用 camelCase（如 `agentId`、`maxOutputTokens`），
> `/v1` 兼容接口用 snake_case（如 `max_tokens`、`stream_options`）。

#### `LoginInput`

| 字段 | 类型/约束 | 必填 |
| --- | --- | --- |
| `username` | `string（len>=1，len<=100）` | 是 |
| `password` | `string（format=password，len>=1，len<=1024）` | 是 |

#### `ChatCompletionInput`

| 字段 | 类型/约束 | 必填 |
| --- | --- | --- |
| `agentId` | `string` | 是 |
| `conversationId` | `string 或 null` | 否 |
| `revisionId` | `string 或 null` | 否 |
| `stream` | `boolean（default=true）` | 否 |
| `messages` | `array<ChatMessageInput>` | 否 |
| `attachments` | `array<object（自由键值）>` | 否 |
| `model` | `string 或 null` | 否 |
| `temperature` | `number 或 null` | 否 |
| `topP` | `number 或 null` | 否 |
| `maxOutputTokens` | `integer 或 null` | 否 |

#### `ChatMessageInput`

| 字段 | 类型/约束 | 必填 |
| --- | --- | --- |
| `role` | `string（default="user"）` | 否 |
| `content` | `string（default=""）` | 否 |

#### `ChatCompletionRequest`

| 字段 | 类型/约束 | 必填 |
| --- | --- | --- |
| `model` | `string` | 是 |
| `messages` | `array<ChatMessage>` | 是 |
| `stream` | `boolean（default=false）` | 否 |
| `stream_options` | `StreamOptions 或 null` | 否 |
| `temperature` | `number 或 null` | 否 |
| `top_p` | `number 或 null` | 否 |
| `max_tokens` | `integer 或 null` | 否 |
| `max_completion_tokens` | `integer 或 null` | 否 |
| `user` | `string 或 null` | 否 |
| `conversation_id` | `string 或 null` | 否 |

#### `ChatMessage`

| 字段 | 类型/约束 | 必填 |
| --- | --- | --- |
| `role` | `string` | 是 |
| `content` | `string` | 是 |

#### `AgentInput`

| 字段 | 类型/约束 | 必填 |
| --- | --- | --- |
| `agentName` | `string（len>=1，len<=255） 或 null` | 否 |
| `description` | `string（len<=500） 或 null` | 否 |
| `avatar` | `string（len<=500） 或 null` | 否 |
| `status` | `string（len<=20） 或 null` | 否 |
| `visibility` | `string（len<=20） 或 null` | 否 |
| `appType` | `string（len<=20） 或 null` | 否 |
| `workflowRevisionId` | `string（len<=50） 或 null` | 否 |
| `templateRevisionId` | `string（len<=50） 或 null` | 否 |
| `systemPrompt` | `string 或 null` | 否 |
| `reasoningModelId` | `string（len<=50） 或 null` | 否 |
| `knowledgeIds` | `string 或 array<string> 或 null` | 否 |
| `skillIds` | `string 或 array<string> 或 null` | 否 |
| `mcpIds` | `string 或 array<string> 或 null` | 否 |
| `modelConfigJson` | `string 或 object（自由键值） 或 null` | 否 |
| `welcomeMessage` | `string 或 null` | 否 |
| `defaultSuggestions` | `string 或 null` | 否 |
| `enableAutoSuggestion` | `boolean 或 null` | 否 |
| `tags` | `string 或 null` | 否 |
| `metaJson` | `string 或 object（自由键值） 或 null` | 否 |

#### `AgentApiKeyInput`

| 字段 | 类型/约束 | 必填 |
| --- | --- | --- |
| `name` | `string 或 null` | 否 |
| `remark` | `string 或 null` | 否 |

#### `KnowledgeInput`

| 字段 | 类型/约束 | 必填 |
| --- | --- | --- |
| `name` | `string（len>=1，len<=200） 或 null` | 否 |
| `description` | `string 或 null` | 否 |
| `coverUrl` | `string（len<=500） 或 null` | 否 |
| `tags` | `string 或 null` | 否 |
| `vectorStoreId` | `string（len<=50） 或 null` | 否 |
| `vectorModelId` | `string（len<=50） 或 null` | 否 |
| `maxResults` | `integer（min=1.0，max=50.0） 或 null` | 否 |
| `minScore` | `number（min=0.0，max=1.0） 或 null` | 否 |
| `visibility` | `string（len<=20） 或 null` | 否 |
| `status` | `integer 或 null` | 否 |

#### `AnalysisRequest`

| 字段 | 类型/约束 | 必填 |
| --- | --- | --- |
| `conversationId` | `string 或 null` | 否 |
| `datasourceId` | `string（default=""）` | 否 |
| `modelId` | `string 或 null` | 否 |
| `question` | `string（default=""）` | 否 |
| `tableNames` | `array<string>` | 否 |
| `semanticModelId` | `string 或 null` | 否 |
| `reviewRequired` | `boolean（default=false）` | 否 |

#### `ImageGenerateInput`

| 字段 | 类型/约束 | 必填 |
| --- | --- | --- |
| `modelId` | `string（len<=200） 或 null` | 否 |
| `prompt` | `string（len>=1，len<=8000）` | 是 |
| `size` | `string（len<=32） 或 null` | 否 |
| `negativePrompt` | `string（len<=8000） 或 null` | 否 |

**补充约束（来自代码，非 OpenAPI）：**

- `/v1/chat/completions` 的 `max_tokens` 与 `max_completion_tokens` **不能同时指定**，否则 400
  （`backend/app/api/openai.py:64-68`）。
- `/api/v1/auth/login` 的代码还接受可选 `organization_slug`（≤80），用于把登录限定到某组织；
  OpenAPI 的 `LoginInput` 未包含该字段，属于规范滞后。以代码行为为准。
- `ChatCompletionInput.stream` 默认 `true`；`ChatCompletionRequest.stream` 默认 `false`。
- `ChatMessageInput` 的 `role` 默认 `user`、`content` 默认空串。

## 5. 错误码

- 错误码是**开放集合**：代码中字面量 `PlatformError` 码共 **323 个**、raise 点约 **801 处**
  （对 `backend/app` 的静态统计，含各模块语义码）。本文档不声称穷举；权威来源是 raise 站点。
- 结构规则见 §1.1：`AUTH_*` 默认 401，其余默认 400，raise 处可覆盖为 423/429/502 等。
- 已验证的代表性错误码：

| 错误码 | HTTP | 触发场景 | 代码来源 |
| --- | --- | --- | --- |
| `AUTH_401` | 401 | 外部 API Key 无效 / 所属账号停用 | `app/agents/api_keys.py:270-284` |
| `AUTH_403` | 403 | 缺少 `agent:run:<agent_id>` 授权 | `app/agents/api_keys.py:55` |
| `AUTH_1001` | 401 | 用户名或密码错误 | `app/auth/service.py:184-187,198-206` |
| `AUTH_1002` | 423 | 账户锁定 | `app/auth/service.py:195-196` |
| `AUTH_ORG_REQUIRED` | 409 | 用户名在多个组织存在 | `app/auth/service.py:175-181` |
| `AUTH_RATE_LIMITED` | 429 | 登录尝试过频 | `app/auth/router.py:108-114` |
| `RUN_FAILED` | 502 | 运行未完成且无更具体错误码（兜底） | `app/api/openai.py:187-190` |
| `KNOWLEDGE_VECTOR_BACKEND_UNSUPPORTED` | 400 | 向量后端未知 | `app/knowledge/vectorstore.py:27-31` |
| `COMMON_400` | 400 | 请求校验失败（平台路径） | `app/api/errors.py:144-150` |
| `COMMON_500` | 500 | 未捕获异常（不泄露内部信息） | `app/api/errors.py:62-64` |

`/v1` 的 `type` 映射（`app/api/errors.py:70-78`）：

| HTTP | `error.type` |
| --- | --- |
| 400 | `invalid_request_error` |
| 401 | `authentication_error` |
| 403 | `permission_error` |
| 404 | `invalid_request_error` |
| 409 | `invalid_request_error` |
| 422 | `invalid_request_error` |
| 429 | `rate_limit_error` |
| 其他 | `api_error` |

`error.param` 恒为 `null`（当前处理器不填）；`error.code` 为对应 `PlatformError.code`，否则 `null`。

## 6. SSE 事件流

来源：`docs/contracts/sse-events.md` 与真实代码 `backend/app/api/sse.py`、`backend/app/api/openai.py`。

### 6.1 线格式

- `Content-Type: text/event-stream`；帧以空行（`\n\n`）分隔，每个事件是一个完整 JSON，
  放在单条 `data:` 行内。
- 不使用 SSE 命名 `event:` 行；客户端按 `data:` 读取并整帧 `JSON.parse`。
- 心跳：`: ping\n\n`（平台 SSE 默认 15 秒）。
- 结束：`data: [DONE]\n\n`。
- `/v1` 流式响应额外设置 `Cache-Control: no-cache` 与 `X-Accel-Buffering: no`
  （`backend/app/api/openai.py:180-184`）。

### 6.2 `/v1/chat/completions`（OpenAI 兼容面）

`stream: true` 时，每个 chunk 为：

```json
{"id": "chatcmpl-<run_id>", "object": "chat.completion.chunk", "created": 1730000000,
 "model": "<model>", "choices": [{"index": 0, "delta": {}, "finish_reason": null}]}
```

序列：`delta.role="assistant"` → `delta.content` 增量 → 带 `finish_reason` 的空 delta →
（可选）usage chunk → `data: [DONE]`。`stream_options.include_usage=true` 时，最后追加一个
`choices: []` 且含 `usage` 的 chunk。该表面**丢弃**内部 tool/rag 等自定义事件
（`backend/app/api/openai.py:103-134`）。

非流式返回 `object="chat.completion"`，含 `choices[0].message` 与 `usage`
（`_completion`，`backend/app/api/openai.py:136-149`）。

### 6.3 平台 SSE（`/api/v1/...`）

平台自定义运行事件统一嵌套在 OpenAI chunk 的 `choices[0].delta.event`：

| 内部事件 type | `choices[0].delta` 形状 | 说明 |
| --- | --- | --- |
| `message.start` | `{"role": "assistant"}` | 助手回合开始 |
| `message.delta` | `{"content": "<text>"}` | 增量正文 |
| `message.stop` | `{}`，`finish_reason` 置为 `payload.finish_reason or "stop"` | 回合结束 |
| `tool.*` | `{"event": {"name": "<type>", "type": "tool", ...payload}}` | 工具生命周期 |
| `rag.*` | `{"event": {"name": "<type>", "type": "rag", ...payload}}` | 检索增强 |
| `error` / `timeout` | `{"event": {"name": "<type>", "type": "error", ...payload}}` | 失败语义 |
| `message.completed` | `{"event": {"name": "message.completed", ...payload}}` | 完成汇总 |

流内错误以 `error`/`timeout` 事件下发，随后仍以 `[DONE]` 收尾；若错误发生在流建立之前，
则返回普通 JSON 错误信封（平台路径）或 OpenAI 错误对象（`/v1`）。

## 7. 与 OpenAPI 的差异与已知边界

- `components.securitySchemes` 为 `{}`，全局 `security` 与 `servers` 均未声明；鉴权行为只能从代码获得（§2）。
- 所有 2xx 响应未建模；只有 422 引用 `HTTPValidationError`，而运行时 422 实际被改写为 400（§1.1）。
- `LoginInput` 规范缺 `organization_slug`，代码接受（§4）。
- 147 paths / 226 operations 已全量列出；OperationId 为生成值，不作长期稳定承诺。
- 本文档不承诺任何未在 OpenAPI 或代码中出现的响应字段、限流数值或计费口径。
