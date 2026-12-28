// BFF 访问鉴权(CWE-306)。
// BFF 持有 admin Bearer Key 且 Route Handler 本身不鉴权,因此必须在入口校验调用方。
// 机制:运营者在 .env.local 配置 PORTAL_ACCESS_TOKEN。
//  - 脚本/CLI:`x-portal-token` 或 `Authorization: Bearer`(自定义头,浏览器跨站无法在无预检下携带)。
//  - 浏览器:POST /login 表单换取 HttpOnly 会话 cookie(值是 token 的 HMAC 派生值,不是 token 本身)。
//    cookie 不按端口隔离,故只在“Host 为 portal 专用主机名 + 同源上下文”时才被接受。
// 默认只放行 Host=127.0.0.1 / [::1]:本地预览走 localhost:18000,与 portal 的 cookie 域天然隔离,
// 租户代码即使收到 cookie 也无法凭它调用 BFF。未配置 token(或过短)时 fail-closed。
// 纯函数(仅依赖 WebCrypto),便于单测;由 proxy.ts 调用。

export const COOKIE_NAME = "portal_session";
export const MIN_TOKEN_LENGTH = 16;
export const SESSION_MAX_AGE_S = 8 * 3600;

const PORTAL_HOSTS = new Set(["127.0.0.1", "[::1]"]);

export type AuthResult =
  // via:通过哪种凭据放行。"credential" = 请求头里的 token/Bearer 已被校验;"session" = 会话 cookie。
  | { ok: true; via: "credential" | "session" }
  | { ok: false; status: 401 | 403 | 503; error: string };

/** 常量时间字符串比较(不依赖 node:crypto,proxy 运行时通用)。 */
export function safeEqual(a: string, b: string): boolean {
  const enc = new TextEncoder();
  const x = enc.encode(a);
  const y = enc.encode(b);
  let diff = x.length ^ y.length;
  const n = Math.max(x.length, y.length);
  for (let i = 0; i < n; i++) diff |= (x[i] ?? 0) ^ (y[i] ?? 0);
  return diff === 0;
}

/**
 * cookie 会话值:`<exp>.<hex(HMAC-SHA256(token, "portal-session-v1:<exp>"))>`,exp 为过期时间(epoch 秒)。
 * 泄露它不等于泄露 PORTAL_ACCESS_TOKEN,且服务端强制过期(不依赖浏览器 Max-Age)。
 */
export async function sessionValue(token: string, now: number = Date.now()): Promise<string> {
  const exp = Math.floor(now / 1000) + SESSION_MAX_AGE_S;
  return `${exp}.${await sign(token, exp)}`;
}

async function sign(token: string, exp: number): Promise<string> {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(token),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const sig = new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(`portal-session-v1:${exp}`)));
  return Array.from(sig, (b) => b.toString(16).padStart(2, "0")).join("");
}

async function sessionValid(cookie: string, token: string, now: number): Promise<boolean> {
  const m = /^(\d{1,12})\.([0-9a-f]{64})$/.exec(cookie);
  if (!m) return false;
  const exp = Number(m[1]);
  return exp * 1000 > now && safeEqual(m[2], await sign(token, exp));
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

/** Host 必须在专用主机名白名单:127.0.0.1 / [::1] + PORTAL_ALLOWED_HOSTS(逗号分隔)。防 DNS rebinding / 共享 cookie 域。 */
export function hostAllowed(hostHeader: string | null, extra?: string): boolean {
  const set = new Set(PORTAL_HOSTS);
  for (const h of (extra || "").split(",")) {
    const v = h.trim().toLowerCase();
    if (v) set.add(v);
  }
  return set.has(hostnameOf(hostHeader || ""));
}

/** 浏览器上下文必须是本站同源:Sec-Fetch-Site 存在则须 same-origin/none;Origin 存在则须与 Host 同源。 */
export function sameOriginContext(headers: Headers): boolean {
  const site = headers.get("sec-fetch-site");
  if (site && site !== "same-origin" && site !== "none") return false;
  const origin = headers.get("origin");
  if (origin) {
    try {
      if (new URL(origin).host.toLowerCase() !== (headers.get("host") || "").toLowerCase()) return false;
    } catch {
      return false;
    }
  }
  return true;
}

/** 从 Cookie 头取指定 cookie(Request 与 NextRequest 通用,便于挂进 handler 级 wrapper)。 */
export function readCookie(headers: Headers, name: string = COOKIE_NAME): string | null {
  for (const part of (headers.get("cookie") || "").split(";")) {
    const i = part.indexOf("=");
    if (i > 0 && part.slice(0, i).trim() === name) return part.slice(i + 1).trim();
  }
  return null;
}

function bearer(authorization: string | null): string {
  const m = /^Bearer\s+(.+)$/i.exec(authorization || "");
  return m ? m[1].trim() : "";
}

function tokenError(token: string): AuthResult | null {
  if (token.length >= MIN_TOKEN_LENGTH) return null;
  return {
    ok: false,
    status: 503,
    error:
      `portal locked: set PORTAL_ACCESS_TOKEN (>= ${MIN_TOKEN_LENGTH} chars) in .env.local ` +
      "and restart, e.g. `openssl rand -hex 24`",
  };
}

/**
 * 校验一个请求(只需 headers,可从 proxy.ts 或 handler 级 wrapper 调用)。configured 必须由调用方显式传入(proxy 传 process.env.PORTAL_ACCESS_TOKEN)。
 * 顺序:token 已配置(否则 503) → Host 白名单(403) → 头部凭据 → 同源上下文下的会话 cookie → 401。
 */
export async function checkAuth(
  headers: Headers,
  configured: string | undefined,
  extraHosts?: string,
  now: number = Date.now(),
): Promise<AuthResult> {
  const token = (configured || "").trim();
  const locked = tokenError(token);
  if (locked) return locked;

  if (!hostAllowed(headers.get("host"), extraHosts)) {
    return {
      ok: false,
      status: 403,
      error: "forbidden: open the portal at http://127.0.0.1:<port> (Host not allowed)",
    };
  }

  const direct = [headers.get("x-portal-token"), bearer(headers.get("authorization"))];
  if (direct.some((c) => c && safeEqual(c, token))) return { ok: true, via: "credential" };

  const cookie = readCookie(headers);
  if (cookie && sameOriginContext(headers) && await sessionValid(cookie, token, now)) {
    return { ok: true, via: "session" };
  }
  return { ok: false, status: 401, error: "unauthorized: missing or invalid portal credentials" };
}

/** 登录:校验表单里提交的 token,成功返回要种的 cookie 值。Host/同源检查由调用方先做。 */
export async function login(
  submitted: string | null,
  configured: string | undefined,
  now: number = Date.now(),
): Promise<{ ok: true; session: string } | Extract<AuthResult, { ok: false }>> {
  const token = (configured || "").trim();
  const locked = tokenError(token);
  if (locked && !locked.ok) return locked;
  if (!submitted || !safeEqual(submitted.trim(), token)) {
    return { ok: false, status: 401, error: "unauthorized: invalid token" };
  }
  return { ok: true, session: await sessionValue(token, now) };
}
