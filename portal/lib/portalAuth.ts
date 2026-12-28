// BFF 访问鉴权(CWE-306)。
// BFF 持有 admin Bearer Key 且 Route Handler 本身不鉴权,因此必须在入口校验调用方。
// 机制:运营者在 .env.local 配置 PORTAL_ACCESS_TOKEN;调用方凭它换取 HttpOnly cookie,
// 或在 API 调用中带 `x-portal-token` / `Authorization: Bearer`。
// 未配置(或过短)时 fail-closed:拒绝所有请求。纯函数,便于单测;由 proxy.ts 调用。

export const COOKIE_NAME = "portal_token";
export const MIN_TOKEN_LENGTH = 16;

export type AuthResult =
  | { ok: true; viaQuery?: boolean }
  | { ok: false; status: 401 | 503; error: string };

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

function bearer(authorization: string | null): string {
  const m = /^Bearer\s+(.+)$/i.exec(authorization || "");
  return m ? m[1].trim() : "";
}

export interface Credentials {
  cookie?: string | null;
  header?: string | null; // x-portal-token
  authorization?: string | null;
  query?: string | null; // ?token=,仅用于浏览器首次登录
}

/**
 * 校验调用方凭据。configured 默认取 PORTAL_ACCESS_TOKEN。
 * query 凭据命中时返回 viaQuery,由调用方种 cookie 并重定向去掉 URL 里的 token。
 */
export function checkAuth(
  creds: Credentials,
  configured: string | undefined = process.env.PORTAL_ACCESS_TOKEN,
): AuthResult {
  const token = (configured || "").trim();
  if (token.length < MIN_TOKEN_LENGTH) {
    return {
      ok: false,
      status: 503,
      error:
        `portal locked: set PORTAL_ACCESS_TOKEN (>= ${MIN_TOKEN_LENGTH} chars) in .env.local ` +
        "and restart, e.g. `openssl rand -hex 24`",
    };
  }
  const direct = [creds.cookie, creds.header, bearer(creds.authorization ?? null)];
  if (direct.some((c) => c && safeEqual(c, token))) return { ok: true };
  if (creds.query && safeEqual(creds.query, token)) return { ok: true, viaQuery: true };
  return { ok: false, status: 401, error: "unauthorized: missing or invalid portal token" };
}
