# 发给 Claude Code 的启动提示词

将设计包解压到目标项目根目录后，复制下方整个代码块。当前工作区已有文档时直接使用即可，不必复制聊天记录。

```text
请按本目录的设计包实施 LangNexa Python 后端复刻的一期功能。

先完整阅读 CLAUDE-HANDOFF.md，再按其中顺序阅读正式设计、决策记录、前端契约、硬件预算、扩展边界与 docs/07-claude-execution-plan.md。将它们作为本次实施的需求和验收依据。Q1–Q13 已明确，不再重新询问框架、数据库、阶段范围、云端优先或资源共享选择。遇到不影响需求的工程细节，使用最简单可维护的实现并记录理由。

参考上游 LangChat 的固定提交 2a6285a6b8c51d51cdc599771bb667a30bc03f5c。若 reference/langchat 缺失，按交接文档获取；已有目录先核验，不覆盖已有修改。前端从其 langchat-ui 完整复制为 frontend，保留 Vue/Vben/Naive UI 设计、workspace 和许可证。后端在 backend 实现。不要在参考目录开发，不要重写前端。

后端采用 Python 3.12 + FastAPI + Pydantic 2 + SQLAlchemy 2/Alembic + LangGraph，PostgreSQL/pgvector，Celery/Redis。默认本地文件卷、云端或远程聊天与 embedding；Ollama、S3、Milvus、Docling、远端 Docker MCP 按配置接入，不默认启动所有重组件、不自动下载模型。

一期交付多模型、标准 Agent、平台 SSE、Chat Completions 核心接口、文档/RAG、Skills/MCP/工具、自然语言 SQL/图表、用户/角色/RBAC、现有市场和基础监控。图二的工作流/Agentic/多 Agent、长期记忆、工作空间/产物、多媒体、A2A 和高级治理只保留设计中明确的扩展边界，不预先实现整套二期框架。

关键要求：
1. 严格兼容原平台路径、envelope、camelCase、字符串 ID、毫秒时间、raw session token 和 SSE；补齐缺失的会话 POST/PUT/DELETE。平台和外部 API 分别适配，不直接暴露 LangGraph 事件。
2. 会话私人，Agent/KB 默认私人、显式组织共享；共享 Agent 只能绑定同范围共享 KB。发布、修改、每次运行/检索/引用前均检查当前权限，撤销共享后不得继续读取。
3. 外部 API Key 默认无状态，处理完整 messages，以 run_id 记录用量，不能共用固定会话。密钥和基础凭据不进入普通列表/日志。
4. 文档任务可恢复、索引按代次和 content_revision 幂等，旧 worker 不能覆盖新代次；分段改后不能混用旧向量。
5. Skill 读取文档，不执行上传脚本；MCP 只用受信任配置。SQL 用 AST、允许表、数据库只读账号、超时与行数上限共同限制，图表不执行模型生成 JS。
6. 根据本机预算采用 1 API worker、1 文档并发，平台和外部 API 共用全局额度；容量必须实测，不能把设计目标写成结果。

按 M0–M8/T1–T14 顺序推进，每一步打通真实页面与后端。为跨用户权限、中文分片、取消/释放、任务中断和 SQL 边界等写有意义的测试；不用空接口、固定 mock 页面或跳过的测试冒充功能完成。低风险配置/复制以实际构建检查验证。

从 T1/M0 开始工作。维护 docs/implementation-progress.md，逐项记录已实现、已自动验证、真实服务待联调及下一步。每任务完成后运行相关检查，保留可审阅的本地提交，不推送或部署到外部服务器。跨上下文从进度表继续，避免重复搭建。

缺真实供应商密钥或外部数据库时，使用受控测试上游完成自动验证，并继续其他可推进任务；只在需要真实凭据时向我索取，凭据走环境配置，不写进仓库。交付时提供连接验证矩阵、前端最小变更清单、实测容量、备份恢复与部署文档，清楚区分“代码实现”“自动验证”“真实联调”，不要提前宣称整个一期已验收。
```
