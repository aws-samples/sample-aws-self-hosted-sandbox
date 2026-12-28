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
