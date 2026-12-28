import { callApi, toResponse } from "../../_lib/client";
import { guarded, rejectBadId } from "../../_lib/guard";

// GET /api/sandboxes/{id} → 单沙盒详情
export const GET = guarded(async (
  _req,
  { params }: { params: Promise<{ id: string }> },
) => {
  const { id } = await params;
  const bad = rejectBadId(id);
  if (bad) return bad;
  return toResponse(await callApi(`/sandboxes/${id}`));
});

// DELETE /api/sandboxes/{id} → 销毁
export const DELETE = guarded(async (
  _req,
  { params }: { params: Promise<{ id: string }> },
) => {
  const { id } = await params;
  const bad = rejectBadId(id);
  if (bad) return bad;
  return toResponse(await callApi(`/sandboxes/${id}`, { method: "DELETE" }));
});
