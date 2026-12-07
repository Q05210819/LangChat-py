# 前端静态资源部署（预构建 dist）

`compose.yaml` 的 `nginx` 服务把**在宿主机构建好的**前端产物以只读方式挂载到容器的
`/usr/share/nginx/html`，由 `deploy/nginx.conf` 直接提供静态文件并把未知路径回退到
`index.html`（SPA）。前端**不在 Docker 内构建**——构建是部署的前置步骤。

## 前置条件

- Docker Desktop / Docker Engine 与 Compose v2。
- 宿主机可用的 Node.js 与 pnpm（用于构建 `frontend/`）。

## 构建与启动

```bash
# 1) 在宿主机构建前端 dist（产物位于 frontend/apps/langchat/dist）
cd frontend && pnpm install --frozen-lockfile && pnpm --filter @vben/web-naive build

# 2) 回到仓库根目录，构建并启动整套服务
cd .. && docker compose up -d --build
```

- UI：`http://localhost:<LANGCHAT_HTTP_PORT>`（默认 `8080`）。
- `/api/`、`/health/` 路由保持不变，仍反代到 `api:8000`。
- 前端为 hash 路由、`VITE_BASE=/`、API base `/api`，与后端同源。

## 挂载与回退行为

- `compose.yaml`（`nginx` 服务）：
  - `./deploy/nginx.conf:/etc/nginx/nginx.conf:ro`
  - `./frontend/apps/langchat/dist:/usr/share/nginx/html:ro`
- `deploy/nginx.conf`：`root /usr/share/nginx/html; index index.html;`，
  `location / { try_files $uri /index.html =404; }`（文件存在则直出，否则回退
  `index.html`，两者都不存在时返回普通 404）。
- **`dist` 缺失或为空时**：nginx 仍正常启动，`/` 返回普通 404（不会崩溃或重启循环）。
  因此务必“先构建、后 `compose up`”。

## 校验

```bash
docker compose config -q        # 配置合法则无输出
curl -sS -o /dev/null -w '%{http_code}\n' http://localhost:<LANGCHAT_HTTP_PORT>/   # 200
```
