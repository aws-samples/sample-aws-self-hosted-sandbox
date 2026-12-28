import { callApi, toResponse, API_URL } from "../../../_lib/client";
import { guarded, rejectBadId } from "../../../_lib/guard";
import { canonicalPreview } from "@/lib/previewBase";

// GET /api/sandboxes/{id}/preview?port=N → 代理 GET /sandboxes/{id}/preview?port=N
// 控制面按 (sid, port) 签发短期预览能力(Continuum #7)。返回体 {url, isolated, ...} 是唯一权威的
// 预览结果:这里只规范化主机名(预览主机须与 Portal cookie 主机不同),浏览器直接用它导航/启动终端。
export const GET = guarded(async (
  req,
  { params }: { params: Promise<{ id: string }> },
) => {
  const { id } = await params;
  const bad = rejectBadId(id);
  if (bad) return bad;
  const port = new URL(req.url).searchParams.get("port") || "";
  const result = await callApi<Record<string, unknown>>(
    `/sandboxes/${encodeURIComponent(id)}/preview?port=${encodeURIComponent(port)}`,
  );
  if (result.ok && result.body && typeof result.body === "object") {
    try {
      const c = canonicalPreview(result.body, API_URL, process.env.PORTAL_ALLOWED_HOSTS);
      // 成功响应体只含权威的 url / isolated(不回传 token、expires_at 等字段)
      result.body = { url: c.url, isolated: c.isolated };
    } catch (e) {
      return toResponse({
        ...result,
        ok: false,
        status: 502,
        body: null,
        error: `预览响应无效:${e instanceof Error ? e.message : String(e)}`,
      });
    }
  }
  return toResponse(result);
});
