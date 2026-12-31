#!/usr/bin/env python3
"""
统一沙盒控制面 API — v2

后端为 FirecrackerDriver(裸 FC microVM + node-agent,支持 suspend/resume 快照)。
(历史上曾有可插拔的 Kata 后端,因无法快照/恢复、与 spot 疏散核心诉求不符,已移除。)

接口(对齐 Fly Machines API):
  POST   /sandboxes                    创建沙盒
  GET    /sandboxes                    列出(按 tenant_id 过滤)
  GET    /sandboxes/{id}               查单个
  GET    /sandboxes/{id}/wait          等待状态(长轮询)
  DELETE /sandboxes/{id}               销毁
  POST   /sandboxes/{id}/suspend       挂起 + 快照
  POST   /sandboxes/{id}/resume        从快照恢复
  POST   /sandboxes/{id}/exec          在沙盒内执行命令
  GET    /sandboxes/{id}/locate        定位 VMM(调试用)
  GET    /capabilities                 当前 driver 能力

运行:
  FC_NODES=10.0.1.5 python3 app.py
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import socket
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote_plus, urlparse

import boto3
from botocore.exceptions import ClientError

from sandbox_api import db
from sandbox_api import node_agent_auth
from sandbox_api import reply_budget
from sandbox_api.autosleep import AutoSleeper
from sandbox_api.crd import (
    CRDCreateOutcomeUnknown,
    FirecrackerSandboxStore,
    crd_control_enabled,
)
from sandbox_api.driver import (
    RETRYABLE_NODE_ERRORS,
    RetryableNodeError,
    SandboxSpec,
    ServiceSpec,
    UnsupportedOperation,
)
from sandbox_api.idle_detection import IdleDetector
from sandbox_api.observability import (
    RESUME_INFLIGHT,
    RESUME_QUEUE_WAIT,
    WAKE_RPC_DURATION,
    finish_server_span,
    inject_trace_headers,
    log_event,
    metrics_payload,
    new_request_id,
    normalize_route,
    observed_operation,
    record_http,
    start_server_span,
    stale_loops,
)
from sandbox_api.reconcile import Reconciler
from sandbox_api.warm_pool import WarmPool

# ---------- driver(仅 Firecracker,抽象层已拍平)----------
# _DRIVER_NAME 仅作为写入 DynamoDB 记录的 driver 标签 + 暖池 GSI 分区键,固定 firecracker。
_DRIVER_NAME = "firecracker"
from sandbox_api.drivers.firecracker import FirecrackerDriver
_driver = FirecrackerDriver()

# 路线A:CRD 只接管生命周期 desired state;node-agent/Firecracker API 完全保留。
# 关闭开关时仍走原同步路径,可作为无数据迁移的快速回滚。
_CRD_CONTROL_ENABLED = crd_control_enabled()
_crd_store = FirecrackerSandboxStore() if _CRD_CONTROL_ENABLED else None
_warm_pool = WarmPool(_DRIVER_NAME, _driver)

# 旧模式由 API Pod 自己跑 reconcile/warm-pool/autosleep。CRD 模式下这些后台
# 职责全部移到 firecracker-operator,避免两个 lifecycle authority 同时操作 VM。
if not _CRD_CONTROL_ENABLED:
    _reconciler = Reconciler(_driver)
    _reconciler.start_loop()
    _warm_pool.start_replenish_loop(
        is_leader=lambda: _reconciler.is_leader
    )
else:
    _reconciler = None

LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8000"))

# 端口暴露:node-agent 端口 + 对外访问前缀(NLB 自带域名,由部署注入)。
# NLB_HOSTNAME 供 Portal 拼接可点击 URL(如 http://<nlb>/s/<sid>/<port>/);未配置则前端回退相对路径。
NODE_AGENT_PORT = int(os.environ.get("NODE_AGENT_PORT", "8002"))
NLB_HOSTNAME    = os.environ.get("NLB_HOSTNAME", "")
# 任意端口暴露:默认 True —— 用户在沙盒内起在任何端口的服务都可经 /s/{id}/{port}/ 访问,
# 无需 create 时预先声明(对齐 E2B/Fly"想暴露什么端口都行"的体验)。
# 设为 0/false 则退回"仅 services 声明端口可暴露"的白名单模式(更安全,适合多租户生产)。
ALLOW_ALL_PORTS = os.environ.get("ALLOW_ALL_PORTS", "1").lower() in ("1", "true")
# 网关拒绝代理的端口。7681 永远保留:旧版 Portal 在 guest 内起的无鉴权 root PTY 终端监听该端口
# (Continuum #4),已部署/已休眠恢复的 guest 里可能仍在运行;新版终端改用 7682 + 鉴权。
# PROXY_DENY_PORTS(逗号分隔)只能在此基础上追加;非数字或越界(1-65535)直接启动报错(fail-closed)。
LEGACY_TERMINAL_PORT = 7681


def _parse_deny_ports(raw: str) -> frozenset[int]:
    ports = {LEGACY_TERMINAL_PORT}
    for item in raw.replace(" ", "").split(","):
        if not item:
            continue
        port = int(item)
        if not 1 <= port <= 65535:
            raise ValueError(f"PROXY_DENY_PORTS: port out of range: {item}")
        ports.add(port)
    return frozenset(ports)


PROXY_DENY_PORTS = _parse_deny_ports(os.environ.get("PROXY_DENY_PORTS", ""))


def _parse_proxy_base(raw: str) -> str:
    """PROXY_BASE_URL:Portal 拼端口暴露链接用的前缀。只接受 https://host[:port] 或回环 http,
    其余直接启动报错 —— 避免 secret/终端流量经非回环明文入口传输。"""
    v = raw.strip().rstrip("/")
    if not v:
        return ""
    u = urlparse(v)
    ok_shape = u.hostname and not u.path and not u.query and not u.fragment and not u.username
    if ok_shape and (u.scheme == "https" or
                     (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"))):
        return v
    raise ValueError("PROXY_BASE_URL must be https://host[:port] (or http on loopback)")


PROXY_BASE_URL = _parse_proxy_base(os.environ.get("PROXY_BASE_URL", ""))

# 端口暴露鉴权(#5):EXPOSE_TOKEN 非空时,访问 /s/{id}/{port}/ 必须带该 token
# (query ?token=xxx 或 Cookie sbx_token=xxx 或 Header X-Sbx-Token)。首次带 query token
# 访问会种 Cookie,之后浏览器内的子请求(JS/CSS/API)自动带 Cookie 免重复。
# 留空(默认)= 公开可达(demo)。生产多租户应设置它,给每个 demo 链接附 ?token=。
EXPOSE_TOKEN = os.environ.get("EXPOSE_TOKEN", "")
# /s/ 反代回写响应:不整体缓冲,按块流式转发;响应体上限与整次请求总时限(上游含不可信 guest 内容)。
MAX_PROXY_RESPONSE_BYTES = int(os.environ.get("MAX_PROXY_RESPONSE_BYTES", str(1024 * 1024 * 1024)))
PROXY_RESPONSE_DEADLINE_S = float(os.environ.get("PROXY_RESPONSE_DEADLINE_S", "900"))
PROXY_STREAM_CHUNK = 64 * 1024
# HTTP/1.0 客户端无法识别长度未知(close 定界)响应的截断:先有界缓冲读完再带 Content-Length 回写,
# 超出此上限或总时限则回 502,绝不把被截断的响应当成功发出。
PROXY_HTTP10_SPOOL_BYTES = int(os.environ.get("PROXY_HTTP10_SPOOL_BYTES", str(4 * 1024 * 1024)))
# 总时限覆盖:连上游、发请求、收响应头与响应体、向客户端写响应头与响应体(每次写都用剩余时限);
# 不含此前读取客户端请求体(另有 body 上限与 socket 超时),也不含 101 之后的 WebSocket 隧道。

# 预览来源隔离(Continuum #7):默认所有沙盒的 /s/ 预览共用控制面一个 origin,
# 因此网关只放行白名单响应头、把 guest 的 Set-Cookie 收窄到本沙盒路径并加命名空间前缀
# (请求方向只转发本沙盒命名空间内的 Cookie),浏览器发起的 WebSocket 握手不带任何环境凭证,并附加
# CSP sandbox(页面成为 opaque origin,读不到同源其他沙盒的 DOM/Cookie/storage/响应)、
# COOP、frame-ancestors 等隔离头。
# PREVIEW_DOMAIN 非空 → 启用每沙盒独立 origin:{sid}-{port}.{PREVIEW_DOMAIN}
# (需通配 DNS/证书指向控制面;PREVIEW_DOMAIN 必须是公共后缀边界(列入 Public Suffix List)
#  或每个沙盒用独立的可注册站点,否则 guest JS 可给父域种 Cookie,影响兄弟沙盒)。
# 此时 /s/{sid}/{port}/ 会 308 跳转到对应子域名,预览子域名上只服务反代、绝不服务 API。
PREVIEW_DOMAIN = os.environ.get("PREVIEW_DOMAIN", "").strip().strip(".").lower()
PREVIEW_SCHEME = os.environ.get("PREVIEW_SCHEME", "https").strip().lower() or "https"
# 额外的预览 Content-Security-Policy,作为第二条 CSP 头追加(只会更严);
# 隔离所需的 CSP(见 _preview_security_headers)始终单独下发,不能被它去掉。
PREVIEW_CSP = os.environ.get("PREVIEW_CSP")
# 运维方明确断言 PREVIEW_DOMAIN 是公共后缀边界(已列入 Public Suffix List,兄弟子域名不能给父域种
# Cookie)后才设为 1。只有此时才去掉 CSP sandbox、放行 guest CORS、按 Origin 校验 WebSocket;
# 未断言则 fail closed:独立域名下仍保留 CSP sandbox(页面为 opaque origin)。
PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX = os.environ.get(
    "PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX", "").lower() in ("1", "true")
# 预览访问能力(capability)有效期:EXPOSE_TOKEN 启用时,浏览器 URL / Cookie 里只放绑定
# (sid, port) 的短期 HMAC 能力,不放集群共享的 EXPOSE_TOKEN(guest 页面可读 URL)。
PREVIEW_CAP_TTL_S = int(os.environ.get("PREVIEW_CAP_TTL_S", str(8 * 3600)))

# ---------- 自动休眠 / 唤醒(auto-sleep / auto-wake,对齐 fly.io)----------
# 没流量 → 自动 sleep(打快照释放 RAM,进独立状态 slept);来请求 → 网关层透明 resume。
# 与手动 /suspend 严格区分:手动挂起标 suspended,网关【不会】自动唤醒它;只有自动休眠
# 的 slept 会被 /s/{id}/{port}/ 请求触发唤醒。opt-in:仅对声明了 autostop/autostart 的
# 沙盒生效(见 _autostop_enabled / _autostart_enabled),默认关,符合"显式开"。
AUTO_SLEEP_ENABLED   = os.environ.get("AUTO_SLEEP_ENABLED", "1").lower() in ("1", "true")
AUTO_WAKE_TIMEOUT_S  = int(os.environ.get("AUTO_WAKE_TIMEOUT_S", "30"))  # 网关唤醒等待上限
CRD_API_WAIT_S       = int(os.environ.get("CRD_API_WAIT_S", "700"))
CRD_DELETE_WAIT_S    = int(os.environ.get("CRD_DELETE_WAIT_S", "120"))

# ---------- 认证 ----------
# API_KEYS: 逗号分隔的 "key:tenant_id" 列表(或裸 "key",等价于 "key:default")。
#   - 只有冒号前的 key 部分是 Bearer token;客户端只发 key,**不发** ":tenant_id"。
#   - tenant_id 为 "default"(含裸 key)的 key 是 admin:可跨租户 + 访问 /admin/*。
#   - 空 key / 空 tenant / 同一 key 绑定多个 tenant 的条目会被丢弃(fail closed)。
# 生产必须通过 K8s Secret 注入(见 terraform/stage2-control-plane/main.tf api-keys Secret)
# ALLOW_UNAUTHENTICATED=1 仅用于本地开发/测试,生产严禁设置
_ADMIN_TENANT = "default"
_ALLOW_UNAUTH = os.environ.get("ALLOW_UNAUTHENTICATED", "").lower() in ("1", "true")
# 无需认证的路径(健康检查)
_PUBLIC_PATHS = {"/", "/capabilities", "/livez", "/readyz", "/metrics"}


def _valid_token_chars(tok: str) -> bool:
    """token 仅允许可见 ASCII(0x21-0x7E):无空白、无控制字符、无非 ASCII。"""
    return bool(tok) and all("\x21" <= c <= "\x7e" for c in tok)


def _parse_api_keys(raw: str) -> dict[str, str]:
    """解析 API_KEYS → {key: tenant_id}。只返回合法条目;原始 "key:tenant" 串绝不作为 token。"""
    import sys
    out: dict[str, str] = {}
    conflicted: set[str] = set()
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" in entry:
            k, t = (x.strip() for x in entry.split(":", 1))
        else:
            k, t = entry, _ADMIN_TENANT
        if not k or not t:
            print("[WARNING] API_KEYS: ignoring malformed entry (empty key or tenant)",
                  file=sys.stderr)
            continue
        if not _valid_token_chars(k):
            # key 只能由可见 ASCII 组成(无内部空白/控制字符),否则无法作为 Bearer token 无歧义传输
            print("[WARNING] API_KEYS: ignoring entry whose key has whitespace or "
                  "non-printable characters", file=sys.stderr)
            continue
        if k in out and out[k] != t:
            conflicted.add(k)
        out[k] = t
    for k in conflicted:
        print("[WARNING] API_KEYS: a key is bound to multiple tenants — key disabled",
              file=sys.stderr)
        del out[k]
    return out


# API_KEY → tenant_id 映射;_API_KEYS 仅由解析出的 key 部分构成
_KEY_TENANT: dict[str, str] = _parse_api_keys(os.environ.get("API_KEYS", ""))
_API_KEYS: set[str] = set(_KEY_TENANT)


_HTTP_OWS = " \t"  # RFC 9110 OWS:仅空格与水平制表符


def _bearer_token(handler: "Handler") -> str:
    """解析 "Authorization: Bearer <token>"。任何歧义一律视为无 token:
    - 多个 Authorization 头 → 拒绝(不取第一个);
    - 仅剥离 HTTP OWS(空格/制表符),不剥离其他空白;
    - token 含内部空白、控制字符或非 ASCII → 拒绝。"""
    values = handler.headers.get_all("Authorization") or []
    if len(values) != 1:
        return ""
    auth = values[0].strip(_HTTP_OWS)
    scheme, sep, token = auth.partition(" ")
    if not sep or scheme.lower() != "bearer":
        return ""
    token = token.strip(_HTTP_OWS)
    if not _valid_token_chars(token):
        return ""
    return token


def _lookup_tenant(token: str) -> str | None:
    """常量时间比较所有已配置 key(不提前退出),返回绑定的 tenant 或 None。"""
    if not token:
        return None
    tok = token.encode()
    found: str | None = None
    for k in _API_KEYS:
        if hmac.compare_digest(tok, k.encode()):
            found = _KEY_TENANT.get(k)
    return found


def _token_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _get_caller_tenant(handler: "Handler") -> str | None:
    """从 Authorization header 解析调用方 tenant_id。未认证 / 无效 token 返回 None。"""
    return _lookup_tenant(_bearer_token(handler))


def _caller_is_admin(caller_tenant: str | None) -> bool:
    """admin = 显式配置为 default 租户的 key;无 token 仅在 ALLOW_UNAUTHENTICATED 开发模式下视为 admin。"""
    if caller_tenant is None:
        return _ALLOW_UNAUTH
    return caller_tenant == _ADMIN_TENANT


# 启动时警告（不阻断，让 _check_auth 在请求时失败）
if not _API_KEYS and not _ALLOW_UNAUTH:
    import sys
    print("[WARNING] API_KEYS not set and ALLOW_UNAUTHENTICATED!=1 — "
          "all protected endpoints will return 503 until API_KEYS is configured", file=sys.stderr)


def _check_auth(handler: "Handler") -> bool:
    """返回 True 表示通过;False 表示已发送 401 响应。"""
    path = urlparse(handler.path).path
    if path in _PUBLIC_PATHS:
        return True
    if _ALLOW_UNAUTH:
        # 仅限本地开发/测试 —— 生产严禁
        return True
    if not _API_KEYS:
        # API_KEYS 未配置且未显式允许无鉴权 → 拒绝，强制安全失败
        handler._send(503, {
            "error": "control plane not configured",
            "hint": "Set API_KEYS env var (K8s Secret) before exposing this service",
        })
        return False
    if _get_caller_tenant(handler) is not None:
        return True
    handler._send(401, {"error": "unauthorized", "hint": "Authorization: Bearer <api_key>"})
    return False


# ---------- 自动休眠 / 唤醒 辅助 ----------

def _persist_activity(sid: str) -> None:
    db.force_update(sid, {"last_active_at": db._utcnow()})


_idle_detector = IdleDetector(_persist_activity)


def _touch_activity(sid: str, *, force: bool = False) -> None:
    _idle_detector.touch(sid, force=force)


def _autostop_enabled(record: dict) -> bool:
    """该沙盒是否开启自动休眠(Fly 语义)。任一 service.autostop 为真,或 meta.auto_sleep 为真。
    默认关(opt-in):无声明则不自动休眠。"""
    if any(s.get("autostop") for s in record.get("services", [])):
        return True
    return bool((record.get("meta") or {}).get("auto_sleep"))


def _autostart_enabled(record: dict) -> bool:
    """该沙盒是否允许网关透明唤醒(Fly 语义)。任一 service.autostart 为真,或 meta.auto_wake 为真。
    默认关(opt-in):无声明则网关不自动唤醒(维持 409)。"""
    if any(s.get("autostart") for s in record.get("services", [])):
        return True
    return bool((record.get("meta") or {}).get("auto_wake"))


# ---------- CRD lifecycle bridge ----------

def _wait_record_states(
    sid: str,
    states: set[str],
    timeout_s: int,
) -> dict | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        record = db.get(sid)
        if record is None or record.get("state") in states:
            return record
        time.sleep(0.25)  # nosemgrep: arbitrary-sleep -- 等 Operator 收敛
    return db.get(sid)


def _ensure_crd(record: dict) -> None:
    if _crd_store is None:
        raise RuntimeError("CRD lifecycle control is not initialized")
    _crd_store.ensure(record)


def _request_crd_state(
    record: dict,
    desired_state: str,
    *,
    suspend_reason: str = "",
) -> str:
    _ensure_crd(record)
    operation_id = uuid.uuid4().hex
    _crd_store.request_state(
        record["id"],
        desired_state,
        operation_id,
        suspend_reason=suspend_reason,
    )
    return operation_id


def _retry_matches(record: dict, operation_id: str) -> bool:
    """Operator 是否已给出本操作的类型化可重试结果(见 fc_operator._retry_later / _retry_key)。
    create 没有 operationId,其结果以 "generation:N" 为键。"""
    key = str(record.get("retry_operation_id", "") or "")
    if not key:
        return False
    return key == operation_id if operation_id else key.startswith("generation:")


def _crd_transition_result(
    sid: str,
    success_states: set[str],
    timeout_s: int = CRD_API_WAIT_S,
    operation_id: str = "",
) -> tuple[int, dict]:
    deadline = time.monotonic() + timeout_s
    record: dict | None = None
    while time.monotonic() < deadline:
        record = db.get(sid)
        if record is None:
            break
        if record.get("state") in success_states | {"failed"}:
            break
        if (
            operation_id
            and record.get("failed_operation_id") == operation_id
        ):
            break
        if _retry_matches(record, operation_id):
            break  # Operator 已给出本操作的类型化可重试结果(见 _retry_later)
        time.sleep(0.25)  # nosemgrep: arbitrary-sleep -- 等 Operator 收敛
    if record is None:
        return 404, {"error": "not found"}
    if record.get("state") in success_states:
        return 200, record
    if _retry_matches(record, operation_id):
        reason = str(record.get("retry_reason", ""))
        status = next(
            (code for (code, r) in RETRYABLE_NODE_ERRORS if r == reason), 409
        )
        try:
            retry_after = max(0, round(
                float(record.get("retry_not_before", 0) or 0) - time.time(), 1))
        except (TypeError, ValueError):
            retry_after = 0
        return status, {
            "error": str(record.get("error", "")),
            "id": sid,
            "reason": reason,
            "state": record.get("state"),
            "retry_after_s": retry_after,
            # Operator 会在退避后自动重试;客户端按 id 轮询即可,不要重复 create/resume。
            "retrying": True,
        }
    if record.get("state") == "failed" or (
        operation_id
        and record.get("failed_operation_id") == operation_id
    ):
        return 500, record
    return 504, {
        "error": "operator reconciliation timeout",
        "id": sid,
        "current_state": record.get("state"),
    }


# ---------- 业务逻辑 ----------

# ---------- M2:受保护池 / 抢占池放置策略 ----------
# 池分离把承载沙盒的节点分成两类:
#   protected —— on-demand,不会被回收。活跃/交互沙盒放这里,避免 spot 抢占中断用户。
#   spot      —— 抢占实例,便宜但随时可能被回收。空闲/可疏散沙盒放这里省成本。
# 放置为【软约束】:目标池无活节点时 driver 会回退跨池放置(有胜于无)。
# 默认新建沙盒 → protected(刚创建通常紧接着交互/装环境,不该被抢占打断);
# 可用 DEFAULT_CREATE_POOL 改默认,或请求体 pool / meta.pool 显式指定。
# 节点池归属由 node-agent 经 IMDS instance-life-cycle 自证并上报心跳(见 node-agent/_detect_pool)。
DEFAULT_CREATE_POOL = os.environ.get("DEFAULT_CREATE_POOL", "protected").strip().lower()
# 总开关:关掉(0)则 pool 一律 None(不限池,回到原行为),便于单池集群或回滚。
POOL_PLACEMENT_ENABLED = os.environ.get("POOL_PLACEMENT_ENABLED", "1").lower() in ("1", "true")


def _placement_pool(body: dict, spec: "SandboxSpec") -> str | None:
    """决定新建沙盒的目标池。返回 "spot"/"protected",或 None(不限池)。
    优先级:请求体 pool > meta.pool > DEFAULT_CREATE_POOL。非法值回退默认池(默认也非法则 None)。"""
    if not POOL_PLACEMENT_ENABLED:
        return None
    explicit = body.get("pool") or (spec.meta or {}).get("pool")
    cand = str(explicit or DEFAULT_CREATE_POOL or "").strip().lower()
    if cand in ("spot", "protected"):
        return cand
    dflt = str(DEFAULT_CREATE_POOL or "").strip().lower()
    return dflt if dflt in ("spot", "protected") else None


@observed_operation("create")
def create_sandbox(body: dict, caller_tenant: str | None = None) -> tuple[int, dict]:
    # 租户归属:非 admin 一律使用调用方租户;body.tenant_id 与之不符 → 403。
    # admin / 开发模式可代任意租户创建(缺省 default)。
    requested_tenant = body.get("tenant_id")
    if _caller_is_admin(caller_tenant):
        tenant_id = requested_tenant or _ADMIN_TENANT
    elif caller_tenant is None:
        return 401, {"error": "unauthorized", "hint": "Authorization: Bearer <api_key>"}
    else:
        if requested_tenant not in (None, "", caller_tenant):
            return 403, {"error": "forbidden",
                         "hint": "tenant_id must match the tenant bound to the API key"}
        tenant_id = caller_tenant

    idem_key = body.get("idempotency_key")
    if idem_key:
        existing = db.get_by_idempotency_key(idem_key)
        if existing:
            # 只有记录归属与本次创建的目标租户一致才算重放(admin 代建也一样);
            # 否则不回显对方记录。
            if existing.get("tenant_id", _ADMIN_TENANT) != tenant_id:
                return 409, {"error": "idempotency_key already in use"}
            return 200, existing

    spec = SandboxSpec(
        image    = body.get("image", os.environ.get("SANDBOX_IMAGE", "")),
        cpu      = int(body.get("cpu", 2)),
        mem_mib  = int(body.get("mem_mib", 4096)),
        env      = body.get("env", {}),
        services = [ServiceSpec(**s) for s in body.get("services", [])],
        meta     = body.get("meta", {}),
    )
    sid       = uuid.uuid4().hex[:8]
    pool      = _placement_pool(body, spec)   # M2:目标池(protected/spot/None)

    record: dict = {
        "id":               sid,
        "tenant_id":        tenant_id,
        "state":            "creating",
        "driver":           _DRIVER_NAME,
        "image":            spec.image,
        "cpu":              spec.cpu,
        "mem_mib":          spec.mem_mib,
        "env":              spec.env,
        # M2:期望池(记录供观测;实际落点见 driver 返回的 node)。
        "pool":             pool or "",
        "created_at":       db._utcnow(),
        "updated_at":       db._utcnow(),
        # 自动休眠用:最后活跃时刻。初始 = 创建时刻;之后由 proxy/exec 热路径 _touch_activity 刷新。
        "last_active_at":   db._utcnow(),
        "meta":             spec.meta,
        # 声明要暴露的服务端口 —— 供端口暴露反代(/s/{id}/{port})校验"该端口是否允许对外"。
        "services":         [{"port": s.port, "protocol": s.protocol,
                             "autostop": s.autostop, "autostart": s.autostart}
                            for s in spec.services],
    }
    if idem_key:
        record["idempotency_key"] = idem_key

    db.put(record)

    if _CRD_CONTROL_ENABLED:
        try:
            assert _crd_store is not None
            _crd_store.create_confirmed(record)
            code, result = _crd_transition_result(
                sid, {"running"}, CRD_API_WAIT_S
            )
            if result.get("retrying"):
                # 沙盒已受理,Operator 退避后会继续创建:202 + id(重复 create 会多建一个)。
                return 202, result
            return (201 if code == 200 else code), result
        except CRDCreateOutcomeUnknown as e:
            # The Kubernetes write may already have committed. Keep the DDB
            # projection so the operator and caller have a stable id to
            # reconcile instead of silently creating an untracked microVM.
            return 503, {
                "error": str(e),
                "id": sid,
                "current_state": "creating",
                "retryable": True,
            }
        except Exception as e:
            # create_confirmed only reaches this branch after a successful GET
            # proved that no CR exists. Delete the projection so an
            # idempotency key can safely retry.
            try:
                db.delete(sid)
            except Exception:
                pass
            return 500, {"error": str(e)}

    try:
        # 先尝试从暖池 resume(FC 模式 ~7ms);失败或不支持则冷建。
        # 暖池预热的是默认(min)rootfs;若请求了非默认 image,暖池的快照不匹配 →
        # 跳过暖池直接冷建,才会走 op_create 的模板选择(CoW 对应 rootfs-{name}.ext4)。
        from sandbox_api.drivers.firecracker import (
            normalize_image,
            requested_placement_group,
        )
        wants_default = normalize_image(spec.image) == "min"
        placement_group = requested_placement_group(spec)
        # 暖池条目带明确 protected/spot 归属，只在请求池匹配时 claim；
        # spot 请求不会误拿 protected 预热 VM。显式恢复组的请求跳过通用
        # 暖池，因为暖池条目没有恢复组归属，不能证明位于目标组。
        use_warm = (
            wants_default
            and placement_group is None
            and _warm_pool.can_claim(pool)
        )
        claimed = _warm_pool.claim(sid, spec, pool=pool) if use_warm else False
        if not claimed:
            driver_fields = _driver.create(sid, spec, pool=pool)
            db.force_update(sid, {**driver_fields, "state": "running"})
        db.write_event(sid, "created", "creating")
        # 方案C:create 成功后异步打一次 Full base 快照(供后续 Diff 疏散),不阻塞 create 返回。
        _maybe_snapshot_base_async(sid)
        return 201, db.get(sid)
    except RetryableNodeError as e:
        if e.keeps_record:
            # 暖池 claim 清理未确认:占位记录里的 journal(目标节点 / tap)必须保留,不能删。
            return e.http_status, {"error": str(e), "reason": e.reason, "id": sid,
                                   "retryable": True,
                                   "hint": "sandbox is held in 'creating' with its warm-claim "
                                           "journal; DELETE it to clean up the target node "
                                           "before creating again"}
        # 节点侧什么都没留下(预留已回滚):删占位记录,客户端可直接重试 create。
        try:
            db.delete(sid)
        except Exception:
            pass
        return e.http_status, {"error": str(e), "reason": e.reason}
    except Exception as e:
        try:
            db.force_update(sid, {"state": "failed", "error": str(e)})
        except Exception:
            pass
        return 500, {"error": str(e)}


# 方案C:是否在 create 后自动打 base(Diff 前提)。默认开启;可用 AUTO_SNAPSHOT_BASE=0 关闭。
_AUTO_BASE = os.environ.get("AUTO_SNAPSHOT_BASE", "1").lower() in ("1", "true")
# base 是 Full 快照(写 2GB),多个并发会打满状态 EBS 带宽 → 每个都变慢、guest 冻结更久。
# 用信号量限制【同时进行的 base 数】,避免 50 个 base 同时打把 EBS 撑爆(实测会拖到 ~200s/个)。
import threading as _threading
_BASE_CONCURRENCY = int(os.environ.get("BASE_SNAPSHOT_CONCURRENCY", "2"))
_BASE_SEM = _threading.Semaphore(_BASE_CONCURRENCY)

# 方案C:resume 侧限流。跨机疏散后在新节点批量 resume,每个都要把 base+diff 合并成
# 完整内存镜像(~base 大小的读 + 写,单个 ~1.5GB×2 I/O)。50 个同时 resume 会打满
# 单块状态 EBS 带宽 → 每个 merge 从 ~6s 恶化到 ~25s,墙钟不降反噪、易触发超时误判。
# 实测(单块 1000MB/s gp3,50 个 1.5G):并发 6→墙钟 63s;并发 15→33s(单个~9s);
# 并发 47→33s 但单个恶化到 25s。带宽在 ~15 并发饱和,超过纯属徒增单个延迟。
# 故限流到 ~12:墙钟接近最优且留 headroom。0 → 不限流。
_RESUME_CONCURRENCY = int(os.environ.get("RESUME_CONCURRENCY", "12"))
_RESUME_SEM = _threading.Semaphore(_RESUME_CONCURRENCY) if _RESUME_CONCURRENCY > 0 else None


def _maybe_snapshot_base_async(sid: str) -> None:
    """后台线程给 sandbox 打 Full base 快照(方案C Diff 前提)。off 关键路径,失败不影响 create。
    用信号量限制并发,避免多个 base Full 同时打满状态 EBS 带宽。"""
    snap_base = getattr(_driver, "snapshot_base", None)
    if not _AUTO_BASE or snap_base is None:
        return

    def _do():
        try:
            import time as _t
            _t.sleep(float(os.environ.get("BASE_SNAPSHOT_DELAY_S", "20")))  # 等 guest boot 稳定
            with _BASE_SEM:  # 限流:同时最多 _BASE_CONCURRENCY 个 base 在打
                rec = db.get(sid)
                if rec and rec.get("state") == "running":
                    info = snap_base(sid, rec)
                    db.write_event(sid, "base_snapshot", "running", info)
        except Exception as exc:
            log_event(
                "error", "base_snapshot_failed",
                sandbox_id=sid, error_type=type(exc).__name__,
            )  # base 失败 → 疏散时降级 Full,不阻断

    _threading.Thread(target=_do, daemon=True).start()


class _InternalCaller:
    """控制面内部调用方标识(非租户,非 str)。API key 解析只会产出 str 或 None,
    因此外部请求永远无法得到该身份;只能由控制面代码显式传入。"""

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"<internal caller {self.name}>"


# 网关自动唤醒专用身份:仅由 _ensure_awake 使用,而 _ensure_awake 只在
# resolve_proxy_target 中、即预览访问已通过网关校验(EXPOSE_TOKEN / 端口策略)之后调用。
_GATEWAY_WAKE = _InternalCaller("gateway-auto-wake")


def _check_tenant_access(record: dict, caller_tenant) -> tuple[int, dict] | None:
    """
    校验调用方是否有权操作该沙盒。
    返回 None 表示允许；返回 (code, body) 表示拒绝。
    caller_tenant=None(无有效 token)仅在 ALLOW_UNAUTHENTICATED=1 开发模式下放行,否则拒绝。
    caller_tenant 为 _GATEWAY_WAKE(内部网关唤醒)时放行。
    """
    if caller_tenant is _GATEWAY_WAKE:
        return None
    if caller_tenant is None:
        if _ALLOW_UNAUTH:
            return None  # 无鉴权开发模式
        return 401, {"error": "unauthorized", "hint": "Authorization: Bearer <api_key>"}
    if _caller_is_admin(caller_tenant):
        return None  # admin(default)key 可跨租户
    sandbox_tenant = record.get("tenant_id", _ADMIN_TENANT)
    if sandbox_tenant != caller_tenant:
        return 403, {"error": "forbidden", "hint": "sandbox belongs to a different tenant"}
    return None


# ---------- 只读聚合视图(portal Dashboard 用)----------
# 现有对外 API 只能按单租户列表,SaaS 全局总览拿不到跨租户聚合视图。
# 这些数据都在 DynamoDB 里(db.py 已有 list_by_states / list_active_nodes / count_warm),
# 这里仅把它们暴露成只读 GET。均要求 admin(default)key,不改任何写路径。
# 覆盖沙盒的全部生命周期状态(含暖池/对账态),供总览表格与计数卡片。
_ALL_STATES = [
    "creating", "running", "suspending", "suspended", "slept", "resuming",
    "destroying", "failed", "warm", "orphaned", "needs_reschedule",
]


def _require_admin(handler: "Handler") -> bool:
    """聚合视图仅限 admin(default key)。返回 True 放行;False 表示已发送 403。
    无鉴权开发模式(ALLOW_UNAUTHENTICATED=1 且无 token)下放行,便于本地 portal 联调。"""
    if _caller_is_admin(_get_caller_tenant(handler)):
        return True
    handler._send(403, {"error": "forbidden", "hint": "admin (default) API key required"})
    return False


def admin_sandboxes() -> tuple[int, dict]:
    """全租户沙盒列表(供总览表格)。"""
    return 200, {"sandboxes": db.list_by_states(_ALL_STATES)}


def admin_nodes() -> tuple[int, dict]:
    """当前活节点(free_mem_mib / vm_count / last_seen / labels)。"""
    return 200, {"nodes": db.list_active_nodes()}


def admin_events(sandbox_id: str | None, limit: int) -> tuple[int, dict]:
    """事件时间线;sandbox_id 为空则返回全局时间线。"""
    return 200, {"events": db.list_events(sandbox_id, limit)}


def admin_images() -> tuple[int, dict]:
    """可用镜像/rootfs 模板列表(供 Portal 创建表单下拉)。"""
    from sandbox_api.drivers.firecracker import available_images
    imgs = available_images()
    # 附带简短说明,web 预设自带站点
    desc = {
        "min": "基础镜像(python + sshd + exec agent),无预置服务",
        "web": "自带 demo 站点,开机自起 :80 —— 端口暴露打开即见页面",
    }
    return 200, {"images": [{"name": n, "desc": desc.get(n, "")} for n in imgs]}


def admin_cluster() -> tuple[int, dict]:
    """集群级信息,供 Portal 拼接端口暴露 URL。"""
    return 200, {
        "nlb_hostname": NLB_HOSTNAME,
        # 端口暴露访问前缀:{prefix}/s/{sid}/{port}/。优先用已校验的 PROXY_BASE_URL(https/回环);
        # 否则沿用 NLB 明文入口(Portal 不会经非回环明文入口打开终端);都未配置时前端用相对路径。
        "proxy_base": PROXY_BASE_URL or (f"http://{NLB_HOSTNAME}" if NLB_HOSTNAME else ""),
        # 每沙盒独立预览 origin(PREVIEW_DOMAIN):非空时前端用它替换 {sid}/{port} 拼 URL。
        "preview_url_template": (f"{PREVIEW_SCHEME}://{{sid}}-{{port}}.{PREVIEW_DOMAIN}/"
                                 if PREVIEW_DOMAIN else ""),
        # 任意端口模式:前端据此提供"输入任意端口打开"的入口,而非只列 declared 端口。
        "allow_all_ports": ALLOW_ALL_PORTS,
        # 预览页是否完全隔离(独立 origin + 已断言 PSL);否则预览页是 CSP sandbox 的 opaque origin。
        "preview_isolated": _preview_fully_isolated(),
        # 端口暴露鉴权是否启用。集群共享的 EXPOSE_TOKEN 不再下发给浏览器:预览链接改由
        # GET /sandboxes/{id}/preview?port= 签发绑定 (sid, port) 的短期能力(Continuum #7)。
        "expose_auth": bool(EXPOSE_TOKEN),
    }


def admin_stats() -> tuple[int, dict]:
    """汇总卡片:各 state 计数、节点数、集群总/空闲内存、暖池水位。"""
    sandboxes = db.list_by_states(_ALL_STATES)
    nodes     = db.list_active_nodes()
    by_state: dict[str, int] = {}
    for s in sandboxes:
        st = s.get("state", "unknown")
        by_state[st] = by_state.get(st, 0) + 1
    free_mem_mib = sum(int(n.get("free_mem_mib", 0)) for n in nodes)
    vm_count     = sum(int(n.get("vm_count", 0)) for n in nodes)
    return 200, {
        "total_sandboxes": len(sandboxes),
        "by_state":        by_state,
        "node_count":      len(nodes),
        "cluster_free_mem_mib": free_mem_mib,
        "running_vm_count": vm_count,
        "warm_pool":       db.count_warm(_DRIVER_NAME),
        "driver":          _DRIVER_NAME,
    }


def health_report(require_dependencies: bool) -> tuple[int, dict]:
    stale = stale_loops()
    checks: dict[str, object] = {
        "background_loops": "ok" if not stale else {"stale": stale},
    }
    healthy = not stale
    if require_dependencies:
        try:
            nodes = db.list_active_nodes()
            checks["dynamodb"] = "ok"
            checks["active_nodes"] = len(nodes)
            if not nodes:
                healthy = False
        except Exception as exc:
            checks["dynamodb"] = {"error_type": type(exc).__name__}
            checks["active_nodes"] = 0
            healthy = False
        if _CRD_CONTROL_ENABLED:
            try:
                assert _crd_store is not None
                _crd_store.ready()
                checks["firecracker_crd"] = "ok"
            except Exception as exc:
                checks["firecracker_crd"] = {
                    "error_type": type(exc).__name__
                }
                healthy = False
    return (200 if healthy else 503), {
        "status": "ok" if healthy else "unhealthy",
        "checks": checks,
    }


# ---------- 端口暴露反代(sandbox-proxy)----------
# 路径路由 /s/{sid}/{port}/{rest} —— 用路径(而非 Host 子域名)定位沙盒,因为:
#   1) 先用 NLB 自带域名,挂不了通配符子域名,Host 头无法区分沙盒;
#   2) 需支持"多沙盒暴露同一内部端口"——路由键是 sid,与宿主端口/Host 解耦。
# 解析出 (sid, port) → 查 DynamoDB 拿沙盒所在 node → 转发到该 node-agent 的
# /proxy/{sid}/{port}/{rest}(node-agent 再转进 guest 172.18.x.2:port)。

# ---- 预览来源隔离(Continuum #7)----
# guest 响应头只放行白名单;其余(含 guest 自带的 CORS / Set-Cookie 原文 / 任意自定义头)丢弃。
# guest 的 CSP 只会与网关 CSP 取交集(更严),故允许透传。
_PREVIEW_RESP_HEADERS = frozenset({
    "content-type", "content-encoding", "content-language", "content-disposition",
    "content-range", "accept-ranges", "cache-control", "expires", "last-modified",
    "etag", "vary", "location", "retry-after", "allow",
    "content-security-policy",
})
# 故意不放行 WWW-Authenticate / Proxy-Authenticate:网关从不把 Authorization 转发给 guest
# (见 _GATEWAY_CRED_HEADERS),guest 的认证质询永远无法满足,放行只会让浏览器弹出凭证框、
# 诱导用户输入一个随后被网关丢弃的密码。
# WebSocket 握手响应(101)额外需要的头。
_PREVIEW_WS_RESP_HEADERS = _PREVIEW_RESP_HEADERS | frozenset({
    "upgrade", "connection", "sec-websocket-accept", "sec-websocket-protocol",
    "sec-websocket-extensions",
})
# 共享 origin:CSP sandbox 不带 allow-same-origin → 页面是 opaque origin,与其他沙盒隔离。
_PREVIEW_CSP_SHARED_ORIGIN = ("sandbox allow-scripts allow-forms allow-popups allow-modals "
                              "allow-downloads; frame-ancestors 'none'")
# 每沙盒独立 origin:浏览器同源策略已隔离,只禁止被嵌入(防点击劫持)。
_PREVIEW_CSP_PER_SANDBOX_ORIGIN = "frame-ancestors 'none'"
_PREVIEW_HOST_LABEL_RE = re.compile(r"^([a-z0-9][a-z0-9-]*)-([0-9]{1,5})$")
_PREVIEW_SID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,56}$")  # 须能放进一个 DNS label


def _preview_shared_origin() -> bool:
    """True = 所有沙盒共用控制面 origin 的 /s/ 路径预览;False = PREVIEW_DOMAIN 每沙盒独立 origin。"""
    return not PREVIEW_DOMAIN


def _preview_fully_isolated() -> bool:
    """独立 origin 且运维方已断言公共后缀边界 → 浏览器同源策略足以隔离,可不加 CSP sandbox。
    否则(共享 origin,或独立域名但未断言 PSL)预览页一律 CSP sandbox 成 opaque origin。"""
    return bool(PREVIEW_DOMAIN) and PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX


_OPAQUE_AUTH_MSG = (
    "authenticated previews (EXPOSE_TOKEN) require the fully isolated preview setup: set "
    "PREVIEW_DOMAIN to a wildcard domain on the Public Suffix List and PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX=1 "
    "(see docs/deploy.md Step 6.5). On the shared origin or an unasserted domain the sandboxed "
    "preview page cannot send credentials on its subresource requests, so assets would fail with 401")


def _preview_auth_unsupported() -> bool:
    """启用了预览鉴权(EXPOSE_TOKEN),但预览不是完全隔离:CSP sandbox 的 opaque origin 页面发不出
    本站 Cookie,只有首个 URL 带得上凭证,后续 JS/CSS 子资源必 401。显式拒绝而不是半可用。"""
    return bool(EXPOSE_TOKEN) and not _preview_fully_isolated()


if EXPOSE_TOKEN and not (PREVIEW_DOMAIN and PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX):
    print("[config] WARNING: EXPOSE_TOKEN is set but the preview origin is not fully isolated; "
          "/s/ requests will be refused with 403. " + _OPAQUE_AUTH_MSG, flush=True)


def _preview_cap_key() -> bytes:
    return hmac.new(EXPOSE_TOKEN.encode(), b"sbx-preview-cap-v1", "sha256").digest()


def issue_preview_cap(sid: str, port: int, now: float | None = None) -> tuple[str, int]:
    """签发绑定 (sid, port) 的短期预览能力:v1.<exp>.<hmac>。泄露只影响这一个沙盒端口。"""
    exp = int(now if now is not None else time.time()) + max(60, PREVIEW_CAP_TTL_S)
    mac = hmac.new(_preview_cap_key(), f"v1|{sid}|{port}|{exp}".encode(), "sha256").hexdigest()
    return f"v1.{exp}.{mac}", exp


def verify_preview_cap(cap: str, sid: str, port: int) -> int | None:
    """有效 → 过期时间戳;否则 None。"""
    if not EXPOSE_TOKEN or not cap:
        return None
    ver, _, rest = cap.partition(".")
    exp_s, _, mac = rest.partition(".")
    if ver != "v1" or not exp_s.isascii() or not exp_s.isdigit() or len(exp_s) > 12:
        return None
    exp = int(exp_s)
    if exp < time.time():
        return None
    want = hmac.new(_preview_cap_key(), f"v1|{sid}|{port}|{exp}".encode(), "sha256").hexdigest()
    # 按字节比较:compare_digest 对含非 ASCII 的 str 会抛 TypeError
    return exp if hmac.compare_digest(want.encode(), mac.encode("utf-8", "replace")) else None


def _preview_security_headers() -> list[tuple[str, str]]:
    # 隔离所需的 CSP 是不变量,单独一条头,PREVIEW_CSP 只能再追加一条(多条 CSP 取交集,只会更严)。
    invariant = (_PREVIEW_CSP_PER_SANDBOX_ORIGIN if _preview_fully_isolated()
                 else _PREVIEW_CSP_SHARED_ORIGIN)
    out = [("X-Content-Type-Options", "nosniff"),
           ("Cross-Origin-Opener-Policy", "same-origin"),
           ("X-Frame-Options", "DENY"),
           ("Content-Security-Policy", invariant)]
    if PREVIEW_CSP and PREVIEW_CSP.strip():
        out.append(("Content-Security-Policy", PREVIEW_CSP.strip()))
    return out


def _preview_cookie_ns(sid: str, port: int) -> str:
    """非完全隔离时 guest Cookie 的命名空间前缀('.' 不会出现在 sid 里,不会与其他沙盒混淆)。
    独立域名但未断言 PSL 时同样过滤:父域上其他应用种的 Domain= Cookie 不能被转发给 guest。"""
    return "" if _preview_fully_isolated() else f"sbx.{sid}.{port}."


_COOKIE_NAME_PREFIXES = ("__Host-", "__Secure-")   # 浏览器语义前缀,须保持在名字最前


def _ns_cookie_name(name: str, ns: str) -> str:
    for pfx in _COOKIE_NAME_PREFIXES:
        if name.startswith(pfx):
            return pfx + ns + name[len(pfx):]
    return ns + name


def _un_ns_cookie_name(name: str, ns: str) -> str | None:
    """带本沙盒命名空间 → 去掉前缀后的原名;否则 None(不转发)。"""
    for pfx in _COOKIE_NAME_PREFIXES:
        if name.startswith(pfx + ns):
            return pfx + name[len(pfx) + len(ns):]
    if name.startswith(ns):
        return name[len(ns):] or None
    return None


def _preview_host_target(host_header: str) -> tuple[str, int] | None:
    """Host 属于 PREVIEW_DOMAIN → (sid, port);属于该域但格式非法 → ("", 0);否则 None。"""
    if not PREVIEW_DOMAIN:
        return None
    host = (host_header or "").strip().lower()
    host = host.rsplit(":", 1)[0] if ":" in host else host   # 先去端口再去尾点
    host = host.rstrip(".")
    if host == PREVIEW_DOMAIN:
        return "", 0
    suffix = "." + PREVIEW_DOMAIN
    if not host.endswith(suffix):
        return None
    m = _PREVIEW_HOST_LABEL_RE.match(host[: -len(suffix)])
    if not m:
        return "", 0
    return m.group(1), int(m.group(2))


def _effective_port(port_s: str | None) -> int | None:
    if not port_s:
        return 443 if PREVIEW_SCHEME == "https" else 80
    return int(port_s) if port_s.isascii() and port_s.isdigit() else None


def _is_own_preview_origin(origin: str, sid: str, port: int, host_header: str) -> bool:
    """Origin 必须与本沙盒的规范 origin 完全一致:scheme == PREVIEW_SCHEME、主机名 ==
    {sid}-{port}.{PREVIEW_DOMAIN}、有效端口 == 请求 Host 的有效端口(缺省按 scheme 取 80/443)。"""
    try:
        u = urlparse(origin.strip())
        o_port = u.port
    except ValueError:
        return False
    if u.scheme != PREVIEW_SCHEME or u.path or u.query or u.username or u.password:
        return False
    expected_host = f"{sid}-{port}.{PREVIEW_DOMAIN}"
    if (u.hostname or "") != expected_host:
        return False
    h = (host_header or "").strip().lower()
    _, sep, h_port = h.rpartition(":")
    req_port = _effective_port(h_port if sep else None)
    origin_port = o_port if o_port is not None else _effective_port(None)
    return req_port is not None and origin_port == req_port


def _rewrite_set_cookie(value: str, path_prefix: str, ns: str = "") -> str | None:
    """把 guest 的 Set-Cookie 收窄到本沙盒:去掉 Domain(只发回本 host),Path 强制在
    path_prefix 之下,名字加本沙盒命名空间 ns(共享 origin);网关自己的 sbx_token 不允许被
    guest 设置/覆盖。非法则返回 None 丢弃。"""
    parts = value.split(";")
    name_val = parts[0].strip()
    name, _, cval = name_val.partition("=")
    name = name.strip()
    if "=" not in name_val or not name or name == Handler._EXPOSE_COOKIE:
        return None
    if path_prefix != "/" and name.startswith("__Host-"):
        # __Host- 要求 Path=/,共享 origin 下 Path 必然被收窄,浏览器会拒收 → 直接丢弃
        return None
    path = path_prefix
    attrs = [f"{_ns_cookie_name(name, ns)}={cval.strip()}"]
    for a in parts[1:]:
        a = a.strip()
        k, _, v = a.partition("=")
        k = k.strip().lower()
        if k == "domain" or not a:
            continue
        if k == "path":
            v = v.strip()
            if v.startswith(path_prefix):
                path = v            # guest 已感知挂载前缀
            elif v.startswith("/"):
                # guest 以为自己挂在根上:/app → /s/{sid}/{port}/app
                path = path_prefix.rstrip("/") + v
            continue
        attrs.append(a)
    attrs.append(f"Path={path}")
    return "; ".join(attrs)


def _filter_preview_headers(headers, path_prefix: str,
                            allowed: frozenset = _PREVIEW_RESP_HEADERS,
                            cookie_ns: str = "") -> list[tuple[str, str]]:
    """guest 响应头 → 允许回给浏览器的头(白名单 + 收窄 Set-Cookie + 隔离头)。"""
    out: list[tuple[str, str]] = []
    for k, v in headers:
        lk = k.strip().lower()
        if "\r" in v or "\n" in v:
            continue
        if lk == "set-cookie":
            if (c := _rewrite_set_cookie(v, path_prefix, cookie_ns)) is not None:
                out.append(("Set-Cookie", c))
        elif lk in allowed or (_preview_fully_isolated() and lk.startswith("access-control-")):
            # 每沙盒独立 origin 下 guest 的 CORS 头只作用于它自己的 origin,可放行;
            # 共享 origin 下放行会让 guest 授权其他沙盒的(opaque origin)页面读它的响应。
            out.append((k.strip(), v.strip()))
    out.extend(_preview_security_headers())
    return out


def _filter_ws_handshake(raw: bytes, cookie_path: str, cookie_ns: str = "") -> bytes:
    """已校验的上游 101 握手(_read_ws_handshake 的返回:响应头 + 其后已到达的帧)→ 过滤后的字节:
    状态行原样,头按 WebSocket 白名单过滤、Set-Cookie 收窄、附隔离头,其后的帧原样保留。"""
    end = raw.find(b"\r\n\r\n")
    lines = raw[:end].decode("latin-1").split("\r\n")
    headers = []
    for line in lines[1:]:
        k, _, v = line.partition(":")
        if not k or k != k.strip():
            continue  # obs-fold 续行等一律丢弃
        headers.append((k, v.strip()))
    out = [lines[0]] + [f"{k}: {v}" for k, v in
                        _filter_preview_headers(headers, cookie_path, _PREVIEW_WS_RESP_HEADERS,
                                                cookie_ns)]
    return ("\r\n".join(out) + "\r\n\r\n").encode("latin-1") + raw[end + 4:]


def _raw_tunnel(a, b, on_activity=None, heartbeat_s: float = 5.0) -> None:
    """两个已连接 socket 间双向透传字节,任一方关闭即结束(WebSocket 隧道用)。"""
    import select
    socks = [a, b]
    try:
        while True:
            r, _, x = select.select(socks, [], socks, heartbeat_s)
            if x:
                break
            if not r:
                if on_activity:
                    on_activity()
                continue
            for s in r:
                try:
                    data = s.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                (b if s is a else a).sendall(data)
                if on_activity:
                    on_activity()
    finally:
        for s in socks:
            try:
                s.shutdown(2)  # SHUT_RDWR
            except OSError:
                pass


def _ensure_awake(sid: str, record: dict) -> dict:
    """
    网关透明唤醒(fly.io 式):请求打到网关时,若沙盒是自动休眠(slept)且允许 autostart,
    则触发 resume 并等待其回到 running,返回最新 record;否则原样返回(由调用方走既有 409)。

    - running          → 原样返回。
    - slept + autostart → 触发 resume(并发请求靠 lease 条件写天然互斥,只有一个真正 resume,
      其余落到轮询等待);轮询 db.get 直到 running 或 AUTO_WAKE_TIMEOUT_S 超时。
    - 手动 suspended / 其他态 → 不唤醒,原样返回(维持既有行为,手动挂起不被请求唤醒)。
    """
    if record.get("state") == "running":
        return record
    if record.get("state") != "slept" or not _autostart_enabled(record):
        return record

    wake_started = time.monotonic()
    wake_result = "timeout"
    # 触发唤醒。resume_sandbox 内部用 lease,并发请求只有一个抢到锁真正 resume;
    # 抢不到的直接进下面的轮询,等 leader/first 请求把它拉起来。
    try:
        resume_sandbox(sid, _GATEWAY_WAKE)
    except Exception:
        pass  # 唤醒失败(如锁被占)不抛;交给下面轮询看最终态

    deadline = time.monotonic() + AUTO_WAKE_TIMEOUT_S
    while time.monotonic() < deadline:
        cur = db.get(sid)
        if not cur:
            wake_result = "missing"
            WAKE_RPC_DURATION.labels(wake_result).observe(time.monotonic() - wake_started)
            return record
        state = cur.get("state")
        if state == "running":
            wake_result = "success"
            WAKE_RPC_DURATION.labels(wake_result).observe(time.monotonic() - wake_started)
            return cur
        if state == "failed":
            wake_result = "failed"
            WAKE_RPC_DURATION.labels(wake_result).observe(time.monotonic() - wake_started)
            return cur  # resume 失败,不再干等
        # resuming(本请求或并发请求正在拉起)→ 继续轮询;slept/其他态短暂窗口也再看一眼
        time.sleep(0.3)  # nosemgrep: arbitrary-sleep -- 轮询唤醒收敛
    WAKE_RPC_DURATION.labels(wake_result).observe(time.monotonic() - wake_started)
    return db.get(sid) or record


def resolve_proxy_target(sid: str, port: int) -> tuple[int, dict] | tuple[int, str, str]:
    """
    校验并解析反代目标。
    成功 → (200, node_host, upstream_path_prefix);失败 → (code, {error}).
    """
    record = db.get(sid)
    if not record:
        return 404, {"error": "sandbox not found", "id": sid}
    # 基本端口范围校验(防明显非法值)
    if port < 1 or port > 65535:
        return 400, {"error": "port out of range (1-65535)"}
    if port in PROXY_DENY_PORTS:  # 必须在唤醒之前:被拒绝的请求不能触发 resume
        return 403, {"error": "port blocked", "hint": "port is in PROXY_DENY_PORTS"}

    # 端口白名单校验 —— 必须在唤醒之前,被拒绝的请求不能触发 resume:
    #   ALLOW_ALL_PORTS(默认开)→ 任意端口都放行,用户在 guest 内起在哪个端口都能访问,
    #     无需 create 时预声明(E2B/Fly 式"想暴露什么端口都行")。
    #   关闭 → 仅放行 services 声明过的端口(白名单,更适合多租户生产);
    #     未声明任何 services 时一律拒绝。
    if not ALLOW_ALL_PORTS:
        declared = {int(s.get("port")) for s in record.get("services", []) if s.get("port") is not None}
        if port not in declared:
            return 403, {"error": "port not exposed",
                         "hint": f"declare it in services: {sorted(declared)} (or enable ALLOW_ALL_PORTS)"}

    # 自动休眠(slept)+ autostart:网关透明唤醒后继续用新 record 转发(首请求秒级阻塞,后续无感)。
    # 手动 suspended 不会被唤醒 → 仍走下面的 409。
    if record.get("state") != "running":
        record = _ensure_awake(sid, record)
    if record.get("state") != "running":
        return 409, {"error": "sandbox not running", "state": record.get("state")}

    node = record.get("node")
    if not node:
        return 503, {"error": "sandbox has no node yet"}
    _touch_activity(sid)  # 经网关的 HTTP 流量算活跃 —— 刷新最后活跃时间(内存节流)
    host = node if ":" in node else f"{node}:{NODE_AGENT_PORT}"
    return 200, host, f"/proxy/{sid}/{port}"


@observed_operation("destroy")
def destroy_sandbox(sid: str, caller_tenant: str | None = None) -> tuple[int, dict]:
    record = db.get(sid)
    if not record:
        return 404, {"error": "not found"}
    if (denied := _check_tenant_access(record, caller_tenant)):
        return denied

    if _CRD_CONTROL_ENABLED:
        try:
            _ensure_crd(record)
            assert _crd_store is not None
            if record.get("delete_retry_reason"):
                db.force_update(sid, {"delete_retry_reason": ""})  # 上一次的结论不能当作本次的
            _crd_store.delete(sid)
            initial_failed = record.get("state") == "failed"
            initial_error = record.get("error", "")
            initial_updated_at = record.get("updated_at", "")
            deadline = time.monotonic() + CRD_DELETE_WAIT_S
            while time.monotonic() < deadline:
                current = db.get(sid)
                if current is None:
                    return 200, {"id": sid, "deleted": True}
                if current.get("delete_retry_reason"):
                    # Operator 已确认:node-agent 还不能确认运行时已停,沙盒保留,稍后会自动重试
                    return 409, {"error": str(current.get("error", "")), "id": sid,
                                 "reason": current["delete_retry_reason"],
                                 "state": current.get("state"), "retrying": True}
                if current.get("state") == "failed":
                    # A sandbox may already be failed before DELETE. That is
                    # still a valid cleanup request, so wait for the
                    # finalizer instead of reporting the old failure as a
                    # deletion failure. A new failed projection after the
                    # request indicates the destroy action itself failed.
                    delete_failed = (
                        not initial_failed
                        or current.get("error", "") != initial_error
                        or current.get("updated_at", "")
                        != initial_updated_at
                    )
                    if delete_failed:
                        return 500, current
                time.sleep(0.25)  # nosemgrep: arbitrary-sleep -- 等 finalizer
            current = db.get(sid) or {}
            return 504, {
                "error": "operator deletion timeout",
                "id": sid,
                "current_state": current.get("state"),
            }
        except Exception as exc:
            return 500, {"error": str(exc)}

    lease_id = None
    prev = record["state"]
    try:
        lease_id = db.acquire_lease(sid)
        db.update_state(sid, "destroying", prev)
        # 持有租约后重读整行(强一致):resume 钉子 / warm journal 可能是在上面那次读之后才写的
        record = db.get(sid, consistent=True) or record
        _driver.destroy(sid, record)
        db.delete(sid)
        db.write_event(sid, "destroyed", prev)
        return 200, {"id": sid, "deleted": True}
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return 409, {"error": "sandbox is locked by another operation"}
        return 500, {"error": str(e)}
    except RetryableNodeError as e:
        # node-agent 无法确认 VMM 已停(什么都没删):沙盒仍然存在,绝不能报"已删除"、
        # 更不能删记录。恢复原状态,客户端稍后重试 DELETE。
        try:
            db.update_state(sid, prev, "destroying", {"error": str(e)})
        except Exception:
            pass
        return e.http_status, {"error": str(e), "reason": e.reason, "state": prev,
                               "id": sid}
    except Exception as e:
        # 目标节点清理没拿到确认(如 journal 里的节点连不上):沙盒与记录原样保留,可重试。
        try:
            if lease_id:  # 租约都没拿到时状态还没改过
                db.update_state(sid, prev, "destroying", {"error": str(e)[:512]})
        except Exception:
            pass
        return 503, {"error": "sandbox cleanup is not confirmed; retry later",
                     "id": sid, "state": prev}
    finally:
        if lease_id:
            db.release_lease(sid, lease_id)


@observed_operation("suspend")
def suspend_sandbox(sid: str, caller_tenant: str | None = None) -> tuple[int, dict]:
    record = db.get(sid)
    if not record:
        return 404, {"error": "not found"}
    if (denied := _check_tenant_access(record, caller_tenant)):
        return denied

    if _CRD_CONTROL_ENABLED:
        if record.get("state") != "running":
            return 409, {
                "error": "sandbox is not in running state",
                "state": record.get("state"),
            }
        try:
            operation_id = _request_crd_state(
                record, "Suspended", suspend_reason="manual"
            )
            return _crd_transition_result(
                sid, {"suspended"}, operation_id=operation_id
            )
        except Exception as exc:
            return 500, {"error": str(exc)}

    lease_id = None
    try:
        lease_id = db.acquire_lease(sid)
        db.update_state(sid, "suspending", "running")
        snap_info = _driver.suspend(sid, record)
        db.update_state(sid, "suspended", "suspending", snap_info)
        db.write_event(sid, "suspended", "running", snap_info)
        return 200, db.get(sid)
    except UnsupportedOperation as e:
        return 501, {"error": str(e)}
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return 409, {"error": "sandbox is not in running state or is locked"}
        return 500, {"error": str(e)}
    except RetryableNodeError as e:
        # node-agent 明确说"还不能确认 VMM 已停":沙盒保持 running,稍后重试 suspend(非终态)。
        db.force_update(sid, {"state": "running", "error": str(e)})
        return e.http_status, {"error": str(e), "reason": e.reason, "state": "running",
                               "hint": "snapshot is complete; retry suspend to finish stopping the VM"}
    except Exception as e:
        # suspend 失败(如快照上传失败):node-agent 已尝试恢复 VM 到运行态,
        # 内存未释放 → 回滚 running(而非 failed),绝不标 suspended。
        # 若 VM 实际已死,后台 reconcile 会探到 runtime 不存在并标 orphaned。
        db.force_update(sid, {"state": "running", "error": str(e)})
        return 500, {"error": str(e)}
    finally:
        if lease_id:
            db.release_lease(sid, lease_id)


@observed_operation("auto_sleep")
def auto_sleep_sandbox(sid: str) -> tuple[int, dict]:
    """
    自动休眠:把空闲的 running 沙盒打快照进 slept 状态(区别于手动 suspend 的 suspended)。
    镜像 suspend_sandbox 的 lease + prev_state 条件写 + 失败回滚,复用同一套并发保护;
    差别仅在目标状态标 slept(供网关识别"可自动唤醒")+ 事件带 idle 原因。

    被 AutoSleeper 扫描 loop 注入调用。拿到 lease 后【二次校验仍空闲】——防扫描判定与加锁
    之间刚来请求的竞态(不空闲则放弃本次,下轮再看)。
    """
    record = db.get(sid)
    if not record or record.get("state") != "running":
        return 409, {"error": "not running"}

    if _CRD_CONTROL_ENABLED:
        decision = _idle_detector.decide(record)
        if not decision.idle:
            return 200, {
                "skipped": "no longer idle",
                "idle_s": decision.idle_seconds,
                "blockers": list(decision.blockers),
            }
        try:
            operation_id = _request_crd_state(
                record, "Suspended", suspend_reason="idle"
            )
            return _crd_transition_result(
                sid, {"slept"}, operation_id=operation_id
            )
        except Exception as exc:
            return 500, {"error": str(exc)}

    lease_id = None
    try:
        lease_id = db.acquire_lease(sid)
        # 二次校验:重读 record,确认仍 running 且确实空闲(last_active_at 超过 idle 阈值)。
        fresh = db.get(sid)
        if not fresh or fresh.get("state") != "running":
            return 409, {"error": "state changed"}
        decision = _idle_detector.decide(fresh)
        if not decision.idle:
            return 200, {
                "skipped": "no longer idle",
                "idle_s": decision.idle_seconds,
                "blockers": list(decision.blockers),
            }
        idle_s = decision.idle_seconds

        db.update_state(sid, "suspending", "running")
        snap_info = _driver.suspend(sid, fresh)
        db.update_state(sid, "slept", "suspending", snap_info)
        db.write_event(sid, "slept", "running",
                       {**snap_info, "reason": "idle", "idle_s": round(idle_s, 1)})
        # 休眠后从活跃节流缓存移除(已不在 running,无需再节流)
        _idle_detector.forget(sid)
        return 200, db.get(sid)
    except UnsupportedOperation as e:
        return 501, {"error": str(e)}
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return 409, {"error": "sandbox is not in running state or is locked"}
        return 500, {"error": str(e)}
    except RetryableNodeError as e:
        db.force_update(sid, {"state": "running", "error": str(e)})
        return e.http_status, {"error": str(e), "reason": e.reason, "state": "running",
                               "hint": "snapshot is complete; retry suspend to finish stopping the VM"}
    except Exception as e:
        # 快照失败:node-agent 已尽力把 VM 恢复运行,内存未释放 → 回滚 running(同 suspend)。
        db.force_update(sid, {"state": "running", "error": str(e)})
        return 500, {"error": str(e)}
    finally:
        if lease_id:
            db.release_lease(sid, lease_id)


def _idle_seconds(record: dict) -> float | None:
    """Compatibility helper for API/tests; the detector owns timestamp parsing."""
    return _idle_detector.decide(record).idle_seconds


@observed_operation("resume")
def resume_sandbox(sid: str, caller_tenant: str | None = None) -> tuple[int, dict]:
    record = db.get(sid)
    if not record:
        return 404, {"error": "not found"}
    if (denied := _check_tenant_access(record, caller_tenant)):
        return denied

    if _CRD_CONTROL_ENABLED:
        prev = record.get("state")
        if prev not in (
            "suspended", "slept", "needs_reschedule", "orphaned"
        ):
            return 409, {
                "error": "sandbox is not in a resumable state",
                "state": prev,
            }
        try:
            operation_id = _request_crd_state(record, "Running")
            return _crd_transition_result(
                sid, {"running"}, operation_id=operation_id
            )
        except Exception as exc:
            return 500, {"error": str(exc)}

    lease_id = None
    try:
        lease_id = db.acquire_lease(sid)
        # prev 允许 suspended(手动挂起)或 slept(自动休眠)——两者底层同一套快照,resume 共用。
        # 用当前 record.state 作为条件写的期望值(而非写死 suspended),网关自动唤醒 slept 也走这里。
        prev = record["state"]
        if prev not in ("suspended", "slept"):
            return 409, {"error": "sandbox is not in a resumable state", "state": prev}
        db.update_state(sid, "resuming", prev)
        # 限流:同时最多 _RESUME_CONCURRENCY 个 resume 走 driver(合并+load 的 EBS I/O 重)。
        # 排队期间沙盒停在 resuming(可观测),不额外占资源。t0 只计真正 resume 不含排队。
        queue_started = time.monotonic()
        if _RESUME_SEM is not None:
            _RESUME_SEM.acquire()
        queue_wait = time.monotonic() - queue_started
        RESUME_QUEUE_WAIT.observe(queue_wait)
        RESUME_INFLIGHT.inc()
        try:
            t0 = time.monotonic()
            driver_fields = _driver.resume(sid, record)
            restore_time  = round(time.monotonic() - t0, 4)
        finally:
            RESUME_INFLIGHT.dec()
            if _RESUME_SEM is not None:
                _RESUME_SEM.release()
        # resume 成功即回到活跃,给刚唤醒的沙盒一个完整 idle 周期。
        _idle_detector.forget(sid)
        db.update_state(sid, "running", "resuming",
                        {**driver_fields, "error": "",
                         "restore_time_s": str(restore_time),
                         "resume_queue_wait_s": str(round(queue_wait, 4)),
                         "last_active_at": db._utcnow()})
        db.write_event(sid, "resumed", prev,
                       {"restore_time_s": restore_time,
                        "resume_queue_wait_s": round(queue_wait, 4)})
        return 200, db.get(sid)
    except UnsupportedOperation as e:
        return 501, {"error": str(e)}
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return 409, {"error": "sandbox is not in suspended state or is locked"}
        return 500, {"error": str(e)}
    except RetryableNodeError as e:
        # 快照完好,只是目标节点暂时不能恢复(地址被占 / 来源忙 / 清单不可用):
        # 回到原可恢复状态,稍后可再次 resume。
        try:
            db.update_state(sid, prev, "resuming", {"error": str(e)})
        except ClientError:
            pass  # 状态已被并发改走:不覆盖
        return e.http_status, {"error": str(e), "reason": e.reason, "state": prev}
    except Exception as e:
        db.force_update(sid, {"state": "failed", "error": str(e)})
        return 500, {"error": str(e)}
    finally:
        if lease_id:
            db.release_lease(sid, lease_id)


@observed_operation("exec")
def exec_sandbox(sid: str, cmd: str, caller_tenant: str | None = None) -> tuple[int, dict]:
    record = db.get(sid)
    if not record:
        return 404, {"error": "not found"}
    if (denied := _check_tenant_access(record, caller_tenant)):
        return denied
    _touch_activity(sid)  # exec 算活跃 —— 刷新最后活跃时间,避免正在用的沙盒被自动休眠
    rc, stdout, stderr = _driver.exec(sid, record, cmd)
    return (200 if rc == 0 else 500), {
        "id": sid, "cmd": cmd, "rc": rc,
        "stdout": stdout, "stderr": stderr,
    }


# ---------- 文件上传/下载(#2)----------
# 走 exec 通道(base64 传输落 guest 文件系统):node-agent 在 microVM 外,访问 guest 文件
# 只能经 exec。base64 避二进制在 shell/JSON 里的转义问题。适合中小文件(demo/代码/产物);
# 大文件应走端口暴露 + guest 内 http。

import base64 as _b64
import shlex as _shlex

# 把 exec/文件响应写给客户端的总时限(慢读客户端不能长期占住回包内存预算);须为正整数
RESPONSE_WRITE_TIMEOUT_S = reply_budget.positive_int_env("RESPONSE_WRITE_TIMEOUT_S", 60, 3600)

# 单文件大小上限(base64 over exec,过大易超时/占内存)。可用 env 调整。
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_BYTES", str(10 * 1024 * 1024)))  # 10MB


def upload_file(sid: str, path: str, content_b64: str,
                caller_tenant: str | None = None) -> tuple[int, dict]:
    record = db.get(sid)
    if not record:
        return 404, {"error": "not found"}
    if (denied := _check_tenant_access(record, caller_tenant)):
        return denied
    _touch_activity(sid)
    try:
        raw = _b64.b64decode(content_b64, validate=True)
    except Exception:
        return 400, {"error": "content_b64 not valid base64"}
    if len(raw) > MAX_FILE_BYTES:
        return 413, {"error": f"file too large (> {MAX_FILE_BYTES} bytes)"}
    # 在 guest 内:建父目录 + base64 解码写入。path 用 shlex 防注入。
    qpath = _shlex.quote(path)
    cmd = (f"mkdir -p \"$(dirname {qpath})\" && "
           f"printf %s {_shlex.quote(content_b64)} | base64 -d > {qpath} && "
           f"echo OK $(wc -c < {qpath})")
    rc, stdout, stderr = _driver.exec(sid, record, cmd)
    _touch_activity(sid, force=True)
    if rc != 0:
        return 500, {"error": "write failed", "stderr": stderr}
    return 200, {"id": sid, "path": path, "bytes": len(raw), "result": stdout.strip()}


def preview_url(sid: str, port_s: str, caller_tenant: str | None = None) -> tuple[int, dict]:
    """租户鉴权后签发预览 URL。EXPOSE_TOKEN 启用时 URL 带 ?token=<能力>,能力只对这一个
    (sid, port) 有效且会过期,不暴露集群共享的 EXPOSE_TOKEN(Continuum #7)。"""
    if not (port_s.isascii() and port_s.isdigit() and 0 < int(port_s) < 65536):
        return 400, {"error": "port must be an integer in [1, 65535]"}
    port = int(port_s)
    record = db.get(sid)
    if not record:
        return 404, {"error": "not found"}
    if (denied := _check_tenant_access(record, caller_tenant)):
        return denied
    if _preview_auth_unsupported():
        return 409, {"error": "preview_auth_requires_isolated_origin", "hint": _OPAQUE_AUTH_MSG}
    if PREVIEW_DOMAIN:
        base = f"{PREVIEW_SCHEME}://{sid}-{port}.{PREVIEW_DOMAIN}/"
    else:
        prefix = PROXY_BASE_URL or (f"http://{NLB_HOSTNAME}" if NLB_HOSTNAME else "")
        base = f"{prefix}/s/{sid}/{port}/"
    out: dict = {"url": base, "token": "", "isolated": _preview_fully_isolated(),
                 "expires_at": None}
    if EXPOSE_TOKEN:
        cap, exp = issue_preview_cap(sid, port)
        out.update(url=f"{base}?token={cap}", token=cap, expires_at=exp)
    return 200, out


def download_file(sid: str, path: str,
                  caller_tenant: str | None = None) -> tuple[int, dict]:
    record = db.get(sid)
    if not record:
        return 404, {"error": "not found"}
    if (denied := _check_tenant_access(record, caller_tenant)):
        return denied
    _touch_activity(sid)
    qpath = _shlex.quote(path)
    # 先校验存在 + 大小,再 base64 输出(避免把超大文件读进内存)
    cmd = (f"test -f {qpath} || {{ echo __NOFILE__; exit 3; }}; "
           f"sz=$(wc -c < {qpath}); "
           f"if [ \"$sz\" -gt {MAX_FILE_BYTES} ]; then echo __TOOBIG__; exit 4; fi; "
           f"base64 {qpath}")
    rc, stdout, stderr = _driver.exec(sid, record, cmd)
    _touch_activity(sid, force=True)
    if "__NOFILE__" in stdout:
        return 404, {"error": "file not found in sandbox", "path": path}
    if "__TOOBIG__" in stdout:
        return 413, {"error": f"file too large (> {MAX_FILE_BYTES} bytes)"}
    if rc != 0:
        return 500, {"error": "read failed", "stderr": stderr}
    # stdout 是 base64(可能含换行),原样回;前端解码。
    return 200, {"id": sid, "path": path, "content_b64": stdout.strip()}


WAIT_MAX_TIMEOUT_S = 600


def _parse_wait_timeout(raw) -> int | None:
    """wait 的 timeout:仅接受 ASCII 十进制数字(无符号/空白/下划线/空串),
    取值 0..WAIT_MAX_TIMEOUT_S。非法返回 None。"""
    if isinstance(raw, int) and not isinstance(raw, bool):
        raw = str(raw)
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,6}", raw):
        return None
    val = int(raw)
    return val if val <= WAIT_MAX_TIMEOUT_S else None


