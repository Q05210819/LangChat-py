# 管理员指南（二期）

## 1. 定位

面向 **ADMIN / OPS**：管理用户与部门、角色与数据范围、模型能力、成本告警、内容审核与安全事件。本文路径均为**当前已交付前端**的真实路由（来源：`backend/app/auth/seed.py` 菜单表、`frontend/apps/langnexa/src/router/routes/static/index.ts`），不使用臆造页面。

## 2. 前置 / 权限

- 已用管理员账号登录：`/login`（`POST /api/v1/auth/login`）。
- 角色：`role_admin`（超级管理员，全部权限）或 `role_ops`（运维管理员：模型/向量/技能/MCP/数据源/监控/治理）。
- 内置角色 `role_admin` **不可编辑/删除**；普通用户/运维/分析师角色可查看但受内置约束。
- 浏览器打开 `http://<host>:<port>/`；默认 compose 经 Nginx 暴露（`LANGNEXA_HTTP_PORT`，默认 8080）。

## 3. 分步操作清单

### 3.1 用户与部门

1. 进入 **系统管理 → 组织架构**：`/permissions/departments`。
2. 新建部门（`POST /api/v1/departments`），维护父子层级（`GET /api/v1/departments/tree`）。
3. 进入 **系统管理 → 用户管理**：`/permissions/users`；新建/编辑用户，分配部门（`PUT /api/v1/auth/users/{user_id}/departments`）。
4. 分配角色：**系统管理 → 角色管理** `/permissions/roles`，或用户角色关联（`POST /api/v1/auth/user-roles`）。

### 3.2 角色与数据范围

1. `/permissions/roles` 查看四个内置角色：超级管理员 / 普通用户 / 运维管理员 / 数据分析师。
2. 配置角色可见菜单：`POST /api/v1/auth/role-menus`。
3. 配置数据范围（org / department / self）：`PUT /api/v1/auth/roles/{role_id}/data-scopes`。
4. 菜单本身在 `/permissions/menus` 查看树（`GET /api/v1/auth/menus/tree`）。

### 3.3 模型能力

1. **模型与能力 → 模型管理**：`/models`；新增模型（`POST /api/v1/aigc/models`），选择供应商与能力（文本/embedding）。
2. 供应商 Key 缺失时，模型不可用于真实调用；错误会显式返回（`MODEL_AUTH_FAILED` 等），不会伪造成功。
3. **向量存储** `/vector-stores`；**数据源** `/datasources`（`/datasources/:id/detail` 查看详情）。
4. **模型监控** `/model-monitor`：`GET /api/v1/monitor/model-calls/overview` 查看调用量/延迟/成本。

### 3.4 成本告警

1. **治理中心 → 成本告警**：`/governance/cost-alerts`。
2. 新增/编辑告警（`POST/PUT /api/v1/aigc/cost-alerts`）；设置额度与通知（当前通知仅站内 inbox，见未决项 U3）。
3. 配额：`GET/POST /api/v1/aigc/quotas`、`GET /api/v1/aigc/usage/quotas`。

### 3.5 内容审核与安全事件

1. **治理中心 → 内容审核**：`/governance/content-reviews`；查看待审 `GET /api/v1/aigc/content-reviews`，决策 `POST /api/v1/aigc/content-reviews/{check_id}/decision`。
2. 外部审核 `LANGNEXA_CONTENT_MODERATION_URL` 为空时 **fail-closed**：需要外部审核的请求被拒绝；本地硬规则始终强制。
3. **治理中心 → 安全事件**：`/governance/security-events`（`GET /api/v1/aigc/security-events`），事件只增，保留 365 天。

## 4. 演示脚本（可复演）

以下为 curl 序列，`<TOKEN>` 为登录返回的 `tokenValue`，不含真实凭据。

```bash
BASE=http://127.0.0.1:8080

# 登录
curl -s -X POST "$BASE/api/v1/auth/login" \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"<ADMIN_PASSWORD>"}'

# 我的信息 / 菜单 / 路由
curl -s "$BASE/api/v1/auth/me" -H "Authorization: <TOKEN>"
curl -s "$BASE/api/v1/auth/access-routes" -H "Authorization: <TOKEN>"
curl -s "$BASE/api/v1/auth/menus/tree" -H "Authorization: <TOKEN>"

# 部门树 / 用户
curl -s "$BASE/api/v1/departments/tree" -H "Authorization: <TOKEN>"
curl -s "$BASE/api/v1/auth/users?page=1&pageSize=20" -H "Authorization: <TOKEN>"

# 模型与监控
curl -s "$BASE/api/v1/aigc/models" -H "Authorization: <TOKEN>"
curl -s "$BASE/api/v1/monitor/model-calls/overview" -H "Authorization: <TOKEN>"

# 治理：成本告警 / 内容审核 / 安全事件
curl -s "$BASE/api/v1/aigc/cost-alerts" -H "Authorization: <TOKEN>"
curl -s "$BASE/api/v1/aigc/content-reviews" -H "Authorization: <TOKEN>"
curl -s "$BASE/api/v1/aigc/security-events" -H "Authorization: <TOKEN>"
```

## 5. 验收检查表

| # | 检查项 | 预期 | 通过判据 | 结果 |
| --- | --- | --- | --- | --- |
| A1 | 管理员登录 | 200，返回 token | 能进入 `/explore` | ☐ |
| A2 | 组织架构页 | `/permissions/departments` 可打开，树正常 | 增删改部门生效 | ☐ |
| A3 | 用户管理 | `/permissions/users` 列表与部门分配可用 | 用户归属部门正确 | ☐ |
| A4 | 角色/数据范围 | `/permissions/roles` 展示 4 内置角色 | 数据范围读取/保存成功 | ☐ |
| A5 | 模型管理 | `/models` 列表可增删改 | 未知供应商显式报错 | ☐ |
| A6 | 模型监控 | `/model-monitor` 有调用记录 | 数值非伪造 | ☐ |
| A7 | 成本告警 | `/governance/cost-alerts` 可增删改 | 告警规则保存 | ☐ |
| A8 | 内容审核 | `/governance/content-reviews` 可决策 | 决策落库 | ☐ |
| A9 | 安全事件 | `/governance/security-events` 只读列表 | 事件不可篡改 | ☐ |
| A10 | 权限隔离 | 普通用户不可见治理/系统管理菜单 | 越权返回拒绝 | ☐ |

> 二期真实外部服务（模型/OCR/MinerU/信创库/IdP/媒体）本机未配置，相关验证为 SKIP，见 `docs/integration-matrix.md`。