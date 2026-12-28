import { callApi, toResponse } from "../_lib/client";
import { guarded } from "../_lib/guard";

// GET /api/images → 代理 GET /admin/images(可用镜像/rootfs 模板列表,供创建表单下拉)
export const GET = guarded(async () => {
  return toResponse(await callApi("/admin/images"));
});
