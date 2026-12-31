# 沙盒端口暴露设计（Firecracker 版）

> 目标：让沙盒里跑的服务（web / vibe coding 预览 / 任意 TCP 端口）能从集群外访问，
> 并在 Portal 上展示可点击的访问入口。**先用 NLB 自带域名，不依赖自定义域名/证书。**
>
> 状态：**已实现并完成真机验证**。第 1-8 节保留最初设计推导，第 9 节记录当前已落地的
> 任意端口、WebSocket、鉴权、Web Terminal 和文件传输能力。用户入口和部署参数以
> [`../README.md`](../README.md) 与 [`deploy.md`](deploy.md) 为准。

---

## 1. 背景：这个功能随 Kata 删除一起丢了

历史上（Kata-on-K8s 时代）**有**端口暴露，实现在已删除的 `sandbox-api/drivers/kata.py`：
create 沙盒时用 K8s API 自动建 **Pod + ClusterIP Service + Ingress**，Ingress host 用
`{port}-{sid}.sbx.example.com`（通配符子域名），链路：

```
用户 → 通配符 DNS → 共享 NLB → ingress-nginx → Service(label selector=sandboxId) → Pod
```

`chore: remove Kata driver`（commit `6754347`）删掉 `kata.py` 时，这套端口暴露**一并消失**。

### 为什么不能照搬回来

旧方案每一环都建立在**「沙盒 = K8s Pod」**上：Service 靠 label selector 选 Pod、Ingress 后端指向 Service。
而 Firecracker 沙盒是 **node-agent 在 metal 上直起的裸 microVM，K8s 完全不感知**，guest IP 是节点本地
`172.18.{tap_idx}.2`（`node-agent/main.py:97`，不可路由）。K8s Service 没有 Pod 可选 → 旧代码即便加回来也指向空。

**必须换一套不依赖 K8s Pod 的暴露机制。**

---

## 2. 关键约束（来自需求）与它如何决定方案

| 约束 | 影响 |
|---|---|
| **先用 NLB 自带域名**（`xxx.elb.us-east-1.amazonaws.com`），不上自定义域名/证书 | NLB 自带域名**无法挂通配符子域名**，所有请求 Host 头都一样 → **不能靠 Host 区分沙盒**（旧的 `{port}-{sid}.域名` 方案作废） |
| **多个沙盒可暴露同一内部端口**（如两个沙盒都开 80，且在同一台 metal 上） | 路由键必须是**沙盒 id（+目标端口）**，不能是「宿主端口」或「Host 子域名」。同 node 上 2 个 guest 的 `172.18.A.2:80` 与 `172.18.B.2:80` 靠 sid 天然区分 |

**结论：改用基于路径（path-based）的路由**，而非 Host 子域名：

```
http://<nlb-hostname>/s/<sandbox_id>/<port>/<原始路径...>
```

`s/{sid}/{port}` 唯一定位一个沙盒的一个端口，与「宿主端口是否冲突」「是否同 node」完全解耦。
两个沙盒都开 80：`/s/aaa/80/` 和 `/s/bbb/80/`，互不影响。

---

## 3. 目标架构

```
用户浏览器
  │  http://<nlb>/s/<sid>/<port>/...
  ▼
共享 NLB ──► ingress-nginx ──► [新增] sandbox-proxy (K8s Deployment+Service，常驻)
                                   │  1) 解析路径 → (sid, port)
                                   │  2) 查 DynamoDB sandboxes 表 → 拿 {node, guest_ip, state}
                                   │  3) 反代到  http://<node_ip>:<node_agent_port>/proxy/<sid>/<port>/...
                                   ▼
                            node-agent（每台 metal，hostNetwork）
                                   │  4) 转发到 guest 172.18.{tap_idx}.2:<port>
                                   ▼
                            Firecracker microVM 内的服务（如 :80 的 web）
```

**为什么要 sandbox-proxy 这一层**：它取代了旧方案里「K8s Service 自动选 Pod」的角色 —— 因为 Firecracker
沙盒不在 K8s 里，只能由一个知道「sid → node/guest_ip」映射（在 DynamoDB）的应用层代理来做动态路由。

