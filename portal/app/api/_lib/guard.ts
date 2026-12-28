// BFF 入口守卫(CSRF / DNS rebinding,CWE-346)。每个 Route Handler 都必须用 guarded() 包一层;
// test/e2e.test.ts 会扫描 app/api 下所有 route.ts,漏包会让测试失败。
// 新增 BFF 级别的入口检查(如 #10 的认证)加在 guarded() 里即可,所有路由自动生效。

import { checkRequest } from "@/lib/requestGuard";

function reject(status: number, error: string): Response {
  return Response.json({ ok: false, status, error }, { status });
}

export function guarded<C = unknown>(
  handler: (req: Request, ctx: C) => Response | Promise<Response>,
): (req: Request, ctx: C) => Promise<Response> {
  return async (req, ctx) => {
    const rejection = checkRequest(req.headers, new URL(req.url).protocol);
    if (rejection) return reject(rejection.status, rejection.error);
    return handler(req, ctx);
  };
}

/** 读取 JSON 请求体:Content-Type 必须是 application/json,且必须是合法 JSON 对象。 */
export async function readJson(
  req: Request,
): Promise<{ body: Record<string, unknown> } | { error: Response }> {
  const ct = (req.headers.get("content-type") || "").split(";")[0].trim().toLowerCase();
  if (ct !== "application/json") {
    return { error: reject(415, "unsupported media type: application/json required") };
  }
  let parsed: unknown;
  try {
    parsed = await req.json();
  } catch {
    return { error: reject(400, "invalid JSON body") };
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { error: reject(400, "JSON body must be an object") };
  }
  return { body: parsed as Record<string, unknown> };
}
