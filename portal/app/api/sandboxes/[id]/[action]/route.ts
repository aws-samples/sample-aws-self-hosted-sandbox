import { callApi, toResponse } from "../../../_lib/client";
import { guarded, readJson, rejectBadId } from "../../../_lib/guard";

// POST /api/sandboxes/{id}/{action} → 代理 suspend / resume / exec
// exec 需要 body { cmd }; suspend/resume 无 body。
const ALLOWED = new Set(["suspend", "resume", "exec"]);

export const POST = guarded(async (
  req,
  { params }: { params: Promise<{ id: string; action: string }> },
) => {
  const { id, action } = await params;
  const bad = rejectBadId(id);
  if (bad) return bad;
  if (!ALLOWED.has(action)) {
    return Response.json(
      { ok: false, status: 400, error: `unsupported action: ${action}` },
      { status: 400 },
    );
  }
  let body: unknown;
  if (action === "exec") {
    const parsed = await readJson(req);
    if ("error" in parsed) return parsed.error;
    body = parsed.body;
  }
  // suspend/resume 是慢操作:suspend 要打全量快照落 EBS、resume 要合并快照恢复,
  // 真机可达数十秒。给足 90s 超时,避免 BFF 提前超时返回 null(后端其实仍在跑)。
  // exec 一般亚秒级,保持 30s。
  const timeoutMs = action === "exec" ? 30_000 : 90_000;
  return toResponse(
    await callApi(`/sandboxes/${id}/${action}`, { method: "POST", body, timeoutMs }),
  );
});