**为什么还要经 node-agent 再转一跳**：guest IP `172.18.x.2` 只在**该 metal 节点本地**可达（tap /30 子网）。
sandbox-proxy 跑在别的 pod 里，路由不到 guest，必须让请求先到那台 node 的 node-agent（hostNetwork，能访问本机
tap 网段），再由它转进 guest。

---

## 4. 需要实现/改动的组件

### 4.1 node-agent：新增入站转发端点（当前只有出站 MASQUERADE，无入站）

现状：`_setup_tap`（`node-agent/main.py:94-123`）只配了 SNAT MASQUERADE + FORWARD，让 guest **能出网**；
**没有任何 PREROUTING/DNAT**，外部进不到 guest。

新增 `GET/POST/* /proxy/{sid}/{port}/{path...}`：
- 从进程内 `_VMS` 表（`main.py:84`）查 sid → `guest_ip`（`172.18.{tap_idx}.2`）。
- 反向代理到 `http://{guest_ip}:{port}/{path}`，透传 method/headers/body/响应（支持 WebSocket 更佳，vibe coding 预览常用热更新）。
- sid 不存在 / 非 running → 404 / 409。

> 用应用层反代（而非 iptables DNAT）的理由：无需管理宿主端口分配、天然支持「多沙盒同内部端口」、
> 便于加鉴权/日志、随沙盒销毁自动失效。iptables DNAT 方案要给每个暴露端口分配唯一宿主端口，
> 与「多沙盒同端口」约束冲突，弃用。

### 4.2 sandbox-api：新增 sandbox-proxy（独立轻量服务，或控制面内新模块）

- 路由 `/s/{sid}/{port}/{path...}`：查 `db.get(sid)` → 拿 `node`、`state`、校验该 port 在 `services` 声明内。
- 反代到 `http://{node}:{NODE_AGENT_PORT}/proxy/{sid}/{port}/{path}`。
- 建议独立 Deployment（与控制面 API 解耦，避免代理流量压到控制面），复用同一 DynamoDB 只读权限。

### 4.3 services 字段真正落地（当前是「半成品」）

现状：create 收 `services:[{port,...}]` 存进 DynamoDB，但 **driver 没把它传给 node-agent**
（`firecracker.py:44-52` 的 body 无 services），`autostop/autostart` 注释写「字段占位」。

改动：
- 把 `services` 一并写入沙盒 record（已存）→ proxy 用它校验「该端口是否允许暴露」。
- （可选）create 时把 declared ports 传给 node-agent 备用；应用层反代方案其实不强依赖，端口是运行时决定的。

### 4.4 terraform：启用 ingress-nginx + NLB（地基现成）

- `create_ingress_nginx`（`main.tf:689`，默认 true）+ ingress-nginx helm + NLB 注解**都还在**，
  POC 部署时传了 `create_ingress_nginx=false` 跳过。重新部署时**去掉该 false** 即可拉起共享 NLB。
- 新增一条 Ingress：`path: /s` → 后端 sandbox-proxy Service。
- **NLB 自带域名获取**：`kubectl get svc -n ingress-nginx ingress-nginx-controller -o jsonpath='{.status.loadBalancer.ingress[0].hostname}'`
  → 形如 `xxxx.elb.us-east-1.amazonaws.com`。Portal 展示的 URL 前缀即用它。

---

## 5. Portal 展示

### 5.1 沙盒详情页新增「公开服务 / Exposed Services」卡片
- 列出该沙盒 `services` 里每个端口：`port`、协议、**可点击访问 URL**、状态。
- URL = `http://<nlb-hostname>/s/<sid>/<port>/`。
- NLB hostname 来源：新增 `GET /admin/cluster`（或复用 `/admin/stats`）返回 `nlb_hostname`
  （控制面读环境变量或查 K8s），BFF 透传给前端拼 URL。

### 5.2 创建表单 / Playground
- create 表单加「暴露端口」输入（多个），提交进 `services`。
- 创建成功后直接给出可点击的预览链接 —— 正是 vibe coding 客户要的「起个 web 服务 → 拿到 URL 打开」。

### 5.3 Dashboard 总览
- 沙盒表格可加一列「公开端口」，有暴露的显示端口数徽章。

---

## 6. 安全与边界（务必在实现时处理）

- **鉴权**：`/s/{sid}/{port}` 默认无鉴权即公网可达任意沙盒服务 —— demo 可接受，生产需加 token / 租户校验
  （proxy 层校验 caller 是否有权访问该 sid，复用 API key→tenant 映射）。
