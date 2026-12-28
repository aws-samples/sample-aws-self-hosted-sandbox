import { callApi, toResponse } from "../_lib/client";
import { guarded } from "../_lib/guard";

// GET /api/nodes → 代理 GET /admin/nodes(活节点水位)
export const GET = guarded(async () => {
  return toResponse(await callApi("/admin/nodes"));
});
