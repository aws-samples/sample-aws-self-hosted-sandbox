import { callApi, toResponse } from "../_lib/client";
import { guarded } from "../_lib/guard";

// GET /api/stats → 代理 GET /admin/stats(汇总卡片数据)
export const GET = guarded(async () => {
  return toResponse(await callApi("/admin/stats"));
});