- **HTTP 明文**：NLB 自带域名无证书，走 HTTP。生产才上自定义域名 + ACM/cert-manager TLS。
- **仅 declared ports**：proxy 只转 `services` 里声明过的端口，避免把 guest 任意内部端口暴露出去。
- **WebSocket / SSE**：vibe coding 预览（Vite HMR 等）依赖 ws，反代需支持 Upgrade。
- **沙盒销毁 / suspend**：proxy 每次查 DynamoDB 实时状态，非 running 直接拒绝，无需额外清理。

---

## 7. 实施顺序（建议）

1. **node-agent** 加 `/proxy/{sid}/{port}/{path}` 应用层反代（+ WebSocket）。
2. **sandbox-proxy** 服务 + K8s Deployment/Service + Ingress `/s` 规则。
3. **terraform** 重新启用 ingress-nginx（去掉 `create_ingress_nginx=false`），拿到 NLB hostname。
4. **控制面** 加 `/admin/cluster` 暴露 nlb_hostname；`services` 字段串到 record。
5. **Portal** 详情页 Exposed Services 卡片 + 创建表单端口输入 + 可点击 URL。
6. 端到端验证：**两个沙盒同开 80** → `/s/A/80/` 与 `/s/B/80/` 分别打开各自 web，互不串。

---

## 8. 与旧 Kata 方案对照

| 维度 | 旧 Kata 方案（已删） | 本方案（Firecracker） |
|---|---|---|
| 路由键 | Host 子域名 `{port}-{sid}.域名` | URL 路径 `/s/{sid}/{port}` |
| 后端选址 | K8s Service label selector 选 Pod | sandbox-proxy 查 DynamoDB → node/guest_ip |
| 进 guest 的最后一跳 | K8s 网络直达 Pod | node-agent 应用层反代进 tap /30 |
| 域名/证书 | 需通配符 DNS + 证书 | 先用 NLB 自带域名，HTTP，零 DNS |
| 多沙盒同端口 | 靠不同子域名区分 | 靠不同 sid 路径区分（天然支持） |
| 自动化 | create 时建 Pod/Svc/Ingress | create 无需建 K8s 对象，proxy 运行时动态路由 |

---

## 9. 已实现增强(2026-07 真机验证)

在第 3-8 节的路径反代基础上,后续增强均已实现并在 EKS + c6g.metal 真机验证通过:

### 任意端口暴露(`ALLOW_ALL_PORTS`,默认开)
- 控制面 `resolve_proxy_target` 默认放行**任意端口**,用户在 guest 内起在任何端口的服务
  都可经 `/s/{id}/{port}/` 访问,**无需 create 时预声明**(对齐 E2B/Fly)。
- 设 `ALLOW_ALL_PORTS=0` 退回"仅 services 声明端口"的白名单模式(多租户生产更安全;未声明任何 `services` 时所有端口都拒绝)。
- 端口范围与白名单校验在自动唤醒**之前**执行,被拒绝的请求不会唤醒休眠沙盒。

### WebSocket 透传
- 控制面 `/s/` 与 node-agent `/proxy/` 均检测 `Upgrade: websocket`,命中则**原始 socket 双向隧道**
  (101 切换后是二进制帧流,代理不解析帧只转发字节)。支持 Vite HMR、SSE、以及下面的 Web Terminal。
- 实现:`_raw_tunnel()` + `_tunnel_ws()`(app.py / node-agent 各一份)。
- 进入隧道前先校验上游握手响应(RFC 6455:101 + Upgrade/Connection + 正确的 Sec-WebSocket-Accept),否则返回 502。

### 反代响应限制
- 两层反代对 HTTP 响应按块流式转发,并限制单个响应体大小与整次请求总时限(不适用于 101 之后的 WebSocket 隧道)。
  默认值、超限行为与环境变量见 [`deploy.md`](deploy.md)。

