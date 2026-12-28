import { apiFetch } from "@/lib/apiFetch";

// 端口暴露预览 URL。
// - previewUrlTemplate 非空(控制面配置了 PREVIEW_DOMAIN):每沙盒独立 origin,
//   形如 https://{sid}-{port}.preview.example.com/。
// - 否则走共享 origin 的路径路由 {proxyBase}/s/{sid}/{port}/(proxyBase 为空则相对路径)。
// 鉴权开启时附 ?token=<能力>:能力由控制面按 (sid, port) 签发、短期有效(Continuum #7),
// 不是集群共享的 EXPOSE_TOKEN;首次访问会种 Cookie,后续子请求免带。
export function previewUrl(
  sid: string,
  port: number | string,
  proxyBase: string,
  previewUrlTemplate: string,
  capability = "",
): string {
  const base = previewUrlTemplate
    ? previewUrlTemplate.replace("{sid}", sid).replace("{port}", String(port))
    : `${proxyBase || ""}/s/${sid}/${port}/`;
  return capability ? `${base}?token=${encodeURIComponent(capability)}` : base;
}

export interface PreviewResult {
  url: string;
  isolated: boolean;
}

/**
 * 向控制面申请 (sid, port) 的预览。返回 BFF 规范化后的唯一权威结果 {url, isolated},
 * 不依赖单独获取的 /api/cluster 状态。失败(含控制面拒绝鉴权预览的配置提示)抛错。
 */
export async function fetchPreview(sid: string, port: number | string): Promise<PreviewResult> {
  const r = await apiFetch(`/api/sandboxes/${encodeURIComponent(sid)}/preview?port=${encodeURIComponent(String(port))}`, {
    cache: "no-store",
  });
  const j = (await r.json()) as {
    ok?: boolean;
    body?: { url?: string; isolated?: boolean; error?: string; hint?: string } | null;
    error?: string;
  };
  if (!j?.ok || !j.body || typeof j.body.url !== "string") {
    throw new Error(j?.body?.hint || j?.body?.error || j?.error || `preview request failed (${r.status})`);
  }
  return { url: j.body.url, isolated: j.body.isolated === true };
}

/** 先同步开空白窗口(避免异步后被拦截弹窗),拿到 URL 后再跳转。 */
export function openPreview(previewPromise: Promise<PreviewResult>): void {
  const w = window.open("about:blank", "_blank");
  if (w) w.opener = null;
  previewPromise
    .then(({ url: u }) => {
      if (w) w.location.href = u;
      else window.open(u, "_blank", "noreferrer");
    })
    .catch((e) => {
      if (w) w.close();
      window.alert(`打开预览失败:${e instanceof Error ? e.message : String(e)}`);
    });
}
