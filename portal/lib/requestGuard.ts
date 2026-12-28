// BFF 请求守卫:防 CSRF 与 DNS rebinding(CWE-346)。
// BFF 持有 admin Bearer Key,且 Route Handler 本身不鉴权,因此必须拒绝非本站页面发起的请求。
// 纯函数,便于单测;由 app/api/_lib/guard.ts 的 guarded() 在每个 Route Handler 入口调用。
// (不用 proxy.ts:Next 的 proxy 会把请求体整个缓冲并按 10MB 截断,会破坏大文件上传。)

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

export interface Rejection {
  status: number;
  error: string;
}

/** 允许的 Host 名(不含端口):loopback + 环境变量 PORTAL_ALLOWED_HOSTS(逗号分隔)。 */
function allowedHostnames(extra: string | undefined): Set<string> {
  const set = new Set(LOOPBACK_HOSTS);
  for (const h of (extra || "").split(",")) {
    const v = h.trim().toLowerCase();
    if (v) set.add(v);
  }
  return set;
}

/** "host:port" → "host";兼容 "[::1]:3000"。 */
function hostnameOf(hostHeader: string): string {
  const h = hostHeader.trim().toLowerCase();
  if (h.startsWith("[")) {
    const end = h.indexOf("]");
    return end === -1 ? h : h.slice(0, end + 1);
  }
  return h.split(":")[0];
}

/**
 * 校验一个 /api/* 请求(所有方法,含 GET:文件下载 GET 会在 guest 内 exec 并刷新活跃时间)。
 * 通过返回 null,否则返回应回给客户端的拒绝信息。
 *  1. Host 必须在白名单 —— 防 DNS rebinding(攻击者域名解析到 127.0.0.1 时 Host 仍是攻击者域名)。
 *  2. Sec-Fetch-Site 存在则必须是 same-origin(含 none:地址栏/书签导航不是同源意图,一律拒绝)。
 *  3. Origin 存在则必须与本站 origin(协议 + Host)完全一致。
 *  4. 必须有正向同源证据,缺失则拒绝(fail closed),三者之一:
 *     Sec-Fetch-Site: same-origin;匹配的 Origin;自定义头 X-Portal-Request(UI 经 apiFetch 总是携带,
 *     跨站页面带它必须先过 CORS 预检而 BFF 不响应预检)。纯 http 的自定义主机名(如 portal.lan)
 *     浏览器不发 Sec-Fetch-Site,同源 GET 也不带 Origin,靠自定义头放行。
 *     curl 等非浏览器客户端加 `-H 'X-Portal-Request: 1'`。
 */
export function checkRequest(
  headers: Headers,
  protocol: string = "http:",
  extraAllowedHosts: string | undefined = process.env.PORTAL_ALLOWED_HOSTS,
): Rejection | null {
  const host = (headers.get("host") || "").trim();
  if (!allowedHostnames(extraAllowedHosts).has(hostnameOf(host))) {
    return { status: 403, error: "forbidden: unexpected Host header" };
  }

  const site = headers.get("sec-fetch-site");
  const origin = headers.get("origin");
  const custom = headers.get("x-portal-request") === "1";
  if (site === null && origin === null && !custom) {
    return { status: 403, error: "forbidden: missing same-origin evidence" };
  }

  if (site !== null && site !== "same-origin") {
    return { status: 403, error: "forbidden: cross-site request" };
  }

  if (origin !== null) {
    let ok = false;
    try {
      const o = new URL(origin);
      // URL.origin 会归一化默认端口;"null"/非 http(s) 一律拒绝。
      ok =
        (o.protocol === "http:" || o.protocol === "https:") &&
        o.origin === new URL(`${protocol}//${host}`).origin;
    } catch {
      // 非法 Origin → ok=false
    }
    if (!ok) return { status: 403, error: "forbidden: cross-origin request" };
  }
  return null;
}
