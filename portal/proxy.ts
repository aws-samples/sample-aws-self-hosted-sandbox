import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";
import { COOKIE_NAME, checkAuth } from "@/lib/portalAuth";

// Next 16 起 middleware 改名 proxy。BFF 入口检查集中在此。
// 页面与 /api/* 一律要求 PORTAL_ACCESS_TOKEN(fail-closed);
// 浏览器首次访问 `/?token=<token>` 换取 HttpOnly cookie 后重定向到干净 URL。
export function proxy(req: NextRequest) {
  const { pathname } = req.nextUrl;
  const isApi = pathname.startsWith("/api/");
  // 仅页面 GET 接受 ?token= 登录;API 不接受 URL 里的凭据。
  const query = !isApi && req.method === "GET" ? req.nextUrl.searchParams.get("token") : null;

  const auth = checkAuth({
    cookie: req.cookies.get(COOKIE_NAME)?.value,
    header: req.headers.get("x-portal-token"),
    authorization: req.headers.get("authorization"),
    query,
  });

  if (!auth.ok) {
    return isApi
      ? NextResponse.json({ ok: false, status: auth.status, error: auth.error }, { status: auth.status })
      : new NextResponse(auth.error + "\n", {
          status: auth.status,
          headers: { "content-type": "text/plain; charset=utf-8" },
        });
  }

  if (auth.viaQuery) {
    const clean = req.nextUrl.clone();
    clean.searchParams.delete("token");
    const res = NextResponse.redirect(clean);
    res.cookies.set(COOKIE_NAME, query as string, {
      httpOnly: true,
      sameSite: "strict",
      path: "/",
    });
    return res;
  }
  return NextResponse.next();
}

export const config = {
  matcher: "/((?!_next/static|_next/image|favicon.ico).*)",
};
