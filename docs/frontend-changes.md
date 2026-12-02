# 前端变更记录

更新时间：2026-12-02

`frontend/` 是固定上游提交 `2a6285a6b8c51d51cdc599771bb667a30bc03f5c` 的完整 `langchat-ui` workspace 副本。已落地的最小变更：

- T6 知识库可见性：`src/api/aigc/knowledge.ts` 的 `AigcKnowledge` 增加 `visibility` 字段；`src/views/knowledges/edit.vue` 增加可见范围 Select（PRIVATE/ORG，默认 PRIVATE）；`src/locales/langs/{zh-CN,en-US}/knowledge.json` 增加对应文案。原因是后端把 PRIVATE/ORG 作为知识库访问策略的唯一来源，前端创建/编辑时必须能表达该字段。
- T11 API Key 复制：`src/api/aigc/agent-api-key.ts` 新增 `getAgentApiKeySecretApi`（`GET /v1/aigc/agents/api-keys/{id}/secret`）；`src/views/agents/components/agent-api-key-panel.vue` 的复制按钮改为按需读取明文，`maskKey` 对列表已返回的脱敏值不再二次打码。原因是列表不得返回明文密钥，复制动作必须单独授权读取。

后续允许的最小变更：

- Agent/知识库私有与组织共享控件：对应 T4/T6，原因是一期资源可见性规则需要前端表达。
- 必要的 Python 接口路径或运行地址兼容修正：仅在真实契约验证发现时记录具体文件和原因。

## T13 / M7 与 T14 / M8 状态

- T13（Milvus/S3/Docling/旧 Office/额外数据库驱动）只改后端与部署文档，未新增前端改动；现有页面通过原有接口消费，无需字段调整。
- T14 新增 `frontend/playwright.config.ts`、`frontend/tests/e2e/auth.setup.ts`、`frontend/tests/e2e/phase1.spec.ts`（计划内最小测试文件，不改业务页面）。2026-12-02 在真实 Next/后端链路上执行：Vite dev（5888）+ Docker PostgreSQL/Redis/API/Nginx + 受控 OpenAI 兼容上游（非真实模型供应商），`pnpm exec playwright test` 结果 **11 passed（43.9 s）**，含登录滑块与管理员态 setup。
- E2E 覆盖：真实登录表单与管理员菜单/概览；角色管理四个内置角色；Agent 列表、构建页调试会话得到受控上游固定回复；Agent API 接入 Tab 展示密钥；知识库文档列表、分段预览与重新向量化；文件夹上传技能；MCP 列表；智能问数选表并返回 `Agent 总数/total`；应用市场会话语聊；模型监控显示调用记录。
- 未覆盖：普通用户/运维/分析师角色的逐页权限回归（仅角色列表展示）、MCP 实际握手与调用、S3/Docling/Milvus 后端下的页面、取消/失败重试的 UI 提示、移动端布局。E2E 使用受控上游，不代表真实模型供应商的时延与内容质量。
- 运行中 Vite 对某个未注册路由打印过一次 `[Unhandled rejection] Unknown Error: Not Found`，不影响 11 项断言；未定位到具体页面，记录为已知噪声。
- 2026-12-02 已运行 `pnpm --filter @vben/web-naive typecheck` 与 `pnpm --filter @vben/web-naive build`，均通过（build 产物在 `apps/langchat/dist`，未纳入版本控制）。

本文件不把尚未实现的前端改动标记为完成。