def wait_sandbox(sid: str, target_state: str, timeout: int = 30,
                 caller_tenant: str | None = None) -> tuple[int, dict]:
    # 先校验 timeout,再轮询;每一次读取(含截止后的最后一次)都校验归属,
    # 保证无论 timeout 取何值,非属主都拿不到任何状态信息。
    if _parse_wait_timeout(timeout) is None:
        return 400, {"error": f"timeout must be an integer in [0, {WAIT_MAX_TIMEOUT_S}]"}
    deadline = time.monotonic() + int(timeout)
    while True:
        record = db.get(sid)
        if not record:
            return 404, {"error": "not found"}
        if (denied := _check_tenant_access(record, caller_tenant)):
            return denied
        if record["state"] == target_state or record["state"] == "failed":
            return 200, record
        if time.monotonic() >= deadline:
            return 408, {"error": "timeout", "current_state": record.get("state")}
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))  # nosemgrep: arbitrary-sleep -- 轮询 DynamoDB 状态变更的间隔


# ---------- 自动休眠扫描 loop 接线 ----------
# 放在这里(而非 import 顶部)是因为需要引用后面定义的 auto_sleep_sandbox / _idle_seconds /
# _autostop_enabled。与 reconcile / 暖池共用同一 leader 门控:多副本下只有 leader 扫描。
# AUTO_SLEEP_ENABLED=0 可整体关闭(仍不影响手动 suspend/resume 与网关唤醒逻辑)。
if AUTO_SLEEP_ENABLED and not _CRD_CONTROL_ENABLED:
    _autosleeper = AutoSleeper(
        sleep_fn         = auto_sleep_sandbox,
        idle_decision_fn = _idle_detector.decide,
        autostop_fn      = _autostop_enabled,
    )
    _autosleeper.start_loop(is_leader=lambda: _reconciler.is_leader)


