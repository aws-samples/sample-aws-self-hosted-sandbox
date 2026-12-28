import { callApi, toResponse, API_URL } from "../_lib/client";
import { guarded } from "../_lib/guard";
import { previewBase } from "@/lib/previewBase";

// GET /api/cluster → 代理 GET /admin/cluster(NLB hostname 等,供拼接端口暴露 URL)
//
// 端口暴露 URL(/s/{id}/{port}/)由控制面提供,不在 Portal(:3000)上。
// 若集群没配 NLB(proxy_base 为空),浏览器无法用相对路径命中控制面 → 回退到
// SANDBOX_API_URL(本地 port-forward 的 http://localhost:18000,浏览器可直达),
// 让"打开终端 / Demo Web"链接指向正确的控制面。
// 预览页由租户代码控制,主机名必须与 Portal 的 cookie 域(127.0.0.1)不同 → previewBase() 改写为 localhost。
export const GET = guarded(async () => {
  const result = await callApi<{ proxy_base?: string }>("/admin/cluster");
  if (result.ok && result.body) {
    result.body.proxy_base = previewBase(result.body.proxy_base || API_URL, process.env.PORTAL_ALLOWED_HOSTS);
  }
  return toResponse(result);
});
