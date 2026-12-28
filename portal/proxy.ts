import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";
import {
  COOKIE_NAME,
  SESSION_MAX_AGE_S,
  checkAuth,
  hostAllowed,
  login,
  sameOriginContext,
} from "@/lib/portalAuth";

// Next 16 起 middleware 改名 proxy。BFF 入口检查集中在此。
// 页面与 /api/* 一律要求 PORTAL_ACCESS_TOKEN(fail-closed)。浏览器通过 POST /login 表单换取
// HttpOnly 会话 cookie;token 永远不出现在 URL 里。

const LOGIN_PAGE = (msg: string) => `<!doctype html><meta charset="utf-8"><title>Portal login</title>
<body style="font-family:sans-serif;max-width:28rem;margin:4rem auto">
<h3>Sandbox Portal</h3><p>${msg}</p>
<form method="POST" action="/login">
<input type="password" name="token" placeholder="PORTAL_ACCESS_TOKEN" autocomplete="off" autofocus style="width:100%;padding:.5rem">
<button style="margin-top:.5rem;padding:.4rem 1rem">Sign in</button></form></body>`;

function reject(isApi: boolean, status: number, error: string) {
  if (isApi) return NextResponse.json({ ok: false, status, error }, { status });
  // 仅 401 给登录表单;503/403 是配置或主机名问题,纯文本说明。
  if (status === 401) {
    return new NextResponse(LOGIN_PAGE(error), {
      status,
      headers: { "content-type": "text/html; charset=utf-8" },
    });
  }
  return new NextResponse(error + "\n", {
    status,
    headers: { "content-type": "text/plain; charset=utf-8" },
  });
}

export async function proxy(req: NextRequest) {
  const { pathname } = req.nextUrl;
  const isApi = pathname.startsWith("/api/");
  const token = process.env.PORTAL_ACCESS_TOKEN;
  const extraHosts = process.env.PORTAL_ALLOWED_HOSTS;

  if (pathname === "/login" && req.method === "POST") {
    if (!hostAllowed(req.headers.get("host"), extraHosts) || !sameOriginContext(req.headers)) {
      return reject(false, 403, "forbidden: cross-origin or unexpected Host");
    }
    const form = await req.formData().catch(() => null);
    const submitted = form?.get("token");
    const r = await login(typeof submitted === "string" ? submitted : null, token);
    if (!r.ok) return reject(false, r.status, r.error);
    const res = NextResponse.redirect(new URL("/", req.url), 303);
    res.cookies.set(COOKIE_NAME, r.session, {
      httpOnly: true,
      sameSite: "strict",
      path: "/",
      maxAge: SESSION_MAX_AGE_S,
    });
    return res;
  }

  const auth = await checkAuth(req.headers, token, extraHosts);
  if (!auth.ok) return reject(isApi, auth.status, auth.error);
  return NextResponse.next();
}

export const config = {
  matcher: "/((?!_next/static|_next/image|favicon.ico).*)",
};
