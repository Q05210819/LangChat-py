# 前端变更记录

更新时间：2026-12-01

`frontend/` 是固定上游提交 `2a6285a6b8c51d51cdc599771bb667a30bc03f5c` 的完整 `langchat-ui` workspace 副本。已落地的最小变更：

- T6 知识库可见性：`src/api/aigc/knowledge.ts` 的 `AigcKnowledge` 增加 `visibility` 字段；`src/views/knowledges/edit.vue` 增加可见范围 Select（PRIVATE/ORG，默认 PRIVATE）；`src/locales/langs/{zh-CN,en-US}/knowledge.json` 增加对应文案。原因是后端把 PRIVATE/ORG 作为知识库访问策略的唯一来源，前端创建/编辑时必须能表达该字段。
- T11 API Key 复制：`src/api/aigc/agent-api-key.ts` 新增 `getAgentApiKeySecretApi`（`GET /v1/aigc/agents/api-keys/{id}/secret`）；`src/views/agents/components/agent-api-key-panel.vue` 的复制按钮改为按需读取明文，`maskKey` 对列表已返回的脱敏值不再二次打码。原因是列表不得返回明文密钥，复制动作必须单独授权读取。

后续允许的最小变更：

- Agent/知识库私有与组织共享控件：对应 T4/T6，原因是一期资源可见性规则需要前端表达。
- 必要的 Python 接口路径或运行地址兼容修正：仅在真实契约验证发现时记录具体文件和原因。

本文件不把尚未实现的前端改动标记为完成。