### 端口暴露鉴权(`EXPOSE_TOKEN`,默认关)
- 留空 = 公开可达(demo)。设置后访问 `/s/` 必须带凭证:`?token=` > Cookie `sbx_token` > Header `X-Sbx-Token`。
- URL 和 Cookie 里只接受**预览能力**:控制面按 `(sid, port)` 签发的短期 HMAC `v1.<exp>.<mac>`
  (key 由 `EXPOSE_TOKEN` 派生,有效期 `PREVIEW_CAP_TTL_S`),由 `GET /sandboxes/{id}/preview?port=N` 经租户鉴权获取;
  首次用 `?token=` 通过会种 Cookie(值同样是能力,Path 限定本沙盒端口),之后子请求自动带。集群共享的
  `EXPOSE_TOKEN` 只接受放在 `X-Sbx-Token` 头里(非浏览器客户端),不能出现在 URL 中。
- 网关校验后会从转发请求中剥离 `?token=`、Cookie `sbx_token`、Header `X-Sbx-Token` 以及 Referer 里的 `token`
  参数。页面内脚本仍能从地址栏读到能力,但它只对这一个沙盒端口有效且会过期。
- 网关凭证头 `Authorization`、`Proxy-Authorization`、`X-Sbx-Token` 永不转发给 guest:所有预览模式下(与是否启用
  `EXPOSE_TOKEN` 无关,HTTP 与 WebSocket 握手)控制面 `/s/` 与 node-agent `/proxy/` 两跳都剥离;guest 响应里的
  `WWW-Authenticate` / `Proxy-Authenticate` 质询也在两跳丢弃(无法满足,避免浏览器弹凭证框)。有意的行为变更:依赖自身
  Basic / Bearer 鉴权的 guest 应用无法通过预览使用,请用 Cookie 或自定义头;按服务显式放行在 [#54](https://github.com/aws-samples/sample-aws-self-hosted-sandbox/issues/54) 中跟踪。
- `/admin/cluster` 不再返回 `expose_token`,只返回 `expose_auth`(是否启用)。

### 预览来源隔离(`PREVIEW_DOMAIN` / `PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX` / `PREVIEW_CSP`)
> **受支持部署 = 完全隔离的预览域名**;共享 origin 仅作 demo(公开预览)。`EXPOSE_TOKEN` 非空而预览未完全隔离时,
> 网关对 `/s/` 返回 403 `preview_auth_requires_isolated_origin`,`GET /sandboxes/{id}/preview` 返回 409:opaque origin
> 页面带不上 Lax Cookie,子资源会 401。Portal 以控制面签名端点返回的 `{url, isolated}` 为唯一权威预览结果。
> 本节由 `sandbox-api/smoke_test.py` 的 `TestPreviewIsolation` 覆盖(HTTP 层),不在上述真机验证范围内;
> 浏览器侧行为需真实浏览器验收,清单见 [`deploy.md`](deploy.md) Step 6.5。
- guest 响应头按白名单过滤,`Set-Cookie` 去掉 `Domain`、`Path` 收窄/映射到本沙盒前缀(guest 不能设置 `sbx_token`),
  并附加 COOP / `X-Frame-Options: DENY` / `nosniff`。WebSocket 握手响应同样过滤,1xx 临时响应丢弃,
  非 101 的最终响应不透传 guest 内容。
- 非完全隔离(默认共享 origin,或独立域名但未断言 PSL):隔离 CSP `sandbox`(不含 `allow-same-origin`)让页面成为
  opaque origin;同源 fetch/XHR、Cookie、localStorage、ES module 脚本、service worker 因此不可用。这两种情况下 guest
  Cookie 名都加 `sbx.{sid}.{port}.` 命名空间,请求方向只转发本沙盒命名空间内的 Cookie;浏览器 WebSocket 握手
  (带 `Origin`)不接受 Cookie 里的能力、不转发 Cookie / `Authorization`。带 `Service-Worker: script` 的请求回 404 +
  `Clear-Site-Data`,注销升级前装下的 worker。
- 设 `PREVIEW_DOMAIN`:每沙盒独立 origin `{sid}-{port}.{PREVIEW_DOMAIN}`(协议 `PREVIEW_SCHEME`,默认 `https`),
  `/s/` 308 跳转过去(附 `Clear-Site-Data`),预览子域名上不服务控制面 API。需要通配 DNS/证书与对应的 Ingress Host 规则。
  运维方确认 `PREVIEW_DOMAIN` 是公共后缀边界(PSL)后设 `PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX=1`,才算完全隔离:去掉 CSP
  sandbox、放行 guest CORS,浏览器 WebSocket 的 `Origin` 须与本沙盒规范 origin(scheme、主机名、有效端口)完全一致,
  否则在查找/唤醒沙盒之前返回 403。
- `PREVIEW_CSP` 只追加一条额外 CSP,隔离 CSP 始终单独下发。
- `/admin/cluster` 返回 `preview_url_template`、`preview_isolated` 供 Portal 拼链接、决定能否启动终端。
  部署参数与迁移见 [`deploy.md`](deploy.md) Step 6.5。

### 交互式 Web Terminal
- **不改 node-agent、不重建 rootfs**:Portal 一键 exec 一段自包含的 PTY-over-WebSocket
  python 服务(`portal/lib/termServer.ts`,guest 自带 python3 + pty + 完整 stdlib,自己做 WS 帧编解码
  驱动 bash PTY),起在某端口,浏览器经端口暴露反代(已支持 WS)连上 → 得真实交互终端(xterm.js)。
- 详情页"打开终端"按钮:exec 起服务 + 新标签打开。
- **鉴权**(`/s/` 不按租户隔离,不能当访问控制):每次点击由 Portal 生成一次性 256-bit secret,经已鉴权的 exec 通道
  以环境变量传入 guest;WS 握手必须带 Origin 且等于预览 origin,握手后首帧必须是该 secret(常量时间比较,10s 超时)才会 fork
  PTY。secret 只放在新标签页 URL 的 `#fragment`(不发给反代/日志),页面 JS 读取后即清除。缺 secret/origin 时服务拒绝启动;
  secret 单次有效(认证成功即作废)、120s 未用即退出、会话结束服务退出;再次点击会结束旧进程并换新 secret。启动命令会等待真正监听,绑定失败即报错。终端端口 7682;旧版无鉴权终端用的 7681 由网关始终拒绝,覆盖已部署/已恢复 guest 里残留的旧进程。非回环预览入口必须 HTTPS(`NEXT_PUBLIC_TERMINAL_ALLOW_PLAINTEXT=1` 可显式自担风险放行明文)。终端需要完全隔离的预览 origin(见上文"预览来源隔离",#7):`preview_isolated=false` 时预览页是 opaque origin,终端 Origin 校验无法通过,Portal 直接提示原因、不启动(`NEXT_PUBLIC_TERMINAL_ALLOW_SHARED_ORIGIN=1` 也无法绕过)。HTTPS 入口经控制面 `PROXY_BASE_URL`(启动校验)下发。7681 在网关始终被拒绝(`PROXY_DENY_PORTS` 只能追加)。脚本原子安装,就绪行须带本次 launchId。服务默认绑 127.0.0.1,Portal 因经 `/s/` 反代(宿主机经 guest IP 连入)显式传 0.0.0.0。
- 真机验证:浏览器内 `uname` → `Linux`,PTY 双向交互经两层代理正常。

> Portal 本地运行(无 NLB)时,`/api/cluster` 的 BFF 把空 `proxy_base` 回退为控制面地址
> (`SANDBOX_API_URL`,port-forward 的 `http://localhost:18000`),使终端/Web 链接指向控制面而非 Portal 自身。
> 预览页由租户代码控制,不能与 Portal 共用 cookie 主机名:若该前缀(无论回退值还是配置值)的主机名是 `127.0.0.1`、
> `[::1]` 或 `PORTAL_ALLOWED_HOSTS` 中的项,BFF 会改写为 `localhost`。

### 文件上传/下载
- guest 文件系统只能经 exec 通道访问(node-agent 在 microVM 外),故走 **base64 over exec**:
  - 上传 `PUT /sandboxes/{id}/files?path=` body `{content_b64}` → guest 内 `mkdir -p + base64 -d > path`。
  - 下载 `GET /sandboxes/{id}/files?path=` → guest 内 `base64 path` → 返回 `{content_b64}`。
- path 用 `shlex.quote` 防注入;`MAX_FILE_BYTES`(默认 10MB)限大小。适合中小文件(代码/产物/配置);
  大文件应走端口暴露 + guest 内 http。
- Portal 详情页"文件传输"卡片:浏览器 File API 读文件→base64→PUT;下载则 GET→解码→Blob 触发保存。
- 真机验证:含中文(UTF-8)+ 二进制字节的文件上传下载往返一致;不存在文件 404。
