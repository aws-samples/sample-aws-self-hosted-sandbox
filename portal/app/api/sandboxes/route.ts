import { callApi, toResponse } from "../_lib/client";
import { guarded, readJson } from "../_lib/guard";

// GET /api/sandboxes → 全租户总览(代理 GET /admin/sandboxes)
export const GET = guarded(async () => {
  return toResponse(await callApi("/admin/sandboxes"));
});

// POST /api/sandboxes → 创建沙盒(代理 POST /sandboxes)
export const POST = guarded(async (req) => {
  const parsed = await readJson(req);
  if ("error" in parsed) return parsed.error;
  return toResponse(
    await callApi("/sandboxes", { method: "POST", body: parsed.body, timeoutMs: 60_000 }),
  );
});