# ---------- HTTP handler ----------

class _ProxyResponseTooLarge(Exception):
    pass


def _write_before(client_sock, wfile, data: bytes, deadline: float) -> None:
    """向客户端写数据,阻塞不得超过总时限(sendall 的超时是整次发送的总时长)。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("proxy response deadline exceeded")
    client_sock.settimeout(remaining)
    wfile.write(data)


def _relay_proxy_body(resp, sock, wfile, client_sock, deadline: float, max_bytes: int,
                      chunked: bool = False) -> int:
    """按块把上游(不可信)响应体流式写给客户端,内存占用恒定。
    超过 max_bytes、上游提前断开或超过总时限 deadline(time.monotonic)即抛异常中止;
    读上游的 socket 超时取 min(30s, 剩余时限),写客户端也只给剩余时限。
    用 read1:read(n) 会一直阻塞到凑满 n 字节,逐字节涂抹时检查不到时限。
    chunked=True 时按 HTTP/1.1 chunked 编码回写,只有完整读完才发结束块,
    中途中止时客户端能识别响应不完整。"""
    sent = 0
    while not resp.isclosed():  # 读完(含长度为 0)后 http.client 会关掉连接,不能再 settimeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("proxy response deadline exceeded")
        if sock is not None:
            sock.settimeout(min(30.0, remaining))
        chunk = resp.read1(min(PROXY_STREAM_CHUNK, max_bytes - sent + 1))
        if not chunk:
            break
        sent += len(chunk)
        if sent > max_bytes:
            raise _ProxyResponseTooLarge(f"upstream response exceeds {max_bytes} bytes")
        _write_before(client_sock, wfile, b"%x\r\n%s\r\n" % (len(chunk), chunk) if chunked else chunk,
                      deadline)
    if resp.length:  # 声明了 Content-Length 但上游提前关闭
        raise http.client.IncompleteRead(b"", resp.length)
    if chunked:
        _write_before(client_sock, wfile, b"0\r\n\r\n", deadline)
    return sent


class _DeadlineGuard:
    """整次请求总时限:到点对上游 socket shutdown,打断 getresponse()/读 chunk 头/trailer 等
    http.client 内部的多次阻塞读(逐字节涂抹时单次 socket 超时拦不住)。"""

    def __init__(self, sock, seconds: float):
        self.fired = False
        self._sock = sock
        self._timer = _threading.Timer(max(seconds, 0.0), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def _fire(self) -> None:
        self.fired = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def cancel(self) -> None:
        self._timer.cancel()


WS_HANDSHAKE_MAX_BYTES = 64 * 1024
# 隧道期间两侧 socket 的有限写超时:对端不读时 sendall 超时即结束隧道,不会永久占住线程。
WS_TUNNEL_WRITE_TIMEOUT_S = 30.0
_WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class _WsHandshakeRejected(Exception):
    def __init__(self, status: int):
        super().__init__(f"upstream answered {status} instead of 101")
        self.status = status


def _ws_accept(key: str) -> str:
    return base64.b64encode(hashlib.sha1(key.strip().encode() + _WS_GUID).digest()).decode()


def _read_ws_handshake(up, deadline: float, key: str) -> bytes:
    """读并校验上游对 Upgrade 请求的响应头(限 64 KiB、限总时限 deadline)。
    只接受符合 RFC 6455 的 101(Upgrade: websocket、Connection 含 upgrade、
    Sec-WebSocket-Accept 与请求的 key 匹配);其余一律不进隧道,避免普通 HTTP 响应
    借 Upgrade 路径绕过响应大小/时限。返回已读到的原始字节(响应头 + 其后已到达的帧)。"""
    buf = b""
    while True:
        end = buf.find(b"\r\n\r\n")
        if end >= 0:
            break
        if len(buf) >= WS_HANDSHAKE_MAX_BYTES + 4:
            raise ValueError("websocket handshake response too large")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("websocket handshake timed out")
        up.settimeout(remaining)
        data = up.recv(min(4096, WS_HANDSHAKE_MAX_BYTES + 4 - len(buf)))
        if not data:
            raise ConnectionError("upstream closed during websocket handshake")
        buf += data
    if end + 4 > WS_HANDSHAKE_MAX_BYTES:
        raise ValueError("websocket handshake response too large")
    lines = buf[:end].decode("latin-1").split("\r\n")
    parts = lines[0].split(None, 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/") or not parts[1].isdigit():
        raise ValueError("malformed websocket handshake response")
    if int(parts[1]) != 101:
        raise _WsHandshakeRejected(int(parts[1]))
    headers: dict[str, list[str]] = {}
    for ln in lines[1:]:
        k, sep, v = ln.partition(":")
        if not sep:
            raise ValueError("malformed websocket handshake header")
        headers.setdefault(k.strip().lower(), []).append(v.strip())

    def tokens(name: str) -> set[str]:
        return {t.strip().lower() for v in headers.get(name, []) for t in v.split(",")}

    if "websocket" not in tokens("upgrade") or "upgrade" not in tokens("connection"):
        raise ValueError("101 response lacks Upgrade: websocket / Connection: upgrade")
    if headers.get("sec-websocket-accept") != [_ws_accept(key)]:
        raise ValueError("101 response has a missing or wrong Sec-WebSocket-Accept")
    return buf


class _NullSock:
    """有界缓冲(spool)时给 _relay_proxy_body 的占位客户端 socket。"""

    def settimeout(self, _t) -> None:
        pass


class Handler(BaseHTTPRequestHandler):

    def _route_path(self) -> str:
        """指标/trace 用的路径:预览子域名上的 guest 路径归一为 /s/ 路由,避免标签基数无限增长。"""
        headers = getattr(self, "headers", None)
        if headers is not None and _preview_host_target(headers.get("Host", "")) is not None:
            return "/s/{id}/{port}/"
        return getattr(self, "path", "")

    def parse_request(self) -> bool:
        parsed = super().parse_request()
        if parsed:
            self.request_id = new_request_id(self.headers.get("X-Request-ID"))
            self._otel_span, self._otel_token = start_server_span(
                self.headers, self.command, self._route_path()
            )
        return parsed

    def handle_one_request(self) -> None:
        started = time.monotonic()
        self._response_status = 500
        self.command = None
        self.path = None
        self._otel_span = None
        self._otel_token = None
        try:
            super().handle_one_request()
        finally:
            if getattr(self, "command", None) and getattr(self, "path", None):
                duration = time.monotonic() - started
                route = record_http(
                    self.command, self._route_path(), self._response_status, duration
                )
                if route not in {"/livez", "/readyz", "/metrics"}:
                    log_event(
                        "info", "http_request",
                        method=self.command,
                        route=route,
                        status=self._response_status,
                        duration_ms=round(duration * 1000, 3),
                    )
            finish_server_span(
                self._otel_span, self._otel_token, self._response_status
            )

    def send_response(self, code: int, message=None) -> None:
        self._response_status = code
        super().send_response(code, message)

    def end_headers(self) -> None:
        if request_id := getattr(self, "request_id", ""):
            self.send_header("X-Request-ID", request_id)
        super().end_headers()

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            n = 0
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _respond_with_reply_budget(self, produce) -> None:
        """exec/文件类响应:node-agent 回包内存预算一直持有到响应写完;写给客户端有总时限
        (sendall 的超时是总时长),慢读客户端撑不住预算超过 RESPONSE_WRITE_TIMEOUT_S。"""
        with reply_budget.reservation():
            try:
                code, result = produce()
            except reply_budget.ReplyBudgetExceeded as e:
                code, result = 503, {
                    "error": str(e),
                    "note": "the command may already have executed; do not blindly retry",
                }
            self.connection.settimeout(RESPONSE_WRITE_TIMEOUT_S)
            try:
                self._send(code, result)
            except OSError:  # 客户端慢/断开:放弃这次响应,释放预算
                self.close_connection = True

    def _send_internal_error(self, exc: Exception) -> None:
        log_event(
            "error", "request_failed",
            method=getattr(self, "command", ""),
            route=normalize_route(self._route_path() or ""),
            error_type=type(exc).__name__,
        )
        self._send(500, {"error": str(exc)})

    def _parts(self) -> list[str]:
        return urlparse(self.path).path.strip("/").split("/")

    def _qs(self) -> dict:
        return parse_qs(urlparse(self.path).query)

    # 端口暴露鉴权(#5):EXPOSE_TOKEN 非空时校验 token。
    # 来源优先级:query ?token= > Cookie sbx_token= > Header X-Sbx-Token。
    # 返回 (ok, set_cookie_token)。set_cookie_token 非空表示应把它种进 Cookie。
    def _check_expose_token(self, parsed, sid: str, port: int,
                            allow_cookie: bool = True) -> tuple[bool, str]:
        """URL ?token= 与 Cookie 只接受绑定本 (sid, port) 的预览能力(guest 页面可读 URL,
        集群共享的 EXPOSE_TOKEN 不能出现在那里);X-Sbx-Token 头(非浏览器客户端)另接受 EXPOSE_TOKEN。
        返回 (ok, 要种进 Cookie 的能力)。"""
        if not EXPOSE_TOKEN:
            return True, ""  # 未启用 → 公开
        q = parse_qs(parsed.query)
        qtok = (q.get("token") or [""])[0]
        if qtok:
            ok = verify_preview_cap(qtok, sid, port) is not None
            return ok, (qtok if ok else "")
        # Cookie(环境凭证;opaque origin 页面发起的浏览器 WebSocket 握手不接受,见 _maybe_proxy)
        cookie = self.headers.get("Cookie", "") if allow_cookie else ""
        for kv in cookie.split(";"):
            if "=" in kv:
                k, v = kv.strip().split("=", 1)
                if k == "sbx_token" and verify_preview_cap(v, sid, port) is not None:
                    return True, ""
        # Header
        htok = self.headers.get("X-Sbx-Token", "")
        if _token_eq(htok, EXPOSE_TOKEN) or verify_preview_cap(htok, sid, port) is not None:
            return True, ""
        return False, ""

    # 网关已消费的预览凭证不转发给 guest(guest 不应看到访问它所用的凭证)。
    # 仅在启用 EXPOSE_TOKEN 时剥离;未启用时 token/sbx_token 属于应用自身,原样透传。
    _EXPOSE_HEADER = "x-sbx-token"
    # 发给网关本身的凭证头(Bearer API key / 代理凭证 / 预览凭证):永不转发给 guest(Continuum 复测)
    _GATEWAY_CRED_HEADERS = frozenset({"authorization", "proxy-authorization", _EXPOSE_HEADER})
    _EXPOSE_COOKIE = "sbx_token"
    _EXPOSE_QUERY  = "token"

    @staticmethod
    def _strip_expose_query(query: str) -> str:
        # 参数名按 parse_qs 的同一规则解码后比较(_check_expose_token 也是解码后取值),
        # 防止 ?tok%65n= 这类编码写法通过校验却被原样转发。
        if not EXPOSE_TOKEN or not query:
            return query
        kept = [kv for kv in query.split("&")
                if unquote_plus(kv.split("=", 1)[0]) != Handler._EXPOSE_QUERY]
        return "&".join(kept)

    @staticmethod
    def _strip_expose_from_url(url: str) -> str:
        """Referer 等头里的完整 URL 也会带上 ?token=,一并剥离。"""
        try:
            u = urlparse(url)
        except ValueError:
            return ""
        if not u.query:
            return url
        return u._replace(query=Handler._strip_expose_query(u.query)).geturl()

    def _forward_headers(self, cookie_ns: str | None = "",
                         ambient: bool = True) -> list[tuple[str, str]]:
        """待转发的客户端请求头(未做 hop-by-hop 过滤),已剥离预览凭证。
        cookie_ns:None = 不转发任何 Cookie;"" = 转发全部(网关 sbx_token 除外);
        非空 = 只转发带本沙盒命名空间前缀的 Cookie(去掉前缀后),其余(旧的根路径 Cookie、
        控制面/其他应用/其他沙盒的 Cookie)一律丢弃。
        ambient=False:不转发浏览器自动附带的 Cookie。
        Authorization / Proxy-Authorization / X-Sbx-Token 是客户端对网关(控制面 API key、预览凭证)
        的凭证,任何预览模式下都不转发给 guest;guest 应用要自己的凭证请用 Cookie 或自定义头。"""
        out: list[tuple[str, str]] = []
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in self._GATEWAY_CRED_HEADERS:
                continue
            if EXPOSE_TOKEN and lk == "referer":
                v = self._strip_expose_from_url(v)
                if not v:
                    continue
            if lk == "cookie" and not ambient:
                continue
            if lk == "cookie" and cookie_ns is None:
                continue
            if lk == "cookie" and cookie_ns:
                kept = []
                for p in v.split(";"):
                    name, sep, val = p.strip().partition("=")
                    orig = _un_ns_cookie_name(name.strip(), cookie_ns) if sep else None
                    if orig is not None:
                        kept.append(f"{orig}={val}")
                v = "; ".join(kept)
                if not v:
                    continue
            elif EXPOSE_TOKEN and lk == "cookie":
                parts = [p for p in v.split(";")
                         if p.strip().split("=", 1)[0] != self._EXPOSE_COOKIE]
                v = ";".join(parts).strip()
                if not v:
                    continue
            out.append((k, v))
        return out

    # ---------- 端口暴露反代 /s/{sid}/{port}/{rest} ----------
    # 命中则透传到沙盒服务并返回 True。**不走 Bearer 鉴权**(浏览器打开 web 预览不带 API key);
    # 改由 EXPOSE_TOKEN 可选把关(见 _check_expose_token):留空=公开(demo),设置=需 token。
    def _maybe_proxy(self) -> bool:
        parsed = urlparse(self.path)
        preview = _preview_host_target(self.headers.get("Host", ""))
        if preview is not None:
            # 每沙盒独立 origin:预览子域名上的一切请求只走反代,绝不落到控制面 API。
            sid, port = preview
            if not sid:
                self._send(404, {"error": "not found"}); return True
            # 不用 parsed.path:以 // 开头的路径会被 urlparse 当成 netloc 而丢一段
            rest = self.path.split("?", 1)[0].split("#", 1)[0].lstrip("/")
            cookie_path = "/"
        else:
            parts = parsed.path.strip("/").split("/")
            if len(parts) < 3 or parts[0] != "s":
                return False
            sid, port_s = parts[1], parts[2]
            rest = "/".join(parts[3:])
            try:
                port = int(port_s)
            except ValueError:
                self._send(400, {"error": "bad port"}); return True
            if _preview_auth_unsupported():
                # 先于 308:预览鉴权在未完全隔离时不受支持,不能把浏览器(含 WS)重定向到注定失败的 origin
                self._send(403, {"error": "preview_auth_requires_isolated_origin",
                                 "hint": _OPAQUE_AUTH_MSG})
                return True
            if PREVIEW_DOMAIN:
                # 已配置独立预览域名:共享 origin 的 /s/ 不再提供内容,跳转到该沙盒自己的 origin。
                if not _PREVIEW_SID_RE.match(sid) or not 0 < port < 65536:
                    self._send(404, {"error": "not found"}); return True
                prefix = f"/s/{sid}/{port_s}"
                tail = parsed.path[len(prefix):] if parsed.path.startswith(prefix) else "/"
                tail = "/" + tail.lstrip("/")
                qs = f"?{parsed.query}" if parsed.query else ""
                self.send_response(308)
                self.send_header("Location", f"{PREVIEW_SCHEME}://{sid}-{port}."
                                             f"{PREVIEW_DOMAIN}{tail}{qs}")
                # 迁移:清掉旧共享 origin 上残留的浏览器状态(含旧版可能装下的 service worker)。
                # 浏览器只在安全上下文(HTTPS/localhost)处理该头,见 docs/deploy.md。
                # 不清 "cookies":它作用于整个可注册域,会误伤同域的其他应用登录态。
                self.send_header("Clear-Site-Data", '"cache", "storage"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return True
            cookie_path = f"/s/{sid}/{port}/"

        isolated = _preview_fully_isolated()
        if _preview_auth_unsupported():
            self._send(403, {"error": "preview_auth_requires_isolated_origin",
                             "hint": _OPAQUE_AUTH_MSG})
            return True
        if not isolated and self.headers.get("Service-Worker", "").lower() == "script":
            # opaque origin 页面本就注册不了 service worker;这里拦的是升级前在共享 origin 上
            # 装下的旧 worker 的更新检查:404 让浏览器注销它,并清掉该 origin 的存储。
            self.send_response(404)
            self.send_header("Clear-Site-Data", '"storage"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True

        is_ws = "upgrade" in self.headers.get("Connection", "").lower() and \
            self.headers.get("Upgrade", "").lower() == "websocket"
        origin = self.headers.get("Origin")
        # 完全隔离(独立 origin + 已断言 PSL):浏览器握手的 Origin 必须是本沙盒规范 origin。
        # 放在 resolve_proxy_target 之前:被拒的握手不能唤醒 guest。
        if is_ws and isolated and origin is not None and \
           not _is_own_preview_origin(origin, sid, port, self.headers.get("Host", "")):
            self._send(403, {"error": "cross-origin websocket rejected"}); return True
        # 否则预览页是 opaque origin(Origin: null,无法区分是哪个沙盒的页面),CSP 也管不住
        # WebSocket:浏览器发起的握手不带任何环境凭证(不接受 sbx_token Cookie,不转发 Cookie /
        # Authorization),须显式带绑定本 (sid, port) 的能力(?token= / X-Sbx-Token)。
        # 于是跨沙盒页面发起的握手拿不到受害者的任何凭证,与攻击者直接连接无异。
        opaque_browser_ws = is_ws and not isolated and origin is not None
        cookie_ns = _preview_cookie_ns(sid, port)

        ok, set_cookie = self._check_expose_token(parsed, sid, port,
                                                  allow_cookie=not opaque_browser_ws)
        if not ok:
            self._send(401, {"error": "unauthorized",
                             "hint": "open the preview via GET /sandboxes/{id}/preview?port="})
            return True

        target = resolve_proxy_target(sid, port)
        if target[0] != 200:
            self._send(target[0], target[1]); return True
        _, node_host, up_prefix = target

        fwd_query = self._strip_expose_query(parsed.query)
        qs = f"?{fwd_query}" if fwd_query else ""
        upstream_path = f"{up_prefix}/{rest}{qs}"

        # WebSocket / Upgrade:开原始 socket 到 node-agent,重放请求后双向透传。
        if is_ws:
            return self._tunnel_ws(sid, node_host, upstream_path, cookie_path,
                                   cookie_ns, not opaque_browser_ws)

        try:
            n = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            n = 0
        req_body = self.rfile.read(n) if n else None

        hop = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailers", "transfer-encoding", "upgrade", "host"}
        fwd = {k: v for k, v in self._forward_headers(cookie_ns)
               if k.lower() not in hop and k.lower() not in node_agent_auth.AUTH_HEADERS}
        fwd["X-Request-ID"] = getattr(self, "request_id", "")
        inject_trace_headers(fwd)
        deadline = time.monotonic() + PROXY_RESPONSE_DEADLINE_S
        conn = guard = resp = None
        try:
            try:
                # 转发给 node-agent 的请求由控制面签名(外部客户端自带的同名头已在上面剔除)
                fwd.update(node_agent_auth.signed_headers(self.command, upstream_path, req_body))
                conn = http.client.HTTPConnection(node_host, timeout=min(30, PROXY_RESPONSE_DEADLINE_S))
                conn.connect()
                sock = conn.sock  # getresponse() 遇 close 语义会清掉 conn.sock,先留引用用于逐块限时
                guard = _DeadlineGuard(sock, deadline - time.monotonic())
                conn.request(self.command, upstream_path, body=req_body, headers=fwd)
                resp = conn.getresponse()
                if guard.fired:  # shutdown 会让头部读到"正常 EOF",http.client 不报错
                    raise TimeoutError("proxy response deadline exceeded")
                length = resp.length  # Content-Length 已知时为 int;chunked / 读到 EOF 时为 None
                if length is not None and length > MAX_PROXY_RESPONSE_BYTES:
                    raise _ProxyResponseTooLarge(
                        f"upstream Content-Length {length} > {MAX_PROXY_RESPONSE_BYTES}")
                spooled = None
                if length is None and self.request_version != "HTTP/1.1":
                    buf = io.BytesIO()
                    _relay_proxy_body(resp, sock, buf, _NullSock(), deadline,
                                      min(MAX_PROXY_RESPONSE_BYTES, PROXY_HTTP10_SPOOL_BYTES))
                    if guard.fired:
                        raise TimeoutError("proxy response deadline exceeded")
                    spooled = buf.getvalue()
                    length = len(spooled)
            except Exception as e:
                self.connection.settimeout(10)  # 错误响应很小,单独给一个有界的写超时
                self._send(502, {"error": "node-agent unreachable", "hint": str(e)})
                return True

            # 长度未知:HTTP/1.1 客户端用 chunked 回写(中止时不发结束块,客户端可识别截断);
            # HTTP/1.0 客户端已在上面有界缓冲并改用 Content-Length。
            chunked = length is None and self.request_version == "HTTP/1.1"
            if chunked:
                self.protocol_version = "HTTP/1.1"
            self.close_connection = True
            self.send_response(resp.status)
            # 不原样转发 guest 响应头:白名单 + Set-Cookie 收窄到本沙盒 + 隔离头(Continuum #7)
            for k, v in _filter_preview_headers(resp.getheaders(), cookie_path,
                                                cookie_ns=cookie_ns):
                self.send_header(k, v)
            if length is not None:
                self.send_header("Content-Length", str(length))
            elif chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            # 首次用 ?token= 通过校验 → 种 Cookie,后续子请求(JS/CSS/XHR)自动带,免重复带 token。
            if set_cookie:
                # Cookie 里也只放绑定本 (sid, port) 的能力,路径限定在本沙盒端口
                max_age = max(0, (verify_preview_cap(set_cookie, sid, port) or 0) - int(time.time()))
                secure = "; Secure" if preview is not None and PREVIEW_SCHEME == "https" else ""
                self.send_header("Set-Cookie", f"sbx_token={set_cookie}; Path={cookie_path}; "
                                               f"Max-Age={max_age}; HttpOnly{secure}")
            _write_deadline = deadline - time.monotonic()
            if _write_deadline <= 0:
                raise TimeoutError("proxy response deadline exceeded")
            self.connection.settimeout(_write_deadline)  # end_headers 一次性写出响应头
            self.end_headers()
            if spooled is not None:
                _write_before(self.connection, self.wfile, spooled, deadline)
            else:
                _relay_proxy_body(resp, sock, self.wfile, self.connection, deadline,
                                  MAX_PROXY_RESPONSE_BYTES, chunked)
            if guard.fired:  # 总时限到点时 shutdown 会让读到"正常 EOF",不能当作完整响应
                raise TimeoutError("proxy response deadline exceeded")
        except Exception as e:
            # 头可能已发出,无法改状态码:直接关闭连接。Content-Length 不足或缺 chunked 结束块,
            # 客户端可识别截断。
            self.close_connection = True
            print(f"[proxy] abort {sid}:{port}: {e!r}", flush=True)
        finally:
            if guard is not None:
                guard.cancel()
            if resp is not None:
                resp.close()
            if conn is not None:
                conn.close()
        return True

    def _tunnel_ws(self, sid: str, node_host: str, upstream_path: str,
                   cookie_path: str, cookie_ns: str = "",
                   ambient: bool = True) -> bool:
        """WebSocket 反代:向 node-agent 建原始 TCP,重放请求(含 Upgrade 头),再双向透传。"""
        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key:
            self._send(400, {"error": "missing Sec-WebSocket-Key"})
            return True
        host, _, port_s = node_host.partition(":")
        try:
            agent_auth_headers = node_agent_auth.signed_headers(self.command, upstream_path)
        except RuntimeError as e:
            self._send(503, {"error": "node-agent auth not configured", "hint": str(e)})
            return True
        try:
            up = socket.create_connection((host, int(port_s or NODE_AGENT_PORT)), timeout=10)
        except OSError as e:
            self._send(502, {"error": "ws node-agent unreachable", "hint": str(e)})
            return True
        lines = [f"{self.command} {upstream_path} HTTP/1.1"]
        for k, v in self._forward_headers(cookie_ns, ambient=ambient):
            if k.lower() in {"host", "x-request-id"} or k.lower() in node_agent_auth.AUTH_HEADERS:
                continue
            lines.append(f"{k}: {v}")
        lines.append(f"Host: {node_host}")
        lines.append(f"X-Request-ID: {getattr(self, 'request_id', '')}")
        for k, v in agent_auth_headers.items():
            lines.append(f"{k}: {v}")
        trace_headers: dict[str, str] = {}
        inject_trace_headers(trace_headers)
        if traceparent := trace_headers.get("traceparent"):
            lines.append(f"traceparent: {traceparent}")
        deadline = time.monotonic() + min(30.0, PROXY_RESPONSE_DEADLINE_S)
        try:
            try:
                up.settimeout(max(deadline - time.monotonic(), 0.001))
                up.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
                head = _read_ws_handshake(up, deadline, key)
            except _WsHandshakeRejected as e:
                # 非 101 的普通响应不进隧道(否则绕过响应大小/时限);回网关错误
                self.connection.settimeout(10)
                self._send(502, {"error": "ws upgrade rejected by upstream", "status": e.status})
                return True
            except Exception as e:
                self.connection.settimeout(10)
                self._send(502, {"error": "ws node-agent handshake failed", "hint": str(e)})
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("websocket handshake timed out")
            # 101 响应头(及其后已读到的字节)在握手时限内回给 client,再双向透传;
            # 隧道期间两侧保持有限写超时
            # 101 响应头同样按白名单过滤、收窄 Set-Cookie、附隔离头(Continuum #7)
            head = _filter_ws_handshake(head, cookie_path, cookie_ns)
            self.connection.settimeout(remaining)
            self.connection.sendall(head)
            self._response_status = 101   # 绕过了 send_response,手动记下供访问日志/指标
            up.settimeout(WS_TUNNEL_WRITE_TIMEOUT_S)
            self.connection.settimeout(WS_TUNNEL_WRITE_TIMEOUT_S)
            with _idle_detector.connection(sid):
                _raw_tunnel(
                    self.connection,
                    up,
                    on_activity=lambda: _touch_activity(sid),
                    heartbeat_s=max(1.0, min(5.0, _idle_detector.idle_s / 3)),
                )
        except Exception as e:
            self.close_connection = True
            print(f"[proxy] ws abort {sid}: {e!r}", flush=True)
        finally:
            up.close()
        return True

    def do_GET(self):
        if self._maybe_proxy():
            return
        if not _check_auth(self):
            return
        try:
            self._handle_get()
        except Exception as e:
            self._send_internal_error(e)

    def do_POST(self):
        if self._maybe_proxy():
            return
        if not _check_auth(self):
            return
        try:
            self._handle_post()
        except Exception as e:
            self._send_internal_error(e)

    def do_DELETE(self):
        if self._maybe_proxy():
            return
        if not _check_auth(self):
            return
        try:
            self._handle_delete()
        except Exception as e:
            self._send_internal_error(e)

    def do_PUT(self):
        # /s/ 反代优先;否则走鉴权 + PUT 业务(文件上传)
        if self._maybe_proxy():
            return
        if not _check_auth(self):
            return
        try:
            self._handle_put()
        except Exception as e:
            self._send_internal_error(e)

    # web 应用常用的其余 method —— 仅服务 /s/ 反代
    def _proxy_only(self):
        if self._maybe_proxy():
            return
        self._send(404, {"error": "not found"})

    do_PATCH   = _proxy_only
    do_OPTIONS = _proxy_only
    do_HEAD    = _proxy_only

    def _handle_get(self):
        p = self._parts()

        if p == ["metrics"]:
            body, content_type = metrics_payload()
            return self._send_bytes(200, body, content_type)

        if p == ["livez"]:
            code, result = health_report(require_dependencies=False)
            return self._send(code, result)

        if p == ["readyz"]:
            code, result = health_report(require_dependencies=True)
            return self._send(code, result)

        # GET /capabilities
        if p == ["capabilities"]:
            caps = _driver.capabilities()
            return self._send(200, {
                "driver": _DRIVER_NAME,
                "suspend_resume": caps.suspend_resume,
                "warm_pool": caps.warm_pool,
                "migrate": caps.migrate,
            })

        # GET /admin/* — 只读聚合视图(portal Dashboard),仅限 admin key
        if p and p[0] == "admin":
            if not _require_admin(self):
                return
            if p == ["admin", "sandboxes"]:
                code, result = admin_sandboxes()
                return self._send(code, result)
            if p == ["admin", "nodes"]:
                code, result = admin_nodes()
                return self._send(code, result)
            if p == ["admin", "stats"]:
                code, result = admin_stats()
                return self._send(code, result)
            if p == ["admin", "events"]:
                qs    = self._qs()
                sid   = (qs.get("id") or [None])[0]
                limit = int((qs.get("limit") or ["100"])[0])
                code, result = admin_events(sid, limit)
                return self._send(code, result)
            if p == ["admin", "cluster"]:
                code, result = admin_cluster()
                return self._send(code, result)
            if p == ["admin", "images"]:
                code, result = admin_images()
                return self._send(code, result)
            return self._send(404, {"error": "not found"})

        # GET /sandboxes
        if p == ["sandboxes"]:
            ct = _get_caller_tenant(self)
            requested = (self._qs().get("tenant_id") or [None])[0]
            if _caller_is_admin(ct):
                tenant = requested or _ADMIN_TENANT
            elif ct is None:
                return self._send(401, {"error": "unauthorized"})
            elif requested not in (None, "", ct):
                return self._send(403, {"error": "forbidden",
                                        "hint": "can only list the tenant bound to the API key"})
            else:
                tenant = ct
            return self._send(200, {"sandboxes": db.list_by_tenant(tenant)})

        if len(p) >= 2 and p[0] == "sandboxes":
            sid = p[1]
            ct = _get_caller_tenant(self)

            # GET /sandboxes/{id}/wait?state=running&timeout=30
            if len(p) == 3 and p[2] == "wait":
                qs      = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                target  = (qs.get("state") or ["running"])[0] or "running"
                # 缺省 → 30;显式给出(含空值)则必须是合法数字,否则 400
                timeout = _parse_wait_timeout(qs["timeout"][0] if "timeout" in qs else "30")
                if timeout is None:
                    return self._send(400, {
                        "error": f"timeout must be an integer in [0, {WAIT_MAX_TIMEOUT_S}]"})
                code, result = wait_sandbox(sid, target, timeout, ct)
                return self._send(code, result)

            # GET /sandboxes/{id}/locate
            if len(p) == 3 and p[2] == "locate":
                record = db.get(sid)
                if not record:
                    return self._send(404, {"error": "not found"})
                if (denied := _check_tenant_access(record, ct)):
                    return self._send(*denied)
                state = _driver.get_runtime_state(sid, record)
                return self._send(200, {**record, "runtime_state": state})

            # GET /sandboxes/{id}/preview?port=N  签发该沙盒端口的预览 URL(含绑定 sid+port 的短期能力)
            if len(p) == 3 and p[2] == "preview":
                code, result = preview_url(sid, (self._qs().get("port") or [""])[0], ct)
                return self._send(code, result)

            # GET /sandboxes/{id}/files?path=/abs/path  下载(返回 content_b64)
            if len(p) == 3 and p[2] == "files":
                path = (self._qs().get("path") or [""])[0]
                if not path:
                    return self._send(400, {"error": "missing ?path="})
                return self._respond_with_reply_budget(
                    lambda: download_file(sid, path, ct))

            # GET /sandboxes/{id}
            if len(p) != 2:
                return self._send(404, {"error": "not found"})
            record = db.get(sid)
            if not record:
                return self._send(404, {"error": "not found"})
            if (denied := _check_tenant_access(record, ct)):
                return self._send(*denied)
            return self._send(200, record)

        # GET /
        self._send(200, {
            "service": "sandbox-control-plane",
            "driver":  _DRIVER_NAME,
            "endpoints": [
                "POST   /sandboxes",
                "GET    /sandboxes",
                "GET    /sandboxes/{id}",
                "GET    /sandboxes/{id}/wait?state=running&timeout=30",
                "DELETE /sandboxes/{id}",
                "POST   /sandboxes/{id}/suspend",
                "POST   /sandboxes/{id}/resume",
                "POST   /sandboxes/{id}/exec",
                "GET    /sandboxes/{id}/locate",
                "GET    /sandboxes/{id}/preview?port=",
                "GET    /capabilities",
                "GET    /admin/sandboxes",
                "GET    /admin/nodes",
                "GET    /admin/stats",
                "GET    /admin/events?id=&limit=",
                "GET    /admin/cluster",
                "GET    /admin/images",
                "ANY    /s/{id}/{port}/{path}  (sandbox port proxy)",
                "PUT    /sandboxes/{id}/files?path=  (upload, body: content_b64)",
                "GET    /sandboxes/{id}/files?path=  (download → content_b64)",
            ],
        })

    def _handle_post(self):
        p = self._parts()

        # POST /sandboxes
        if p == ["sandboxes"]:
            code, result = create_sandbox(self._body(), _get_caller_tenant(self))
            return self._send(code, result)

        if len(p) == 3 and p[0] == "sandboxes":
            sid    = p[1]
            action = p[2]

            ct = _get_caller_tenant(self)

            if action == "suspend":
                code, result = suspend_sandbox(sid, ct)
                return self._send(code, result)

            if action == "resume":
                code, result = resume_sandbox(sid, ct)
                return self._send(code, result)

            if action == "exec":
                cmd = self._body().get("cmd", "echo no-cmd")
                return self._respond_with_reply_budget(
                    lambda: exec_sandbox(sid, cmd, ct))

        self._send(404, {"error": "not found"})

    def _handle_delete(self):
        p = self._parts()
        if len(p) == 2 and p[0] == "sandboxes":
            ct = _get_caller_tenant(self)
            code, result = destroy_sandbox(p[1], ct)
            return self._send(code, result)
        self._send(404, {"error": "not found"})

    def _handle_put(self):
        p = self._parts()
        # PUT /sandboxes/{id}/files?path=/abs/path  body: {content_b64}  上传
        if len(p) == 3 and p[0] == "sandboxes" and p[2] == "files":
            path = (self._qs().get("path") or [""])[0]
            if not path:
                return self._send(400, {"error": "missing ?path="})
            body = self._body()
            content_b64 = body.get("content_b64", "")
            if not content_b64:
                return self._send(400, {"error": "missing content_b64"})
            return self._respond_with_reply_budget(
                lambda: upload_file(p[1], path, content_b64, _get_caller_tenant(self)))
        self._send(404, {"error": "not found"})


if __name__ == "__main__":
    print(f"控制面 API [{_DRIVER_NAME} driver] 在 http://{LISTEN_HOST}:{LISTEN_PORT}")
    ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler).serve_forever()
