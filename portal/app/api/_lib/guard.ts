// BFF 入口守卫(CSRF / DNS rebinding,CWE-346)。每个 Route Handler 都必须用 guarded() 包一层;
// test/e2e.test.ts 会扫描 app/api 下所有 route.ts,漏包会让测试失败。
// 新增 BFF 级别的入口检查加在 guarded() 里即可,所有路由自动生效。
// 顺序:访问鉴权(PORTAL_ACCESS_TOKEN,#10) → Host / 同源证据(CSRF、DNS rebinding,#8)。
// /api/* 不走 proxy.ts(proxy 会缓冲并截断大请求体,破坏文件上传);页面与 /login 仍由 proxy.ts 把关。

import { checkAuth } from "@/lib/portalAuth";
import { checkRequest } from "@/lib/requestGuard";
import { isSandboxId } from "@/lib/sandboxId";

function reject(status: number, error: string): Response {
  return Response.json({ ok: false, status, error }, { status });
}

export function guarded<C = unknown>(
  handler: (req: Request, ctx: C) => Response | Promise<Response>,
): (req: Request, ctx: C) => Promise<Response> {
  return async (req, ctx) => {
    const auth = await checkAuth(
      req.headers,
      process.env.PORTAL_ACCESS_TOKEN,
      process.env.PORTAL_ALLOWED_HOSTS,
    );
    if (!auth.ok) return reject(auth.status, auth.error);
    const rejection = checkRequest(
      req.headers,
      new URL(req.url).protocol,
      process.env.PORTAL_ALLOWED_HOSTS,
      auth.via === "credential",
    );
    if (rejection) return reject(rejection.status, rejection.error);
    return handler(req, ctx);
  };
}

/**
 * 校验 URL 里的沙盒 ID(8 位小写 hex,与 sandbox-api 的 uuid4().hex[:8] 一致)。
 * Next 会解码路由参数(%2F、%3F 等),直接拼进携带 admin Key 的上游 URL 会改写上游路径
 * (例如指到有副作用的 /files 下载),所以每个 [id] 路由在拼上游 URL 前必须先过这里。
 * 返回 null 表示合法,否则返回应直接回给客户端的 400。
 */
export function rejectBadId(id: string): Response | null {
  return isSandboxId(id) ? null : reject(400, "invalid sandbox id");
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
