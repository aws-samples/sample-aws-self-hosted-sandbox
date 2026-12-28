import { callApi, toResponse } from "../../../_lib/client";
import { guarded, readJson, rejectBadId } from "../../../_lib/guard";

// GET  /api/sandboxes/{id}/files?path=  → 下载(返回 content_b64)
// PUT  /api/sandboxes/{id}/files?path=  → 上传(body: {content_b64})
// 均代理到控制面同名 endpoint(base64 over exec 落 guest 文件系统)。

export const GET = guarded(async (
  req,
  { params }: { params: Promise<{ id: string }> },
) => {
  const { id } = await params;
  const bad = rejectBadId(id);
  if (bad) return bad;
  const path = new URL(req.url).searchParams.get("path") || "";
  return toResponse(
    await callApi(`/sandboxes/${id}/files?path=${encodeURIComponent(path)}`, {
      timeoutMs: 60_000,
    }),
  );
});

export const PUT = guarded(async (
  req,
  { params }: { params: Promise<{ id: string }> },
) => {
  const { id } = await params;
  const bad = rejectBadId(id);
  if (bad) return bad;
  const path = new URL(req.url).searchParams.get("path") || "";
  const parsed = await readJson(req);
  if ("error" in parsed) return parsed.error;
  return toResponse(
    await callApi(`/sandboxes/${id}/files?path=${encodeURIComponent(path)}`, {
      method: "PUT",
      body: parsed.body,
      timeoutMs: 60_000,
    }),
  );
});
