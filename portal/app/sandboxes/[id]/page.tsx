"use client";

import { useCallback, useEffect, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import Link from "next/link";
import { StatusBadge } from "@/components/StatusBadge";
import { Timeline } from "@/components/Timeline";
import { ApiResponseViewer } from "@/components/ApiResponseViewer";
import { ExposedServices } from "@/components/ExposedServices";
import { FileTransfer } from "@/components/FileTransfer";
import { fmtBytes, fmtMib, fmtSecs, fmtTime } from "@/lib/format";
import { demoWebCommand } from "@/lib/demoWeb";
import { newTermSecret, termServerCommand, terminalLaunchBlockReason, TERMINAL_PORT } from "@/lib/termServer";
import { fetchPreview } from "@/lib/preview";
import type { ApiCallResult, ClusterInfo, Sandbox, SandboxEvent } from "@/lib/types";
import { apiFetch } from "@/lib/apiFetch";
import { isSandboxId } from "@/lib/sandboxId";

function redactCmd(j: ApiCallResult): ApiCallResult {
  const body = j.body as Record<string, unknown> | null;
  if (body && typeof body === "object" && "cmd" in body) {
    return { ...j, body: { ...body, cmd: "<terminal launch command redacted>" } };
  }
  return j;
}

export default function SandboxDetailPage() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  // URL 里的 ID 不可信:格式不对就不轮询、不发任何 /api 请求(BFF 也会再校验一次)。
  const validId = isSandboxId(id);
  const [sb, setSb] = useState<Sandbox | null>(null);
  const [events, setEvents] = useState<SandboxEvent[]>([]);
  const [proxyBase, setProxyBase] = useState("");
  const [previewUrlTemplate, setPreviewUrlTemplate] = useState("");
  const [allowAllPorts, setAllowAllPorts] = useState(false);
  const [loading, setLoading] = useState(true);
  const [notFound, setNotFound] = useState(false);
  const [lastCall, setLastCall] = useState<ApiCallResult | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  // 集群信息(NLB hostname)只取一次,用于拼接端口暴露 URL。
  useEffect(() => {
    apiFetch("/api/cluster", { cache: "no-store" })
      .then((r) => r.json())
      .then((j) => {
        if (j?.ok && j.body) {
          const c = j.body as ClusterInfo;
          setProxyBase(c.proxy_base || "");
          setPreviewUrlTemplate(c.preview_url_template || "");
          setAllowAllPorts(!!c.allow_all_ports);
        }
      })
      .catch(() => {});
  }, []);

  const refresh = useCallback(async () => {
    if (!validId) {
      setNotFound(true);
      setLoading(false);
      return;
    }
    const [r1, r2] = await Promise.all([
      apiFetch(`/api/sandboxes/${id}`, { cache: "no-store" }).then((r) => r.json()),
      apiFetch(`/api/events?id=${id}&limit=50`, { cache: "no-store" }).then((r) => r.json()),
    ]);
    if (r1?.ok && r1.body) {
      setSb(r1.body as Sandbox);
      setNotFound(false);
    } else if (r1?.status === 404) {
      setNotFound(true);
    }
    if (r2?.ok && r2.body) setEvents((r2.body as { events: SandboxEvent[] }).events);
    setLoading(false);
  }, [id, validId]);

  useEffect(() => {
    refresh();
    if (!validId) return;
    const t = setInterval(refresh, 5000);
    return () => clearInterval(t);
  }, [refresh, validId]);


  const act = async (action: "suspend" | "resume" | "destroy" | "exec" | "demoweb" | "terminal") => {
    if (!validId) return;
    setBusy(action);
    try {
      let res: Response;
      if (action === "destroy") {
        res = await apiFetch(`/api/sandboxes/${id}`, { method: "DELETE" });
      } else if (action === "exec") {
        const cmd = window.prompt("要执行的命令:", "echo hello from sandbox");
        if (cmd === null) {
          setBusy(null);
          return;
        }
        res = await apiFetch(`/api/sandboxes/${id}/exec`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ cmd }),
        });
      } else if (action === "demoweb") {
        // 在 guest 里一键起一个好看的演示页,让暴露端口有内容可看。
        // 默认用第一个声明的端口,没声明则默认 8080。
        const port = sb?.services?.[0]?.port ?? 8080;
        res = await apiFetch(`/api/sandboxes/${id}/exec`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ cmd: demoWebCommand(id, port) }),
        });
      } else if (action === "terminal") {
        // 在 guest 内起 PTY-over-WebSocket 终端服务,起好后新标签打开(经端口暴露反代 + WS 透传)。
        // 一次性 secret + Origin 白名单:guest 终端服务只接受带该 secret 的、来自预览 origin 的 WS。
        const secret = newTermSecret();
        // 唯一权威的预览结果:控制面签发的 {url, isolated}(BFF 已规范化主机名),不用 /api/cluster 状态重建
        let termUrl: URL;
        let isolated = false;
        try {
          const preview = await fetchPreview(id, TERMINAL_PORT);
          isolated = preview.isolated;
          termUrl = new URL(preview.url, window.location.href);
        } catch (e) {
          setLastCall({ ok: false, status: 0, elapsed_ms: 0, method: "GET", path: "preview", body: null,
                        error: e instanceof Error ? e.message : String(e) });
          return;
        }
        const blocked = terminalLaunchBlockReason(termUrl.origin, {
          isolatedOrigin: isolated,
          allowSharedOrigin: process.env.NEXT_PUBLIC_TERMINAL_ALLOW_SHARED_ORIGIN === "1",
          allowPlaintext: process.env.NEXT_PUBLIC_TERMINAL_ALLOW_PLAINTEXT === "1",
        });
        if (blocked) {
          setLastCall({ ok: false, status: 0, elapsed_ms: 0, method: "-", path: "terminal", body: null, error: blocked });
          setBusy(null);
          return;
        }
        res = await apiFetch(`/api/sandboxes/${id}/exec`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ cmd: termServerCommand(secret, termUrl.origin, TERMINAL_PORT) }),
        });
        const j = (await res.json()) as ApiCallResult;
        // exec 响应会回显 cmd(含 secret),不能原样显示在页面上
        setLastCall(redactCmd(j));
        if (j.ok && (j.body as { rc?: number } | null)?.rc === 0) window.open(`${termUrl.href}#${secret}`, "_blank", "noreferrer");
        setBusy(null);
        return;
      } else {
        res = await apiFetch(`/api/sandboxes/${id}/${action}`, { method: "POST" });
      }
      const json = (await res.json()) as ApiCallResult;
      setLastCall(json);
      await refresh();
      if (action === "destroy" && json.ok) {
        setTimeout(() => router.push("/"), 800);
      }
    } finally {
      setBusy(null);
    }
  };

  if (loading) return <div className="spinner">加载中…</div>;
  if (notFound)
    return (
      <div>
        <Link href="/" className="dim">
          ← 返回 Dashboard
        </Link>
        <div className="empty">沙盒 {id} 不存在或已销毁。</div>
      </div>
    );

  return (
    <div>
      <Link href="/" className="dim" style={{ fontSize: 13 }}>
        ← 返回 Dashboard
      </Link>
      <div className="between" style={{ margin: "10px 0 20px" }}>
        <div className="row" style={{ alignItems: "center" }}>
          <h1 className="page-title mono" style={{ margin: 0 }}>
            {id}
          </h1>
          {sb ? <StatusBadge state={sb.state} /> : null}
        </div>
        <div className="btn-row">
          <button
            className="btn btn-sm btn-primary"
            disabled={!!busy || sb?.state !== "running"}
            title="在沙盒内起交互式终端并在新标签打开"
            onClick={() => act("terminal")}
          >
            {busy === "terminal" ? "…" : "打开终端"}
          </button>
          <button
            className="btn btn-sm btn-primary"
            disabled={!!busy || sb?.state !== "running"}
            title="在沙盒内一键起一个演示 web 页,便于展示端口暴露效果"
            onClick={() => act("demoweb")}
          >
            {busy === "demoweb" ? "…" : "启动 Demo Web"}
          </button>
          <button className="btn btn-sm" disabled={!!busy} onClick={() => act("exec")}>
            {busy === "exec" ? "…" : "Exec"}
          </button>
          <button className="btn btn-sm" disabled={!!busy} onClick={() => act("suspend")}>
            {busy === "suspend" ? "…" : "Suspend"}
          </button>
          <button className="btn btn-sm" disabled={!!busy} onClick={() => act("resume")}>
            {busy === "resume" ? "…" : "Resume"}
          </button>
          <button
            className="btn btn-sm btn-danger"
            disabled={!!busy}
            onClick={() => act("destroy")}
          >
            {busy === "destroy" ? "…" : "Destroy"}
          </button>
        </div>
      </div>

      <div className="row" style={{ alignItems: "flex-start" }}>
        {/* 左:record 详情 + 指标 */}
        <div style={{ flex: 1.4 }}>
          <div className="card">
            <div className="section-title" style={{ marginTop: 0 }}>
              配置
            </div>
            <dl className="kv">
              <dt>镜像</dt>
              <dd>{sb?.image || "—"}</dd>
              <dt>规格</dt>
              <dd>
                {sb?.cpu ?? "?"} vCPU · {fmtMib(sb?.mem_mib)}
              </dd>
              <dt>租户</dt>
              <dd>{sb?.tenant_id || "—"}</dd>
              <dt>节点</dt>
              <dd>{sb?.node || "—"}</dd>
              <dt>Guest IP</dt>
              <dd>{sb?.guest_ip || "—"}</dd>
              <dt>创建时间</dt>
              <dd>{fmtTime(sb?.created_at)}</dd>
              <dt>更新时间</dt>
              <dd>{fmtTime(sb?.updated_at)}</dd>
              {sb?.error ? (
                <>
                  <dt>错误</dt>
                  <dd style={{ color: "var(--red)" }}>{sb.error}</dd>
                </>
              ) : null}
            </dl>
          </div>

          <div className="card" style={{ marginTop: 14 }}>
            <div className="section-title" style={{ marginTop: 0 }}>
              性能指标
            </div>
            <dl className="kv">
              <dt>Resume 耗时</dt>
              <dd>{fmtSecs(sb?.restore_time_s)}</dd>
              <dt>Merge 耗时</dt>
              <dd>{fmtSecs(sb?.merge_time_s)}</dd>
              <dt>快照类型</dt>
              <dd>{sb?.snapshot_type || "—"}</dd>
              <dt>快照大小</dt>
              <dd>{fmtBytes(sb?.snapshot_size_bytes)}</dd>
              <dt>快照实际字节</dt>
              <dd>{fmtBytes(sb?.snapshot_actual_bytes)}</dd>
              <dt>快照耗时</dt>
              <dd>{fmtSecs(sb?.snapshot_create_time_s)}</dd>
            </dl>
          </div>

          <div className="card" style={{ marginTop: 14 }}>
            <div className="section-title" style={{ marginTop: 0 }}>
              公开服务(端口暴露)
            </div>
            <ExposedServices
              sid={id}
              services={sb?.services}
              proxyBase={proxyBase}
              previewUrlTemplate={previewUrlTemplate}
              running={sb?.state === "running"}
              allowAllPorts={allowAllPorts}
            />
          </div>

          <div className="card" style={{ marginTop: 14 }}>
            <div className="section-title" style={{ marginTop: 0 }}>
              文件传输
            </div>
            <FileTransfer sid={id} running={sb?.state === "running"} />
          </div>

          {lastCall ? (
            <div className="card" style={{ marginTop: 14 }}>
              <div className="section-title" style={{ marginTop: 0 }}>
                最近一次操作响应
              </div>
              <ApiResponseViewer result={lastCall} />
            </div>
          ) : null}
        </div>

        {/* 右:事件时间线 */}
        <div style={{ flex: 1 }}>
          <div className="section-title" style={{ marginTop: 0 }}>
            事件时间线
          </div>
          <div className="card">
            <Timeline events={events} />
          </div>
        </div>
      </div>
    </div>
  );
}
