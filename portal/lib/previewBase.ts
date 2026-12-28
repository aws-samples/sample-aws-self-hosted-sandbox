// 端口暴露/预览 URL 前缀。Portal 的 cookie 域是 127.0.0.1 / [::1](见 portalAuth.ts);
// 预览页由租户代码控制,必须落在不同主机名上,浏览器才不会把 Portal cookie 发给它们。
// 因此回退到 SANDBOX_API_URL(常见为 port-forward 的 http://127.0.0.1:18000)时,
// 把 loopback IP 主机名改写成 localhost。纯函数,便于单测。

const PORTAL_COOKIE_HOSTS = new Set(["127.0.0.1", "[::1]"]);

export function previewBase(base: string, extraPortalHosts?: string): string {
  let u: URL;
  try {
    u = new URL(base);
  } catch {
    return base;
  }
  const portalHosts = new Set(PORTAL_COOKIE_HOSTS);
  for (const h of (extraPortalHosts || "").split(",")) {
    const v = h.trim().toLowerCase();
    if (v) portalHosts.add(v);
  }
  if (!portalHosts.has(u.hostname.toLowerCase())) return base;
  return `${u.protocol}//localhost${u.port ? ":" + u.port : ""}${u.pathname.replace(/\/+$/, "")}`;
}

export interface PreviewResult {
  url: string;
  isolated: boolean;
}

/**
 * 控制面签名端点(GET /sandboxes/{id}/preview)返回的 {url, isolated} 是唯一权威的预览结果。
 * BFF 只做一件事:按 previewBase 的"预览主机须与 Portal cookie 主机不同"规则规范化主机名;
 * 控制面未配置对外前缀时返回的相对路径(/s/{id}/{port}/...)补上 SANDBOX_API_URL。
 * 浏览器侧不再用单独获取的 /api/cluster 状态重建 URL。
 */
export function canonicalPreview(
  body: { url?: unknown; isolated?: unknown },
  apiUrl: string,
  extraPortalHosts?: string,
): PreviewResult {
  const raw = typeof body.url === "string" ? body.url : "";
  if (!raw) throw new Error("preview response has no url");
  const isolated = body.isolated === true;
  if (raw.startsWith("/")) {
    return { url: previewBase(apiUrl, extraPortalHosts) + raw, isolated };
  }
  const u = new URL(raw);
  return { url: previewBase(u.origin, extraPortalHosts) + u.pathname + u.search + u.hash, isolated };
}
