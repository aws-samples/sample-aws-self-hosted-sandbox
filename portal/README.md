# Sandbox Portal

自托管 Firecracker microVM 沙盒平台的 **Demo Dashboard**(E2B / Fly.io 观感)。
**纯本地展示工具** —— 只在本机跑,不上公网、不部署到 EKS。

详细需求见 [`REQUIREMENTS.md`](./REQUIREMENTS.md)。

## 功能

- **Dashboard**:全租户沙盒总览、汇总卡片(各 state 计数 / 活节点 / 集群空闲内存 / 暖池水位)、节点水位、事件时间线。
- **沙盒详情**:完整 record + 性能指标(resume / snapshot 耗时与大小)+ 时间线 + 一键 Suspend/Resume/Exec/Destroy。
- **API Playground**:选操作 → 填参数 → 发起,实时展示 response 与**耗时(ms)**。

## 本地运行

前置:Node.js 20.9+；已能 `kubectl` 访问部署了 `sandbox-control-plane` 的集群,并拿到
admin(`default`)API Key。

```bash
# 1. 把真实控制面通到本机(单独开一个终端保持运行)
kubectl port-forward -n sandbox-system svc/sandbox-control-plane 18000:80

# 2. 配置
cd portal
cp .env.example .env.local
#   编辑 .env.local:
#     SANDBOX_API_URL=http://localhost:18000
#     SANDBOX_API_KEY=<你的 default key>
#     PORTAL_ACCESS_TOKEN=<随机串,>=16 字符,如 `openssl rand -hex 24`>   # 必填,未设置时 Portal 拒绝一切请求

# 3. 启动
npm install
npm run dev            # → http://127.0.0.1:3000(仅绑回环)
# 浏览器:打开 http://127.0.0.1:3000(注意不是 localhost),在登录表单输入 PORTAL_ACCESS_TOKEN
# 脚本:curl -H "x-portal-token: $PORTAL_ACCESS_TOKEN" http://127.0.0.1:3000/api/sandboxes
```

> 安全:BFF 持有 admin Key,因此 `dev`/`start` 只绑 127.0.0.1,且页面与 `/api/*` 都要求 `PORTAL_ACCESS_TOKEN`
> (页面与 `/login` 由 `proxy.ts` 把关,`/api/*` 由各 Route Handler 的 `guarded()` 把关;fail-closed;token 不进 URL,浏览器用 POST /login 换 HttpOnly 会话 cookie)。
> Portal 只接受 `Host: 127.0.0.1` / `[::1]`(`PORTAL_ALLOWED_HOSTS` 可追加,**不要加 `localhost`**):cookie 不按端口隔离,
> 而沙盒预览走 `localhost:18000`,用不同主机名可使预览页/租户代码拿不到 Portal 的 cookie;
> cookie 另要求同源上下文(`Sec-Fetch-Site`/`Origin`),脚本用 `x-portal-token` 头。控制面目前没有 scoped/只读 Key,`/admin/*` 聚合视图需要 admin Key;
> 后续若控制面支持只读 Key,Portal 的 `SANDBOX_API_KEY` 应改用它。

> Bearer Token 只留在本机 Node(BFF)进程,浏览器永不接触。控制面未起时页面显示友好错误提示。
>
> `/api/*` 在鉴权之外还有 CSRF / DNS rebinding 防护(`guarded()` → `lib/requestGuard.ts`):所有方法(含 GET 文件下载)须带正向同源证据 —— `Sec-Fetch-Site: same-origin`、与本站完全一致(协议+主机)的 `Origin`、UI 自带的 `X-Portal-Request: 1` 头(前端统一经 `lib/apiFetch.ts` 发请求;浏览器只对 https/localhost 发 `Sec-Fetch-Site`,纯 http 的自定义主机名靠该头放行)、或脚本凭据头 `x-portal-token`/`Authorization`(仅当请求确实凭该头里的有效 token 通过鉴权时才算;无效凭据头 + 有效会话 cookie 不算)。地址栏直接打开 `/api/...`(`Sec-Fetch-Site: none`)会被拒绝;带 body 的接口须 `application/json`;URL 里的沙盒 ID 必须是 8 位小写 hex,否则 400(不会拼进上游 URL)。`/api/*` 不走 proxy(proxy 会缓冲并截断大请求体,破坏文件上传)。`npm test`:单测 + 端到端(`tsx --test`)。

## 架构

```
浏览器 ──/api/*──▶ Next.js BFF(Route Handler,持 Token + 计时)──Bearer──▶ sandbox-api :8000
                                                                          ├─ /admin/*(聚合视图,本项目新增)
                                                                          └─ /sandboxes/*(创建/操作)
```

聚合视图(`/admin/sandboxes`、`/admin/nodes`、`/admin/stats`、`/admin/events`)是本项目在
`sandbox-api` 侧新增的只读 endpoint(见 `REQUIREMENTS.md` 第 4 节)。

## 验证

```bash
npm run build                              # 前端类型检查 + 构建
python3 ../sandbox-api/smoke_test.py       # 后端聚合 endpoint 单测(moto mock)
```
