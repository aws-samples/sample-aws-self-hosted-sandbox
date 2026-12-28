// 浏览器侧调 BFF 的唯一入口:统一带上 X-Portal-Request。
// 自定义头无法被跨站页面在不触发 CORS 预检的情况下携带(BFF 不响应预检),
// 所以它是 Sec-Fetch-Site / Origin 之外的同源证据 —— 浏览器只对"可信任来源"
// (https 或 localhost)发 Sec-Fetch-Site,纯 http 的自定义主机名靠这个头兜底。
// BFF 侧校验见 lib/requestGuard.ts。

export const PORTAL_HEADER = "x-portal-request";

export function apiFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  headers.set(PORTAL_HEADER, "1");
  return fetch(input, { ...init, headers });
}
