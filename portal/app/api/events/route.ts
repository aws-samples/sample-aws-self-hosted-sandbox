import { callApi, toResponse } from "../_lib/client";
import { guarded, rejectBadId } from "../_lib/guard";

// GET /api/events?id=&limit= → 代理 GET /admin/events(事件时间线)
export const GET = guarded(async (req) => {
  const { searchParams } = new URL(req.url);
  const id = searchParams.get("id");
  // 只要带了 id 参数(哪怕为空)就必须合法;不带才走不过滤的全量查询。
  if (id !== null) {
    const bad = rejectBadId(id);
    if (bad) return bad;
  }
  const limit = searchParams.get("limit") || "100";
  const q = new URLSearchParams({ limit });
  if (id) q.set("id", id);
  return toResponse(await callApi(`/admin/events?${q.toString()}`));
});
