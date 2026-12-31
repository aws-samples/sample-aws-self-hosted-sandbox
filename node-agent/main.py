#!/usr/bin/env python3
"""
node-agent — 每台 .metal 节点上的 on-host 执行手。

职责(只做本地操作,状态读写全走控制面 / DynamoDB):
  - 启动 / 销毁 Firecracker microVM(用 jailer 包裹)
  - 管理 tap 网络(tap_idx 由控制面分配,不再自分配)
  - 触发快照创建(本地)+ 异步上传 S3
  - 从 S3 拉快照三件套恢复 microVM

接口:
  POST /vm/create   {id, rootfs_path, tap_idx, cpu, mem_mib, kernel, env}
  POST /vm/destroy  {id}
  POST /vm/suspend  {id, snapshot_local_path, s3_prefix}
  POST /vm/resume   {id, snapshot_local_path, rootfs_path, tap_idx, s3_prefix}
  POST /vm/exec     {id, cmd}
  GET  /vm/{id}     → {pid, state, ip}
  GET  /health      → {node_id, free_mem_mib, vm_count}

安全(V2401449830):node-agent 是 root 宿主执行面,只允许控制面调用。
  - 除 /health /livez /readyz /metrics 外,所有路由要求 HMAC 签名(agent_auth.py),
    且来源必须在 ALLOWED_CALLER_CIDR 内(空 = 拒绝);guest tap 网段 172.18.0.0/16 一律拒绝。
  - 只监听节点管理网卡 IP(不再 0.0.0.0);启动时安装 SBX-GUEST-IN/FWD iptables 链,
    guest 无法访问宿主端口 / IMDS / 其他 guest / 其他节点 node-agent。
  - 请求里的 id / 宿主路径 / s3_prefix 必须符合服务端路径约定(见"请求参数校验")。
  - /reclaim/simulate、/reclaim/reset 仅 NODE_AGENT_ENABLE_TEST_HOOKS=1 时可用。
  任一前置条件缺失(密钥、白名单、防火墙)即拒绝启动。

运行(需 root,在 .metal 宿主;生产走 terraform stage2 的 DaemonSet):
  sudo env NODE_AGENT_AUTH_KEY_FILE=/etc/sbx/node-agent.key \
           ALLOWED_CALLER_CIDR=10.0.0.0/16 SNAPSHOT_S3_BUCKET=<bucket> \
           python3 main.py   # 默认 <节点内网 IP>:8002
  密钥文件(>=32 字节,root 0600)须与控制面 NODE_AGENT_AUTH_KEY 一致。宿主进程模式下 aws CLI
  使用实例角色:该角色只应授予快照桶 sbx/ 前缀的读写(同 stage2 aws_iam_role_policy.node_agent),
  不要挂 AmazonS3ReadOnlyAccess 之类的宽权限。
"""
from __future__ import annotations

import base64
import http.client
import hashlib
import hmac
import ipaddress
import io
import json
import os
import re
import signal
import shlex
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlparse

from observability import (
    FC_RESUME_INFLIGHT,
    NODE_HEARTBEAT_ERRORS,
    finish_server_span,
    log_event,
    metrics_payload,
    new_request_id,
    normalize_route,
    record_fc_operation,
    record_http,
    record_restore_mode,
    record_resume_stage,
    record_security_event,
    record_snapshot_error,
    record_snapshot_legacy_migration,
    record_snapshot_transfer,
    record_snapshot_verify,
    record_balloon_adjustment,
    refresh_balloon_metrics,
    refresh_node_metrics,
    start_server_span,
)

import balloon as balloon_ctl

import agent_auth
import guest_relay

# ---------- 配置 ----------
LISTEN_PORT  = int(os.environ.get("NODE_AGENT_PORT", "8002"))
# 监听地址:默认绑本节点主网卡内网 IP(管理面,见 _listen_host),不再绑 0.0.0.0。
# DaemonSet 用 status.hostIP 显式注入。注意 Linux 弱主机模型下 guest 仍能经 tap 网关
# 访问宿主任意本地地址,真正挡住 guest 的是 _install_guest_firewall 的 INPUT 规则 + 签名鉴权。
LISTEN_HOST  = os.environ.get("NODE_AGENT_LISTEN_HOST", "")
# 允许调用受保护路由的来源 CIDR(逗号分隔)。空 = 全部拒绝(fail closed);
# 生产设为控制面 Pod 所在网段(terraform stage2 默认集群 VPC CIDR)。
ALLOWED_CALLER_CIDR = os.environ.get("ALLOWED_CALLER_CIDR", "")
# 永远拒绝的来源 CIDR:guest tap 网段(172.18.x / tap_idx>255 时 172.19.x,见 _tap_addresses),
# 对所有路由(含健康检查)生效。
DENIED_CALLER_CIDR  = os.environ.get("DENIED_CALLER_CIDR", "172.18.0.0/16,172.19.0.0/16")
# 控制面 ↔ node-agent 共享的 HMAC 密钥(见 agent_auth.py)。缺失则拒绝启动。
_AUTH = agent_auth.Verifier(
    agent_auth.load_key(os.environ.get("NODE_AGENT_AUTH_KEY", ""),
                        os.environ.get("NODE_AGENT_AUTH_KEY_FILE", "")),
    max_skew_s=int(os.environ.get("NODE_AGENT_AUTH_MAX_SKEW_S", "300")),
)
# /reclaim/simulate、/reclaim/reset 仅测试用,生产默认关闭(返回 404)。
ENABLE_TEST_HOOKS = os.environ.get("NODE_AGENT_ENABLE_TEST_HOOKS", "0").lower() in ("1", "true")
# 启动时安装宿主 iptables 规则隔离 guest(禁止 guest 访问宿主/IMDS/其他 guest/其他节点 agent)。
GUEST_FIREWALL = os.environ.get("NODE_AGENT_GUEST_FIREWALL", "1").lower() in ("1", "true")
# 快照 S3 桶:s3_prefix 只允许 s3://{SNAPSHOT_S3_BUCKET}/sbx/{id}/,未配置则不允许任何 S3 前缀。
SNAPSHOT_S3_BUCKET = os.environ.get("SNAPSHOT_S3_BUCKET", "").strip()
# 控制类请求(/vm/*、/reclaim/*)body 上限;/proxy/ 透传 body 上限另设。
MAX_CONTROL_BODY_BYTES = int(os.environ.get("NODE_AGENT_MAX_BODY_BYTES", str(1024 * 1024)))
MAX_PROXY_BODY_BYTES   = int(os.environ.get("NODE_AGENT_MAX_PROXY_BODY_BYTES", str(512 * 1024 * 1024)))
# /proxy/ 回写 guest 响应:不整体缓冲,按块流式转发;响应体上限与整次请求总时限(guest 不可信)。
MAX_PROXY_RESPONSE_BYTES = int(os.environ.get("NODE_AGENT_MAX_PROXY_RESPONSE_BYTES", str(1024 * 1024 * 1024)))
PROXY_RESPONSE_DEADLINE_S = float(os.environ.get("NODE_AGENT_PROXY_RESPONSE_DEADLINE_S", "900"))
# 发给网关的凭证头(控制面 API key / 代理凭证 / 预览凭证):入站反代永不转发给 guest(纵深防御,
# 控制面已剥离;这里兜底,HTTP 与 WebSocket 握手都适用)。
PROXY_NEVER_FORWARD_HEADERS = frozenset({"authorization", "proxy-authorization", "x-sbx-token"})
# 相应地,guest 的认证质询无法被满足,也不回给客户端(避免浏览器弹出凭证框)。
PROXY_NEVER_RETURN_HEADERS = frozenset({"www-authenticate", "proxy-authenticate"})
PROXY_STREAM_CHUNK = 64 * 1024
# HTTP/1.0 客户端无法识别长度未知(close 定界)响应的截断:先有界缓冲读完再带 Content-Length 回写,
# 超出此上限或总时限则回 502,绝不把被截断的响应当成功发出。
PROXY_HTTP10_SPOOL_BYTES = int(os.environ.get("NODE_AGENT_PROXY_HTTP10_SPOOL_BYTES", str(4 * 1024 * 1024)))
# 总时限覆盖:连上游、发请求、收响应头与响应体、向客户端写响应头与响应体(每次写都用剩余时限);
# 不含此前读取客户端请求体(另有 body 上限与 socket 超时),也不含 101 之后的 WebSocket 隧道。
SBX_BASE     = os.environ.get("SBX_BASE", "/var/lib/sbx")       # 统一路径约定
ROOTFS       = os.environ.get("FC_ROOTFS",  "/opt/sbx/rootfs.ext4")  # 基础(默认)rootfs 模板
ROOTFS_DIR   = os.environ.get("FC_ROOTFS_DIR", "/opt/sbx")      # 命名 rootfs 模板目录


_ROOTFS_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def _available_rootfs_templates() -> dict[str, str]:
    """扫 ROOTFS_DIR,枚举已存在的 rootfs-{name}.ext4 → {name: 绝对路径}。
    路径全部来自 os.listdir 的可信结果,不含任何用户输入拼接。"""
    out: dict[str, str] = {}
    try:
        for fn in os.listdir(ROOTFS_DIR):
            if fn.startswith("rootfs-") and fn.endswith(".ext4"):
                nm = fn[len("rootfs-"):-len(".ext4")]
                if nm:
                    out[nm] = os.path.join(ROOTFS_DIR, fn)
    except OSError:
        pass
    return out


def _rootfs_template_path(name: str) -> str:
    """按镜像模板名返回 rootfs.ext4 路径。
    name 为空/"min"/"default" → 默认 ROOTFS;否则在【已枚举的模板字典】里查该 name。
    查不到(未构建 / 非法名)一律回退默认,保证任何 image 都能起。

    安全:用户输入 name 仅作 dict 键查找,返回的路径来自 os.listdir 结果,
    绝不拼接用户输入到路径 → 无路径注入可能。额外用正则先挡非法名。"""
    name = (name or "").strip()
    if not name or name in ("min", "default") or not _ROOTFS_NAME_RE.match(name):
        return ROOTFS
    return _available_rootfs_templates().get(name, ROOTFS)


# rootfs 模板在根盘 /opt/sbx,沙盒目录在状态盘 SBX_BASE:跨文件系统时
# cp --reflink=auto 退化成整份实拷(每沙盒 2 GiB)。在状态盘上缓存一份
# 稀疏化模板,沙盒 rootfs 从缓存 reflink(XFS reflink=1 / ZFS block clone),
# 只有 guest 改写的块才占新空间。ROOTFS_TEMPLATE_CACHE=0 关闭。
ROOTFS_TEMPLATE_CACHE = os.environ.get(
    "ROOTFS_TEMPLATE_CACHE", "1"
).lower() in ("1", "true")
_TEMPLATE_CACHE_DIR = os.path.join(SBX_BASE, ".templates")
_TEMPLATE_CACHE_LOCK = threading.Lock()


def _cached_rootfs_template(src: str) -> str:
    """返回与 SBX_BASE 同文件系统的模板副本路径;失败时回退 src。"""
    if not ROOTFS_TEMPLATE_CACHE:
        return src
    try:
        st = os.stat(src)
        if os.stat(SBX_BASE).st_dev == st.st_dev:
            return src
        name = os.path.basename(src)
        # 源模板变化(重建/更新)时 size/mtime 变化 → 新缓存文件
        cached = os.path.join(
            _TEMPLATE_CACHE_DIR, f"{name}.{st.st_size}.{st.st_mtime_ns}"
        )
        if os.path.exists(cached):
            return cached
        with _TEMPLATE_CACHE_LOCK:
            if os.path.exists(cached):
                return cached
            os.makedirs(_TEMPLATE_CACHE_DIR, exist_ok=True)
            tmp = f"{cached}.tmp"
            subprocess.run(["cp", "--sparse=always", src, tmp], check=True)
            os.chmod(tmp, 0o444)
            os.replace(tmp, cached)
        return cached
    except Exception as exc:  # 缓存只是优化,任何失败都回退原路径
        print(f"[rootfs] template cache disabled for {src}: {exc}",
              file=sys.stderr, flush=True)
        return src


# 默认给每个新建 VM 挂 virtio-balloon(只能 boot 前配置),三件事各自可开关:
#   - free page reporting:guest 释放的空闲页还给宿主(真机实测 3.2GiB→240MiB);
#     不开时宿主 RSS 只涨不降,内存超分随时间失效。但它不碰 guest page cache。
#   - 统计(stats_polling_interval_s>0):guest 上报 MemAvailable/cache/major fault,
#     是控制器决策与可观测性的输入。只能 boot 前开启,boot 后无法从 0 打开。
#   - deflate_on_oom:guest 将 OOM 时先从气球拿页,而不是触发 OOM killer。
# 主动充气(回收 page cache)由 balloon.py 的宿主压力控制器驱动,见 start_balloon_loop。
# create 请求显式传 balloon 时以请求为准。free page hinting 是 Firecracker 的
# developer-preview,官方文档注明存在可能破坏 guest 内存的竞态,刻意不启用。
BALLOON_ENABLED = os.environ.get("BALLOON_ENABLED", "1").lower() in ("1", "true")
BALLOON_FREE_PAGE_REPORTING = os.environ.get(
    "BALLOON_FREE_PAGE_REPORTING", "1"
).lower() in ("1", "true")
BALLOON_STATS_INTERVAL_S = max(
    0, balloon_ctl._env_int("BALLOON_STATS_INTERVAL_S", 5)  # 非整数时退回 5,不在启动时崩溃
)
_DEFAULT_BALLOON = {
    "amount_mib": 0,
    "deflate_on_oom": True,
    "stats_polling_interval_s": BALLOON_STATS_INTERVAL_S,
    "free_page_reporting": BALLOON_FREE_PAGE_REPORTING,
}


JAILER_BIN   = os.environ.get("JAILER_BIN", "/usr/local/bin/firecracker-jailer")
FC_BIN       = os.environ.get("FC_BIN",     "/usr/local/bin/firecracker")
VMM_LAUNCH_MODE = os.environ.get(
    "VMM_LAUNCH_MODE", "subprocess"
).strip().lower()
# resume 依赖 /snapshot/load 的 vsock_override(Firecracker v1.16.0 起支持;更早版本
# 拒绝未知字段 → 每次 resume 都失败)。readiness 据此拒绝不兼容的宿主。
FC_MIN_VERSION = "1.16.0"
_FC_VERSION_CACHE: dict[str, str] = {}


def _version_at_least(actual, minimum: str) -> bool:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(actual or "").strip())
    if not match:
        return False
    return tuple(map(int, match.groups())) >= tuple(map(int, minimum.split(".")))


_FC_COMPAT_CACHE: dict[str, float] = {"ok_until": 0.0}
# 宿主 helper(sbx-vmm-runtime)契约:check 必须报告 contract >= 此值且含 strict-stop。
# #47 及更早的 helper 也能通过 Firecracker 版本检查,但它们的 stopped=true 不证明 cgroup 为空,
# stop 也只看 is-active 就删 jail(combined review Medium 2)。
HOST_HELPER_MIN_CONTRACT = 2
HOST_HELPER_REQUIRED_CAPS = frozenset({"strict-stop"})
# strict-start(contract 3):helper start 只在 unit 明确已停之后才清理 socket / jail,否则在任何改动
# 之前以 75 拒绝;--bind-owner 也只在 contract 3 之后存在。启动(含 resume)要求它;
# stop / suspend 只要求 strict-stop。
HOST_HELPER_START_CONTRACT = 3
HOST_HELPER_START_CAPS = frozenset({"strict-stop", "strict-start"})
_HELPER_CAPS_CACHE: dict[str, float] = {"ok_until": 0.0}


def _host_helper_declares(check: dict, minimum: int, required: frozenset) -> bool:
    contract = check.get("contract")
    caps = check.get("capabilities")
    return (
        isinstance(contract, int) and not isinstance(contract, bool)
        and contract >= minimum
        and isinstance(caps, list)
        and required.issubset(c for c in caps if isinstance(c, str))
    )


def _host_helper_strict_stop(check: dict) -> bool:
    """helper check 输出是否声明了严格停止契约(类型严格:bool 不算整数)。"""
    return _host_helper_declares(check, HOST_HELPER_MIN_CONTRACT, HOST_HELPER_REQUIRED_CAPS)


def _host_helper_strict_start(check: dict) -> bool:
    """helper 是否声明了严格启动契约(contract >= 3 且含 strict-stop + strict-start)。"""
    return _host_helper_declares(check, HOST_HELPER_START_CONTRACT, HOST_HELPER_START_CAPS)


def _firecracker_version() -> str:
    if VMM_LAUNCH_MODE == "host-systemd":
        try:
            return str(_host_control(HOST_VMM_CTL, ["check"], timeout=3)
                       .get("firecracker_version", ""))
        except Exception:
            return ""
    return _local_firecracker_version()


def _host_helper_compatible(fresh: bool = False) -> bool:
    """host-systemd 下宿主 helper 是否满足严格停止契约(成功结果缓存 60s,fresh=True 时现查);
    subprocess 模式不用 helper。"""
    if VMM_LAUNCH_MODE != "host-systemd":
        return True
    if not fresh and time.monotonic() < _HELPER_CAPS_CACHE["ok_until"]:
        return True
    try:
        ok = _host_helper_strict_start(_host_control(HOST_VMM_CTL, ["check"], timeout=3))
    except Exception:
        ok = False
    if ok:
        _HELPER_CAPS_CACHE["ok_until"] = time.monotonic() + 60
    return ok


def _firecracker_compatible(fresh: bool = False) -> bool:
    """宿主 Firecracker 是否满足 FC_MIN_VERSION 且 helper 满足严格停止契约(成功结果缓存 60s)。
    fresh=True(心跳用)绕过缓存:helper 回滚后下一次心跳就以 draining 发布。"""
    if not _host_helper_compatible(fresh=fresh):
        return False
    if not fresh and time.monotonic() < _FC_COMPAT_CACHE["ok_until"]:
        return True
    ok = _version_at_least(_firecracker_version(), FC_MIN_VERSION)
    if ok:
        _FC_COMPAT_CACHE["ok_until"] = time.monotonic() + 60
    return ok


def _require_compatible_firecracker() -> None:
    """启动/恢复 VMM 前的准入:不兼容宿主上拒绝新工作负载;destroy/stop 不受 Firecracker 版本影响。
    这里的结果有缓存,真正的门槛绑定在调用形式上(start 带 --contract,stop 用 stop-strict)。"""
    if not _firecracker_compatible():
        if not _host_helper_compatible():
            raise RuntimeError(
                f"host helper {HOST_VMM_CTL} does not report contract "
                f">= {HOST_HELPER_START_CONTRACT} with strict-stop and strict-start; "
                "roll the host runtime before scheduling VMs on this node"
            )
        raise RuntimeError(
            f"host Firecracker is older than v{FC_MIN_VERSION} or unverified; "
            "roll the host runtime before scheduling VMs on this node"
        )


# 旧 helper 的 stop 只看 is-active 就删 jail,可能删掉仍有后代进程的 VMM 的文件。node-agent 只调用
# stop-strict:旧 helper 不认识这个动作,在任何改动之前以 usage 错误退出(停止未确认 → 隔离 / 409)。
# 不依赖缓存的能力检查,helper 回滚后也不会把 stop 发给旧 helper。
HOST_STRICT_STOP_VERB = "stop-strict"


def _host_strict_stop_available() -> bool:
    """suspend 等会先改动 guest 的操作的预检:helper `contract` 是否声明 strict-stop
    (不检查 Firecracker/jailer,launch 健康与 stop 能力分开)。每次都现查、不缓存
    (只是打印一行 JSON),helper 回滚后立即生效;最终门槛仍是 stop-strict 本身。
    非 host-systemd 模式不经 helper。"""
    if VMM_LAUNCH_MODE != "host-systemd":
        return True
    try:
        return _host_helper_strict_stop(_host_control(HOST_VMM_CTL, ["contract"], timeout=3))
    except Exception:
        return False


def _status_proves_stopped(status: dict) -> bool:
    """helper status 是否给出完整的停止证明,而不只是 stopped=true:
    unit inactive/failed、active=false、MainPID 明确为 0、cgroup_empty=true。
    旧 helper(无 cgroup_empty / active_state)一律不算。"""
    pid = status.get("pid")
    return (
        status.get("stopped") is True
        and status.get("cgroup_empty") is True
        and status.get("active") is False
        and status.get("active_state") in ("inactive", "failed")
        and isinstance(pid, int) and not isinstance(pid, bool) and pid == 0
    )


def _local_firecracker_version() -> str:
    if FC_BIN not in _FC_VERSION_CACHE:
        try:
            out = subprocess.run([FC_BIN, "--version"], capture_output=True,
                                 text=True, timeout=5).stdout
            match = re.search(r"v(\d+\.\d+\.\d+)", out)
            _FC_VERSION_CACHE[FC_BIN] = match.group(1) if match else ""
        except (OSError, subprocess.SubprocessError):
            return ""
    return _FC_VERSION_CACHE[FC_BIN]
# Keep the historical USE_BARE_FC switch as a compatibility fallback, while
# making the positive production setting explicit.
VMM_USE_JAILER = os.environ.get(
    "VMM_USE_JAILER",
    "0" if os.environ.get("USE_BARE_FC", "1") == "1" else "1",
).strip().lower() in {"1", "true", "yes"}
HOST_NSENTER = os.environ.get("HOST_NSENTER", "/usr/bin/nsenter")
HOST_VMM_CTL = os.environ.get(
    "HOST_VMM_CTL", "/usr/local/sbin/sbx-vmm-runtime"
)
HOST_STATE_CTL = os.environ.get(
    "HOST_STATE_CTL", "/usr/local/sbin/sbx-state-volume"
)
HOST_IFACE   = os.environ.get("HOST_IFACE", "")                 # 空则自动探测
AWS_REGION   = os.environ.get("AWS_REGION", "us-east-1")
NODE_ID      = os.environ.get("NODE_ID", socket.gethostname())

# ---------- 心跳注册(P0-3:控制面按 last_seen 判活,替换 FC_NODES 硬编码)----------
NODES_TABLE       = os.environ.get("DYNAMODB_NODES_TABLE", "sandbox_nodes")
SANDBOXES_TABLE   = os.environ.get("DYNAMODB_TABLE", "sandboxes")
EVENTS_TABLE      = os.environ.get("DYNAMODB_EVENTS_TABLE", "sandbox_events")
HEARTBEAT_EVERY_S = int(os.environ.get("HEARTBEAT_EVERY_S", "30"))
# 上报给控制面的节点标识:必须是控制面能 HTTP 连到 node-agent 的地址。
# 默认自动探测主网卡内网 IP;可用 NODE_ADVERTISE_IP 覆盖。
NODE_ADVERTISE_IP = os.environ.get("NODE_ADVERTISE_IP", "")

# ---------- Spot 回收信号监听(Block 1:IMDS → 自动疏散)----------
# node-agent 在本节点(有 IMDS 访问)轮询 spot 回收信号,收到后疏散本节点沙盒。
# 默认 DRY-RUN:只记录/上报"会疏散哪些",不真打快照 —— 先验证检测+决策链路。
IMDS_BASE             = os.environ.get("IMDS_BASE", "http://169.254.169.254")
RECLAIM_WATCH         = os.environ.get("RECLAIM_WATCH_ENABLED", "1").lower() in ("1", "true")
RECLAIM_POLL_S        = int(os.environ.get("RECLAIM_POLL_S", "5"))
# =0(默认)DRY-RUN 只记录计划;=1 才真正触发疏散(打 Diff 快照到持久 EBS)。
RECLAIM_AUTO_EVACUATE = os.environ.get("RECLAIM_AUTO_EVACUATE", "0").lower() in ("1", "true")
RECLAIM_SNAPSHOT_CONCURRENCY = max(
    1, int(os.environ.get("RECLAIM_SNAPSHOT_CONCURRENCY", "12"))
)
RECLAIM_BUDGET_S = max(10, int(os.environ.get("RECLAIM_BUDGET_S", "120")))
# 在实例终止前留出写 journal、fsync、控制面观测的尾部预算。
RECLAIM_COMMIT_RESERVE_S = max(
    2, int(os.environ.get("RECLAIM_COMMIT_RESERVE_S", "8"))
)
NODE_RECOVERY_ROLE = os.environ.get("NODE_RECOVERY_ROLE", "").strip().lower()
NODE_RECOVERY_GROUP = os.environ.get("NODE_RECOVERY_GROUP", "").strip()
STATE_VOLUME_ID_OVERRIDE = os.environ.get("STATE_VOLUME_ID", "").strip()
NODE_LABEL_REFRESH_S = max(
    5, int(os.environ.get("NODE_LABEL_REFRESH_S", "30"))
)
K8S_SERVICE_ACCOUNT_DIR = os.environ.get(
    "K8S_SERVICE_ACCOUNT_DIR",
    "/var/run/secrets/kubernetes.io/serviceaccount",
)
CLOUD_INIT_STATUS_PATH = os.environ.get(
    "CLOUD_INIT_STATUS_PATH",
    "/host/var/lib/cloud/data/status.json",
)
NODE_BOOTSTRAP_MARKER = os.environ.get(
    "NODE_BOOTSTRAP_MARKER",
    "/opt/sbx/.bootstrap-complete",
)
NODE_BOOTSTRAP_WAIT_S = max(
    0, int(os.environ.get("NODE_BOOTSTRAP_WAIT_S", "900"))
)
NODE_STABILITY_MIN_AGE_S = max(
    0, int(os.environ.get("NODE_STABILITY_MIN_AGE_S", "180"))
)
# 最近一次回收检测/疏散计划(供 GET /reclaim/status 观测;injected 供测试注入)
_RECLAIM_STATE: dict = {"detected": False, "signal": None, "at": None,
                        "plan": None, "evacuated": False, "injected": None}
_INSTANCE_ID_CACHE = ""
_AZ_CACHE = ""
_STATE_VOLUME_CACHE = ""
_NODE_RECOVERY_IDENTITY_CACHE: dict[str, object] = {
    "role": "",
    "group": "",
    "resolved": False,
    "fetched_at": 0.0,
}
_NODE_RECOVERY_IDENTITY_LOCK = threading.Lock()

# ---------- JuiceFS 配置（方案 B：workspace 在 S3，快照不含磁盘）----------
JUICEFS_ENABLED    = os.environ.get("JUICEFS_ENABLED", "false").lower() == "true"
JUICEFS_MOUNT_POINT = "/workspace"                # guest 内挂载点（固定）
# 隔离(Continuum #2 / CWE-653):guest 内 root 完全可控、租户互不信任。
# 旧实现把共享的 Redis 元数据 URL / 桶 / 文件系统名放进每个 guest 的内核 cmdline,
# 任一租户即可读写全部租户的 workspace。cmdline 还会被串口控制台与 vmm.log 回显,
# 所以任何 JuiceFS 地址/口令都不能再经 cmdline 或 guest 内部传递。
# 目前没有「宿主侧按租户挂载」的实现,因此 JUICEFS_ENABLED=true 时 node-agent
# fail-closed:拒绝启动,且 _start_fc 也拒绝拉起 guest。旧的 JUICEFS_REDIS_ADDR /
# JUICEFS_BUCKET 不再被读取。安全配置与限制见 docs/deploy.md「JuiceFS 安全配置」。
# 升级前启用过 JuiceFS 的部署(设置过旧的 JUICEFS_REDIS_ADDR/JUICEFS_BUCKET)可能还留有:
# 带共享地址/口令的运行中 VM、内存快照、模板(cmdline 与内存里有明文)以及已缓存的
# workspace 数据。node-agent 不读这两个变量,但看到它们就拒绝启动,直到运维确认
# 清理完成并设置 JUICEFS_LEGACY_CLEANUP_ACK=1(清理清单见 docs/deploy.md Step 6.6)。
JUICEFS_LEGACY_ENV = tuple(
    n for n in ("JUICEFS_REDIS_ADDR", "JUICEFS_BUCKET") if os.environ.get(n)
)
JUICEFS_LEGACY_ACK = os.environ.get("JUICEFS_LEGACY_CLEANUP_ACK", "") == "1"
JUICEFS_LEGACY_MSG = (
    "检测到旧的 JuiceFS 共享配置环境变量(" + ",".join(JUICEFS_LEGACY_ENV) + "):升级前必须先"
    "排空/替换旧 VM、删除旧模板与快照、轮换旧 Redis 口令并撤销旧 S3 访问,"
    "完成后设置 JUICEFS_LEGACY_CLEANUP_ACK=1 并移除这些变量"
)
JUICEFS_UNSUPPORTED_MSG = (
    "JUICEFS_ENABLED=true 不受支持:共享 JuiceFS 元数据/桶不能下发给 guest"
    "(CWE-653);需要宿主侧按租户挂载的实现后才能启用"
)

# 进程内运行时表:id → {pid, sock, tap, ip, state}
# 重启后靠控制面重新 reconcile;这里只是操作句柄缓存。
_VMS: dict[str, dict] = {}
_LOCK = threading.Lock()
_VM_OP_LOCKS: dict[str, threading.RLock] = {}
_VM_OP_LOCK_USERS: dict[str, int] = {}
_HEARTBEAT_LAST_SUCCESS = 0.0
_HEARTBEAT_LAST_ITERATION = time.monotonic()

os.makedirs(SBX_BASE, exist_ok=True)


def _node_bootstrap_ready() -> bool:
    """Only advertise after bootstrap and a fresh-node stability window.

    The explicit marker is written at the very end of our custom bootstrap and
    is authoritative. Older launch templates do not write it, so they must
    satisfy both cloud-init completion and a minimum Kubernetes Node age. This
    keeps the agent from accepting work before a late kubelet/containerd
    restart rebuilds its pod sandbox.
    """
    if NODE_BOOTSTRAP_MARKER and os.path.exists(NODE_BOOTSTRAP_MARKER):
        return True
    try:
        with open(CLOUD_INIT_STATUS_PATH, encoding="utf-8") as status_file:
            status = json.load(status_file)
        stages = status.get("v1", {})
        final = stages.get("modules-final", {})
        if not final.get("finished") or final.get("errors"):
            return False
        if any(
            stage.get("errors")
            for stage in stages.values()
            if isinstance(stage, dict)
        ):
            return False
        if NODE_STABILITY_MIN_AGE_S == 0:
            return True
        metadata = _fetch_node_object().get("metadata", {})
        created_at = str(metadata.get("creationTimestamp", "")).strip()
        if not created_at:
            return False
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        age_s = (datetime.now(timezone.utc) - created).total_seconds()
        return age_s >= NODE_STABILITY_MIN_AGE_S
    except (OSError, ValueError, TypeError, RuntimeError, urllib.error.URLError):
        return False


# ---------- 请求参数校验 ----------
# node-agent 以 root 操作宿主文件:请求体里的 id / 路径 / S3 前缀全部按服务端路径约定
# 严格校验,不接受任何"由调用方指定的宿主路径"。约定(与控制面 drivers/firecracker.py 一致):
#   沙盒目录   {SBX_BASE}/{id}
#   快照目录   {SBX_BASE}/{id}/snap
#   rootfs    {SBX_BASE}/{id}/rootfs.ext4
#   S3 前缀    s3://{SNAPSHOT_S3_BUCKET}/sbx/{id}/
# id 是单个路径段(控制面生成 8 位 hex / warm-xxxxxxxx),拒绝 . / .. / 斜杠 / 符号链接。

_SANDBOX_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")      # 用 fullmatch
_KERNEL_NAME_RE = re.compile(r"vmlinux[A-Za-z0-9._-]*")              # 用 fullmatch
# tap_idx 只做整数/范围合法性校验(tap 名 fctap{idx} ≤ 15 字符)。控制面 alloc_tap_idx 目前只增不减,
# 不按 255 上限拒绝;>255 的地址映射见 _tap_addresses。
MAX_TAP_IDX = 9_999_999_999
MAX_VCPU    = int(os.environ.get("NODE_AGENT_MAX_VCPU", "64"))
MAX_MEM_MIB = int(os.environ.get("NODE_AGENT_MAX_MEM_MIB", str(512 * 1024)))
# exec 回包(guest vsock agent 的一行 JSON / SSH 兜底的 stdout+stderr)的字节上限。
# guest 是敌对方,不能让它把 node-agent 内存撑爆;超限即断开并返回 413。


def _positive_int_env(name: str, default: int, maximum: int) -> int:
    """读取正整数环境变量;非数字/≤0/超过 maximum 时启动即失败(避免负数变成"无上限")。"""
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be an integer, got {raw!r}") from None
    if not 0 < value <= maximum:
        raise SystemExit(f"{name} must be in 1..{maximum}, got {value}")
    return value


# 上限作用于序列化后的那一行 JSON(含转义),不是解析后的 stdout/stderr 字符数。
MAX_EXEC_OUTPUT_BYTES = _positive_int_env("MAX_EXEC_OUTPUT_BYTES", 16 * 1024 * 1024, 256 * 1024 * 1024)
# 同时在途的 exec 回包内存预算(按 EXEC_REPLY_AMPLIFICATION 倍线上字节计),从读取起一直持有到
# HTTP 响应写完。实测(16MiB 的 \n / \uXXXX / 引号 / 反斜杠回包)解析+归一化+序列化峰值约 2.5~3 倍;
# ASCII 夹少量 emoji(UCS4 字符串)的回包 + 响应序列化实测可达 ~13 倍,取 16。
EXEC_REPLY_AMPLIFICATION = 16
# vsock 建链阶段(connect + ACK + 发请求)单次尝试的上限,以及 op_exec 重试的总预算;
# 都在整体 deadline 之内。vsock 一直不应答时留出时间给 SSH 兜底(请求没发出,安全)。
VSOCK_SETUP_TIMEOUT_S = 5
VSOCK_SETUP_BUDGET_S = 15
# 内部探针(NET_OK / NETFIX_DONE)的回包上限:只是几字节标记,不该被 guest 撑大,也不占全局预算
_PROBE_REPLY_BYTES = 4096
EXEC_REPLY_BUDGET_BYTES = _positive_int_env("EXEC_REPLY_BUDGET_BYTES", 1024 * 1024 * 1024, 64 * 1024 ** 3)


class RequestValidationError(ValueError):
    """请求参数不符合服务端约定 → 400。reason 为固定枚举,用于日志/指标。"""

    def __init__(self, reason: str, field: str):
        super().__init__(f"invalid {field}")
        self.reason = reason
        self.field = field


class ExecOutputTooLarge(RuntimeError):
    """exec 输出超过 MAX_EXEC_OUTPUT_BYTES → 413。不重试、不回退 SSH。"""


class ExecDeadlineExceeded(RuntimeError):
    """exec 总耗时超过请求的 timeout(墙钟)→ 504。不重试、不回退 SSH。"""


class ExecNotDispatched(RuntimeError):
    """请求行尚未完整发给 guest agent 就失败(连接/握手/发送阶段)→ 命令一定没跑过,可安全重试。"""


class ExecReplyInvalid(RuntimeError):
    """请求已发出但回包缺失/损坏/类型不符 → 502。命令可能已执行:不重试、不回退 SSH。"""


class ExecReplyBudgetExceeded(RuntimeError):
    """同时在途的 exec 回包占用超过 EXEC_REPLY_BUDGET_BYTES → 503。"""


def _sandbox_id(value, field: str = "id") -> str:
    if not isinstance(value, str) or not _SANDBOX_ID_RE.fullmatch(value):
        raise RequestValidationError("bad_id", field)
    return value


def _no_symlink(path: str, field: str) -> None:
    """SBX_BASE 之下的每一级(已存在的)都不能是符号链接。SBX_BASE 自身属宿主配置,可信。"""
    base = os.path.abspath(SBX_BASE)
    rel = os.path.relpath(path, base)
    cur = base
    for part in rel.split(os.sep):
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise RequestValidationError("symlink", field)


def _sandbox_path(value, leaf: str, field: str) -> tuple[str, str]:
    """校验 value == {SBX_BASE}/{id}/{leaf},返回 (path, id)。"""
    if not isinstance(value, str) or not value:
        raise RequestValidationError("missing_path", field)
    if "\x00" in value or not os.path.isabs(value) or os.path.normpath(value) != value:
        raise RequestValidationError("bad_path", field)
    base = os.path.abspath(SBX_BASE)
    parent, name = os.path.split(value)
    if name != leaf or os.path.dirname(parent) != base:
        raise RequestValidationError("path_outside_sbx_base", field)
    owner = _sandbox_id(os.path.basename(parent), field)
    _no_symlink(value, field)
    return value, owner


def _owned_snapshot_dir(body: dict, sid: str) -> str:
    """snapshot/suspend:快照目录必须是该沙盒自己的 {SBX_BASE}/{sid}/snap。"""
    snap_dir, owner = _sandbox_path(body.get("snapshot_local_path"), "snap",
                                    "snapshot_local_path")
    if owner != sid:
        raise RequestValidationError("path_owner_mismatch", "snapshot_local_path")
    return snap_dir


def _s3_prefix_for(owner: str, value, field: str = "s3_prefix") -> str:
    """s3_prefix 只能是空串或本节点配置的快照桶下该沙盒的前缀。"""
    if value in (None, ""):
        return ""
    expected = f"s3://{SNAPSHOT_S3_BUCKET}/sbx/{owner}/" if SNAPSHOT_S3_BUCKET else None
    if not isinstance(value, str) or expected is None or value != expected:
        raise RequestValidationError("bad_s3_prefix", field)
    return value


def _int_in_range(value, low: int, high: int, field: str) -> int:
    if isinstance(value, bool):
        raise RequestValidationError("bad_int", field)
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise RequestValidationError("bad_int", field) from None
    if not low <= number <= high:
        raise RequestValidationError("out_of_range", field)
    return number


def _kernel_path(value) -> str:
    """kernel 只能是 ROOTFS_DIR 下的 vmlinux* 文件(默认 /opt/sbx/vmlinux)。"""
    if value in (None, ""):
        return os.path.join(ROOTFS_DIR, "vmlinux")
    if not isinstance(value, str) or os.path.normpath(value) != value \
            or os.path.dirname(value) != os.path.abspath(ROOTFS_DIR) \
            or not _KERNEL_NAME_RE.fullmatch(os.path.basename(value)) \
            or os.path.islink(value):
        raise RequestValidationError("bad_kernel", "kernel")
    return value



def _wait_for_node_bootstrap() -> None:
    if NODE_BOOTSTRAP_WAIT_S == 0:
        return
    deadline = time.monotonic() + NODE_BOOTSTRAP_WAIT_S
    last_log = 0.0
    while not _node_bootstrap_ready():
        now = time.monotonic()
        if now >= deadline:
            raise TimeoutError(
                "node bootstrap did not complete within "
                f"{NODE_BOOTSTRAP_WAIT_S}s"
            )
        if now - last_log >= 30:
            print(
                "[bootstrap] waiting for cloud-init/custom bootstrap "
                "completion",
                flush=True,
            )
            last_log = now
        time.sleep(2)  # nosemgrep: arbitrary-sleep -- node startup gate
    print("[bootstrap] node is stable and ready for Firecracker", flush=True)


@contextmanager
def _vm_operation_lock(sandbox_id: str):
    """Serialize one VM's operations without dropping locks under waiters."""
    with _LOCK:
        lock = _VM_OP_LOCKS.setdefault(sandbox_id, threading.RLock())
        _VM_OP_LOCK_USERS[sandbox_id] = (
            _VM_OP_LOCK_USERS.get(sandbox_id, 0) + 1
        )
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _LOCK:
            remaining = _VM_OP_LOCK_USERS.get(sandbox_id, 1) - 1
            if remaining > 0:
                _VM_OP_LOCK_USERS[sandbox_id] = remaining
            else:
                _VM_OP_LOCK_USERS.pop(sandbox_id, None)
                if _VM_OP_LOCKS.get(sandbox_id) is lock:
                    _VM_OP_LOCKS.pop(sandbox_id, None)


@contextmanager
def _try_vm_operation_lock(sandbox_id: str):
    """非阻塞版 _vm_operation_lock:拿到 yield True,被占用 yield False(不等待)。"""
    with _LOCK:
        lock = _VM_OP_LOCKS.setdefault(sandbox_id, threading.RLock())
        _VM_OP_LOCK_USERS[sandbox_id] = _VM_OP_LOCK_USERS.get(sandbox_id, 0) + 1
    acquired = lock.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()
        with _LOCK:
            remaining = _VM_OP_LOCK_USERS.get(sandbox_id, 1) - 1
            if remaining > 0:
                _VM_OP_LOCK_USERS[sandbox_id] = remaining
            else:
                _VM_OP_LOCK_USERS.pop(sandbox_id, None)
                if _VM_OP_LOCKS.get(sandbox_id) is lock:
                    _VM_OP_LOCKS.pop(sandbox_id, None)


# 每 VM 一把"气球锁":生命周期操作(create/destroy/suspend/resume/checkpoint…)阻塞持有,
# 后台气球控制器非阻塞尝试。exec 只走 vsock、不碰 Firecracker API,不持有它——
# 否则 guest 跑长命令(恰恰最需要内存时)控制器会一直被挡住(真机测试发现)。
_VM_BALLOON_LOCKS: dict[str, threading.RLock] = {}


def _balloon_lock(sandbox_id: str) -> threading.RLock:
    with _LOCK:
        return _VM_BALLOON_LOCKS.setdefault(sandbox_id, threading.RLock())


def _prune_balloon_locks() -> None:
    """清掉已不在 _VMS 里、且没人持有的 VM 的气球锁,避免只增不减。"""
    with _LOCK:
        for sid in [k for k in _VM_BALLOON_LOCKS if k not in _VMS]:
            lock = _VM_BALLOON_LOCKS[sid]
            if lock.acquire(blocking=False):
                try:
                    _VM_BALLOON_LOCKS.pop(sid, None)
                finally:
                    lock.release()


@contextmanager
def _vm_lifecycle(sandbox_id: str):
    lock = _balloon_lock(sandbox_id)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


@contextmanager
def _try_balloon_lock(sandbox_id: str):
    lock = _balloon_lock(sandbox_id)
    acquired = lock.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


# ---------- tap 网络 ----------

# tap_idx 是控制面全局只增计数器(db.alloc_tap_idx),累计创建超过 255 次后旧的
# 172.18.{tap_idx}.x 映射会生成非法地址(ip addr add 静默失败 → guest 无 IPv4)。
# 1..255 保持旧映射(已有快照里 guest 的 IP 固化在内存态,恢复时必须一致);
# 更大的 idx 映射进 172.19.0.0/16 的 /30 块(16384 个,取模复用)。
# 取模回绕意味着映射不是单射:不同 tap_idx 可能得到同一 /30。唯一性由 _reserve_tap 在建 tap 前
# 强制检查(冲突 → 409 tap_address_conflict,控制面换新 idx 重试),反代/SSH 再绑定到沙盒自己的 tap。
_TAP_LEGACY_MAX_IDX = 255
_TAP_EXT_BLOCKS = 16384


def _tap_addresses(tap_idx: int) -> tuple[str, str]:
    """tap_idx → (host_ip, guest_ip),同一 /30 内 .1/.2。"""
    if tap_idx < 0:
        raise ValueError(f"invalid tap_idx {tap_idx}")
    if tap_idx <= _TAP_LEGACY_MAX_IDX:
        return f"172.18.{tap_idx}.1", f"172.18.{tap_idx}.2"
    offset = ((tap_idx - _TAP_LEGACY_MAX_IDX - 1) % _TAP_EXT_BLOCKS) * 4
    third, fourth = divmod(offset, 256)
    return f"172.19.{third}.{fourth + 1}", f"172.19.{third}.{fourth + 2}"


class TapAddressConflict(RuntimeError):
    """tap_idx 映射出的 tap 设备名或 /30 已被本节点另一个沙盒预留 → 409 tap_address_conflict。
    控制面 create 收到后换一个新 tap_idx 重试;resume 的 guest IP 固化在快照里,无法换址,
    只能保持 suspended 等冲突解除。消息对外固定,不含其它沙盒 id(细节只进本地日志)。"""

    PUBLIC_MESSAGE = "guest network address is already reserved on this node"

    def __init__(self, detail: str = ""):
        super().__init__(self.PUBLIC_MESSAGE)
        self.detail = detail


class TapQuarantined(TapAddressConflict):
    """沙盒自己的 tap/子网因"VMM 停止未确认"被隔离 → 409 tap_quarantined。
    和普通地址冲突不同:这不证明"什么都没起",控制面不得据此放开 resume 钉子。"""

    PUBLIC_MESSAGE = "guest network address is quarantined pending runtime cleanup"


class TapInventoryError(RuntimeError):
    """读不到内核 tap 地址清单 → 不知道地址是否空闲,拒绝建 tap(fail closed)→ 503,可重试。"""


class VmmStopUnconfirmed(RuntimeError):
    """无法确认 VMM 已停(systemd 状态不明 / deactivating / cgroup 非空 / 仍有遗留进程)→ 409 vmm_stop_unconfirmed。
    destroy 因此什么都不删、预留保持,调用方稍后重试。"""

    PUBLIC_MESSAGE = "sandbox runtime is not confirmed stopped"


class DirectoryAdopted(RuntimeError):
    """目录已被另一个沙盒认领(账本 / 内存里的反向归属):不能覆盖或删除 → 409 directory_adopted。"""

    PUBLIC_MESSAGE = "sandbox directory is owned by another sandbox"


class VmmStartRefused(VmmStopUnconfirmed):
    """启动前的停止证明没过(node-agent 自己的复核,或 helper start 在 systemd-run 之前拒绝):
    本次什么都没启动。回滚时干净释放本次预留(不隔离),同 ID 停稳后可直接重试。
    与"启动结果不明"(已调用 systemd-run、helper 回 already_running 等)区分:后者照旧隔离。"""


# helper start 在动任何东西之前拒绝(unit 未明确已停)时的退出码(EX_TEMPFAIL)。
HOST_START_REFUSED_RC = 75


class SandboxBusy(RuntimeError):
    """暖池 claim 的快照来源正被另一个操作占用(如它自己在 resume / destroy)→ 409 sandbox_busy,可重试。"""

    PUBLIC_MESSAGE = "snapshot source is busy with another operation"


# ---- tap 名 / guest /30 预留表 ----
# sid → (tap 名, /30)。在 _TAP_ADDR_LOCK 内"查重 + 登记"一步完成,建 tap 之前就已发布所有权;
# 从 create/resume/template 开始一直持有到 destroy(suspend 期间也保留:guest IP 固化在快照里)。
# 操作失败时由 _reserve_tap 返回的回滚函数撤销(含暖池来源的所有权恢复)。
# 节点重启后由 _recover_tap_reservations 从各沙盒目录的 runtime.json 重建。
# 锁顺序:_TAP_ADDR_LOCK → _LOCK,别处不得反向持有。
_TAP_ADDR_LOCK = threading.Lock()
_TAP_RESERVATIONS: dict[str, tuple[str, "ipaddress.IPv4Network"]] = {}
# 隔离:操作失败后无法确认 VMM 已停的沙盒。预留一直保留(连同一 sid 的重试也拒绝),
# 并持久化到 {SBX_BASE}/{sid}/tap-quarantine.json;只有 destroy 确认 VMM 已停后才解除。
_TAP_QUARANTINE: set[str] = set()
# 隔离沙盒可能仍在使用的其它目录(暖池 claim 失败时的 warm 来源目录):destroy 别的 id 时不得删除。
_TAP_QUARANTINE_DIRS: dict[str, list[str]] = {}
# 最近一次由本进程启动的 VMM pid(启动即记,destroy 确认停止后才清):任何"确认已停"都带上它,
# 即使调用方手里没有 vm 字典(失败 / 回滚路径)。
_LAUNCHED_PIDS: dict[str, int] = {}
_TAP_QUARANTINE_FILE = "tap-quarantine.json"


def _tap_block(tap_idx: int) -> "ipaddress.IPv4Network":
    host_ip, _ = _tap_addresses(tap_idx)
    return ipaddress.ip_network(f"{host_ip}/30", strict=False)


def _kernel_tap_addrs() -> list[tuple[str, "ipaddress.IPv4Interface"]]:
    """内核当前 fctap* 设备上的 IPv4 地址 → [(dev, addr/prefix)]。读取失败抛 TapInventoryError。"""
    try:
        out = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True,
                             text=True, timeout=5, check=True).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise TapInventoryError(f"cannot list tap addresses: {type(exc).__name__}") from exc
    found: list[tuple[str, ipaddress.IPv4Interface]] = []
    for line in out.splitlines():
        parts = line.split()
        # 形如: "12: fctap7    inet 172.18.7.1/30 brd ... scope global fctap7 ..."
        if len(parts) < 4 or "inet" not in parts:
            continue
        dev = parts[1].rstrip(":")
        if not dev.startswith("fctap"):
            continue
        try:
            found.append((dev, ipaddress.ip_interface(parts[parts.index("inet") + 1])))
        except ValueError:
            continue
    return found


def _tap_owner(tap: str) -> str | None:
    """预留表里持有该 tap 名的沙盒(调用方持 _TAP_ADDR_LOCK)。"""
    for owner, (owned_tap, _) in _TAP_RESERVATIONS.items():
        if owned_tap == tap:
            return owner
    return None


def _tap_conflict(sid: str, detail: str) -> TapAddressConflict:
    log_event("warning", "tap_address_conflict", sandbox_id=sid, detail=detail)
    return TapAddressConflict(detail)


def _reserve_tap(sid: str, tap_idx: int, source_sid: str | None = None):
    """为 sid 预留 fctap{tap_idx} 及其 /30,返回回滚函数(操作失败时调用)。冲突抛 TapAddressConflict。

    tap_idx 来自控制面全局只增计数器,>255 后的地址映射按 16384 个 /30 取模回绕(见 _tap_addresses),
    不同 tap_idx 可能映射到同一 /30;内核允许两块网卡配同一网段,host→guest 的流量会走先装的那条
    路由,即送进另一个租户的 VM。所以:
      · 预留表里别的沙盒持有同名 tap 或重叠 /30 → 冲突;
      · 内核里有重叠地址的 fctap* 设备,且它不是本沙盒(或被接管来源)持有、也不是本次要重建的
        无主同名残留 → 冲突(不删别人的设备);
      · 读不到内核清单 → TapInventoryError(fail closed)。
    source_sid:暖池 claim 时的快照来源。只有它当前不在运行(suspended / 已不在 _VMS)才允许接管,
    检查与所有权转移在同一把锁内完成;回滚时把预留还给来源。"""
    tap = f"fctap{tap_idx}"
    block = _tap_block(tap_idx)
    with _TAP_ADDR_LOCK:
        if source_sid:
            with _LOCK:
                source = _VMS.get(source_sid)
                if source and source.get("state") != "suspended":
                    raise RuntimeError(
                        f"snapshot source {source_sid} is still "
                        f"{source.get('state', 'unknown')}"
                    )
        exempt = {sid} | ({source_sid} if source_sid else set())
        quarantined = exempt & _TAP_QUARANTINE
        if quarantined:
            log_event("warning", "tap_quarantined_reserve_refused", sandbox_id=sid,
                      detail=sorted(quarantined))
            raise TapQuarantined(f"quarantined pending cleanup: {sorted(quarantined)}")
        for owner, (owned_tap, owned_block) in _TAP_RESERVATIONS.items():
            if owner in exempt:
                continue
            if owned_tap == tap or owned_block.overlaps(block):
                raise _tap_conflict(sid, f"{tap} {block} reserved by {owner}")
        for dev, iface in _kernel_tap_addrs():
            if not iface.network.overlaps(block):
                continue
            owner = _tap_owner(dev)
            if owner in exempt:
                continue
            # 无主设备(含同名)一律视为占用:不知道它属于谁、背后有没有活着的 VMM,
            # 不删也不复用。控制面 create 会换新 tap_idx 重试。
            raise _tap_conflict(sid, f"{block} configured on {dev} (owner {owner})")
        previous = {k: _TAP_RESERVATIONS[k] for k in exempt if k in _TAP_RESERVATIONS}
        if source_sid:
            _TAP_RESERVATIONS.pop(source_sid, None)
        mine = (tap, block)
        _TAP_RESERVATIONS[sid] = mine

    def rollback() -> None:
        with _TAP_ADDR_LOCK:
            if _TAP_RESERVATIONS.get(sid) == mine:
                _TAP_RESERVATIONS.pop(sid, None)
                for key, value in previous.items():
                    _TAP_RESERVATIONS.setdefault(key, value)
    return rollback


def _teardown_owned_tap(sid: str, tap: str, pids: tuple[int, ...] = (),
                        *, nothing_launched: bool = False) -> bool:
    """只删 sid 自己预留(或无人预留)的 tap,绝不删别的沙盒的设备。
    "查所有者 + 删除"在同一把锁内完成,期间别的请求不能接管这个 tap 名。

    删除前必须先通过唯一的严格停止检查(_confirm_vmm_stopped,含已知 pid):
    VMM 可能还在用这个 tap,删了它 guest 网络断、地址又空出来被别人拿走。
    未确认 → 不删,把预留隔离起来(保留预留 + 持久化),返回 False。"""
    if not tap:
        return True
    # nothing_launched:tap 是本请求在停止证明之后刚建的,随后的启动在 systemd-run 之前就被拒绝,
    # 没有任何 VMM 打开过它 → 直接删,不需要(也拿不到)第二次证明。
    if not nothing_launched and not _confirm_vmm_stopped(sid, pids=pids):
        log_event("error", "tap_teardown_deferred_vmm_unconfirmed", sandbox_id=sid)
        _quarantine_tap(sid)
        return False
    with _TAP_ADDR_LOCK:
        owner = _tap_owner(tap)
        if owner not in (None, sid):
            log_event("warning", "tap_teardown_skipped", sandbox_id=sid, owner=owner)
            return True
        _teardown_tap(tap)
    _clear_quarantine(sid)   # 之前因"未确认"被隔离的,现在确认停了:放开(预留仍在,可 resume)
    return True


def _proc_scannable() -> bool:
    """能否枚举 /proc 找遗留(systemd 之前)的 Firecracker 子进程。非 Linux 仅开发环境,视为可。"""
    return not sys.platform.startswith("linux") or os.access("/proc", os.R_OK)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError):
        return True  # 存在但不能探 / 值异常:保守当存活
    # 已退出但还没被回收的僵尸进程不再占用 tap / 内存:State 为 Z 视为已停。
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as stream:
            raw = stream.read()
        if raw.rsplit(b")", 1)[1].split()[0] == b"Z":
            return False
        # pid 被别的进程复用:命令行里没有 firecracker / jailer 就不是我们的 VMM。
        with open(f"/proc/{int(pid)}/cmdline", "rb") as stream:
            cmdline = stream.read()
        if cmdline and b"firecracker" not in cmdline and b"jailer" not in cmdline:
            return False
        return True
    except (OSError, IndexError, ValueError):
        return True


def _confirm_vmm_stopped(sid: str, timeout: float = 5.0,
                         pids: tuple[int, ...] = ()) -> bool:
    """确认 sid 没有存活的 VMM,必须是"明确已停",任何不明状态都当未确认:
      · host-systemd:unit 必须明确 stopped(inactive/failed、MainPID=0、cgroup 为空,
        由 sbx-vmm-runtime status 判定,并逐项校验证据字段,见 _status_proves_stopped;
        deactivating / 状态读不到 / 缺 stopped 或 cgroup_empty 字段(旧 helper)都算未确认);
      · 两种模式都还要确认没有遗留的 legacy 子进程:按 api socket 扫 /proc(扫不了 = 未确认),
        并检查已知 pid(pids)。
    """
    d = f"{SBX_BASE}/{sid}"
    deadline = time.monotonic() + timeout
    pids = tuple(dict.fromkeys([*pids, _LAUNCHED_PIDS.get(sid, 0)]))
    while True:
        try:
            stopped = True
            if VMM_LAUNCH_MODE == "host-systemd":
                stopped = _status_proves_stopped(_runtime_status(sid, strict=True))
            if stopped:
                if not _proc_scannable():
                    stopped = False
                else:
                    # strict:枚举失败(异常)→ 落到下面的 except → 未确认,而不是"没有遗留进程"
                    stopped = not any(
                        _legacy_vmm_pid(f"{d}/{name}", strict=True)
                        for name in ("api.sock", "api-resume.sock")
                    ) and not any(_pid_alive(p) for p in pids if p)
            if stopped:
                return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)  # nosemgrep: arbitrary-sleep -- 等 VMM 退出


def _require_vmm_stopped(sid: str, action: str,
                         error: type[VmmStopUnconfirmed] = VmmStopUnconfirmed) -> None:
    """启动 / 恢复前的唯一门槛:动本沙盒的 socket、jail、恢复文件之前,先过严格停止检查。
    上一个 VMM 可能还活着(deactivating、node-agent 重启后未被接管、状态读不到),
    此时删它的 v.sock / api socket / jail 或把快照 load 进它都不安全 → 409 vmm_stop_unconfirmed。"""
    if not _confirm_vmm_stopped(sid, timeout=0):
        log_event("error", "vmm_stop_unconfirmed", sandbox_id=sid, action=action)
        raise error(VmmStopUnconfirmed.PUBLIC_MESSAGE)


def _preflight_runtimes_stopped(sid: str, action: str, owners=()) -> None:
    """写任何文件、预留 / 转移 TAP 之前的预检:本沙盒,以及要 bind 进 jail(会被 chown)
    的目录的实际运行时属主(见 _bind_dir_owners),都必须明确已停。
    在预留之前失败只是一个可重试的 409,不会留下隔离标记,也不动快照。"""
    for other in dict.fromkeys([sid, *owners]):
        _require_vmm_stopped(other, action)


def _clear_quarantine(sid: str) -> None:
    """VMM 已确认停止:解除隔离(内存 + 磁盘标记),预留本身保留给后续 resume。"""
    with _TAP_ADDR_LOCK:
        was = sid in _TAP_QUARANTINE
        _TAP_QUARANTINE.discard(sid)
        _TAP_QUARANTINE_DIRS.pop(sid, None)
    if was:
        try:
            os.remove(f"{SBX_BASE}/{_validated_vmm_id(sid)}/{_TAP_QUARANTINE_FILE}")
        except OSError:
            pass


def _quarantine_tap(sid: str, extra_dirs: tuple[str, ...] = ()) -> None:
    """保留 sid 的预留并持久化隔离标记(VMM 可能仍在用这个 tap / guest IP 及 extra_dirs)。"""
    dirs = sorted({d for d in (_managed_sandbox_dir(p) for p in extra_dirs) if d})
    with _TAP_ADDR_LOCK:
        _TAP_QUARANTINE.add(sid)
        _TAP_QUARANTINE_DIRS[sid] = dirs
        reserved = _TAP_RESERVATIONS.get(sid)
    log_event("error", "tap_quarantined", sandbox_id=sid)
    if not reserved:
        return
    try:
        path = f"{SBX_BASE}/{_validated_vmm_id(sid)}/{_TAP_QUARANTINE_FILE}"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as stream:  # 原子写:不会留下半截标记
            json.dump({"tap": reserved[0], "block": str(reserved[1]), "dirs": dirs}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except Exception as exc:
        log_event("error", "tap_quarantine_persist_failed", sandbox_id=sid,
                  error_type=type(exc).__name__)


def _release_or_quarantine(sid: str, rollback, extra_dirs: tuple[str, ...] = ()) -> bool:
    """操作失败后的收尾:VMM 确认已停 → 回滚预留,返回 True(调用方可删本次产物);
    否则隔离(预留保留、持久化,连同 extra_dirs 一起保护),返回 False(调用方不得删任何文件)。"""
    if _confirm_vmm_stopped(sid):
        rollback()
        _clear_quarantine(sid)
        _LAUNCHED_PIDS.pop(sid, None)   # 已确认停止:旧 pid 作废(防 pid 复用)
        return True
    _quarantine_tap(sid, extra_dirs)
    return False


def _recover_tap_reservations() -> int:
    """节点重启:从 SBX_BASE/*/runtime.json 重建预留表(含 suspended 沙盒,它们的 IP 固化在快照里)。
    已被其它沙盒 owned_dirs 收编的目录(暖池 claim 的来源)不单独预留。返回重建条数。"""
    if not os.path.isdir(SBX_BASE):
        return 0
    records: dict[str, dict] = {}
    for sid in os.listdir(SBX_BASE):
        if not _VMM_ID_RE.fullmatch(sid) or not os.path.isdir(f"{SBX_BASE}/{sid}"):
            continue
        metadata = _load_runtime_metadata(sid)
        qpath = f"{SBX_BASE}/{sid}/{_TAP_QUARANTINE_FILE}"
        if os.path.exists(qpath):
            try:
                with open(qpath, encoding="utf-8") as stream:
                    q = json.load(stream)
                net = ipaddress.ip_network(str(q["block"]))
                metadata = {**metadata, "tap": str(q["tap"]),
                            "ip": str(net.network_address + 2), "state": "running"}
                with _TAP_ADDR_LOCK:
                    _TAP_QUARANTINE_DIRS[sid] = [str(d) for d in q.get("dirs") or []]
            except (OSError, ValueError, KeyError, TypeError):
                log_event("error", "tap_quarantine_unreadable", sandbox_id=sid)
            with _TAP_ADDR_LOCK:
                _TAP_QUARANTINE.add(sid)
        if metadata:
            records[sid] = metadata
        elif os.path.exists(_runtime_metadata_path(sid)):
            # 读不出来就无法预留它的地址(之后可能被新沙盒占用,resume 时 409):至少要可观测。
            log_event("error", "tap_reservation_metadata_unreadable", sandbox_id=sid)
    adopted = {
        os.path.basename(str(path))
        for sid in records
        # 只认节点可信的归属账本(Continuum #3),不再信 runtime.json 里可能是旧版写进去的额外目录
        for path in _node_owned_dirs(sid)
        if os.path.basename(str(path)) != sid
    }
    # running 优先:同一 /30 若出现两份记录(不应发生),保留正在运行的那份。
    ordered = sorted(records.items(), key=lambda kv: kv[1].get("state") != "running")
    recovered = 0
    with _TAP_ADDR_LOCK:
        for sid, meta in ordered:
            if sid in adopted or sid in _TAP_RESERVATIONS:
                continue
            tap_idx = int(meta.get("tap_idx", 0) or 0)
            tap = str(meta.get("tap", "") or (f"fctap{tap_idx}" if tap_idx > 0 else ""))
            try:
                ip = ipaddress.ip_address(str(meta.get("ip", "")))
            except ValueError:
                continue
            if not tap:
                continue
            block = ipaddress.ip_network(f"{ip}/30", strict=False)
            clash = [o for o, (t, b) in _TAP_RESERVATIONS.items() if t == tap or b.overlaps(block)]
            if clash:
                log_event("error", "tap_reservation_recover_conflict", sandbox_id=sid,
                          owner=clash[0])
                continue
            _TAP_RESERVATIONS[sid] = (tap, block)
            recovered += 1
    return recovered


def _setup_tap(tap_idx: int, sid: str) -> tuple[str, str, str]:
    """建 tap + /30 子网。返回 (tap_name, host_ip, guest_ip)。
    调用方必须已用 _reserve_tap 为 sid 预留了这个 tap_idx,否则拒绝(不删/不建任何设备)。"""
    tap = f"fctap{tap_idx}"
    with _TAP_ADDR_LOCK:
        if _TAP_RESERVATIONS.get(sid, ("",))[0] != tap:
            raise RuntimeError(f"tap {tap} is not reserved for sandbox {sid}")
        return _setup_tap_locked(tap_idx, _runtime_uid(sid))


def _setup_tap_locked(tap_idx: int, vmm_uid: int) -> tuple[str, str, str]:
    tap      = f"fctap{tap_idx}"
    host_ip, guest_ip = _tap_addresses(tap_idx)
    host_if  = _host_iface()
    # 幂等清理同名残留 tap:suspend/destroy 后 tap 设备不会自动消失,
    # 若 tap_idx 被复用(暖池 resume、tap_idx 回收重分配),残留的旧 tap 会让
    # FC snapshot/load 打开设备时报 "Resource busy (os error 16)" → resume 失败。
    # 先删再建,保证设备干净。
    subprocess.run(["ip", "link", "del", tap], stderr=subprocess.DEVNULL)
    # tap 归属该沙盒的 VMM uid/gid(与 _launch_vmm 的 --uid/--gid 一致):降权运行的
    # firecracker 才能 TUNSETIFF 打开它(新内核对无属主 tap 拒绝非特权 uid → EPERM),
    # 其他沙盒的 uid 打不开。建失败(含残留同名设备没删掉)必须报错,不能沿用属主不明的旧设备。
    add = subprocess.run(["ip", "tuntap", "add", tap, "mode", "tap",
                          "user", str(vmm_uid), "group", str(vmm_uid)],
                         capture_output=True, text=True)
    if add.returncode != 0:
        raise RuntimeError(f"ip tuntap add {tap} failed: {add.stderr.strip()}")
    # guest 不用 IPv6:关掉 tap 上的 IPv6,避免 guest 经 link-local 访问宿主监听在 :: 的服务。
    _disable_ipv6(tap)
    # 地址配置失败不能静默吞掉:否则 guest 起来但没有网络,只有 vsock 能用。
    addr = subprocess.run(["ip", "addr", "add", f"{host_ip}/30", "dev", tap],
                          capture_output=True, text=True)
    if addr.returncode != 0:
        subprocess.run(["ip", "link", "del", tap], stderr=subprocess.DEVNULL)
        raise RuntimeError(
            f"ip addr add {host_ip}/30 dev {tap} failed: {addr.stderr.strip()}"
        )
    subprocess.run(["ip", "link", "set", tap, "up"])
    # NAT(幂等)
    # nosec B602 / nosemgrep: subprocess-shell-true -- shell=True 仅为 "-C 检查 || -A 添加" 幂等惯用法;
    # tap_idx 为控制面分配的 int、host_if 来自本机路由表自动探测,均非用户输入,无注入面。
    subprocess.run(
        f"iptables -t nat -C POSTROUTING -o {host_if} -j MASQUERADE 2>/dev/null || "
        f"iptables -t nat -A POSTROUTING -o {host_if} -j MASQUERADE",
        shell=True,  # nosec B602
    )
    subprocess.run(
        f"iptables -C FORWARD -i {tap} -o {host_if} -j ACCEPT 2>/dev/null || "
        f"iptables -A FORWARD -i {tap} -o {host_if} -j ACCEPT",
        shell=True,  # nosec B602
    )
    return tap, host_ip, guest_ip


_GUEST_IN_CHAIN  = "SBX-GUEST-IN"
_GUEST_FWD_CHAIN = "SBX-GUEST-FWD"
# guest 绝不应直接访问的地址:IMDS(节点实例角色凭据)、EKS Pod Identity agent。
# 169.254.169.253(VPC DNS)guest 需要用,不在此列。
_GUEST_BLOCKED_DESTS = ("169.254.169.254/32", "169.254.170.23/32")


def _guest_firewall_rules() -> list[list[str]]:
    """宿主 iptables 规则(幂等:专用链每次 flush 重建,主链只插一次跳转)。

    INPUT  -i fctap+ → SBX-GUEST-IN :只放行宿主主动发起连接的回包(SSH/反代进 guest),
                                    其余全部丢弃 —— guest 无法访问宿主任何端口(含 node-agent)。
    FORWARD -i fctap+ → SBX-GUEST-FWD:禁止 guest→其他 guest、guest→IMDS、guest→任意节点的
                                    node-agent 端口;其余(公网/VPC 服务)照常 NAT 出去。
    命中 node-agent 端口的探测先限速 LOG(前缀 sbx-guest-agent-probe),供告警检测。
    """
    port = str(LISTEN_PORT)
    probe_log = ["-m", "limit", "--limit", "6/min", "--limit-burst", "10",
                 "-j", "LOG", "--log-prefix", "sbx-guest-agent-probe "]
    rules = [
        ["-A", _GUEST_IN_CHAIN, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED",
         "-j", "ACCEPT"],
        ["-A", _GUEST_IN_CHAIN, "-p", "tcp", "--dport", port, *probe_log],
        ["-A", _GUEST_IN_CHAIN, "-j", "DROP"],
        ["-A", _GUEST_FWD_CHAIN, "-o", "fctap+", "-j", "DROP"],
    ]
    for dest in _GUEST_BLOCKED_DESTS:
        rules.append(["-A", _GUEST_FWD_CHAIN, "-d", dest, "-j", "DROP"])
    rules += [
        ["-A", _GUEST_FWD_CHAIN, "-p", "tcp", "--dport", port, *probe_log],
        ["-A", _GUEST_FWD_CHAIN, "-p", "tcp", "--dport", port, "-j", "DROP"],
        ["-A", _GUEST_FWD_CHAIN, "-j", "RETURN"],
    ]
    return rules


def _restore_arg(arg: str) -> str:
    return f'"{arg}"' if " " in arg else arg


def _guest_firewall_restore_input() -> str:
    """iptables-restore 输入:声明即 flush 并重建两条专用链,整表一次原子提交,无未防护窗口。"""
    lines = ["*filter", f":{_GUEST_IN_CHAIN} - [0:0]", f":{_GUEST_FWD_CHAIN} - [0:0]"]
    lines += [" ".join(_restore_arg(a) for a in rule) for rule in _guest_firewall_rules()]
    lines += ["COMMIT", ""]
    return "\n".join(lines)


def _ensure_jump_first(parent: str, chain: str) -> None:
    """保证 `-i fctap+ -j <chain>` 是 parent 链第 1 条且只有一条。
    kube-proxy 等组件之后插到链首的规则(如 KUBE-FORWARD 的 ACCEPT)不得先于 guest 隔离生效。
    先插到第 1 位再按行号删多余副本,任何时刻都至少有一条跳转生效。"""
    want = f"-A {parent} -i fctap+ -j {chain}"
    listed = subprocess.run(["iptables", "-S", parent], capture_output=True,
                            text=True, check=True).stdout.splitlines()
    rules = [line.strip() for line in listed if line.startswith("-A ")]
    if not rules or rules[0] != want:
        subprocess.run(["iptables", "-I", parent, "1", "-i", "fctap+", "-j", chain],
                       check=True)
        rules.insert(0, want)
    for number in sorted((i + 1 for i, r in enumerate(rules) if r == want and i > 0),
                         reverse=True):
        subprocess.run(["iptables", "-D", parent, str(number)], check=True)


def ensure_guest_firewall_jumps() -> None:
    for parent, chain in (("INPUT", _GUEST_IN_CHAIN), ("FORWARD", _GUEST_FWD_CHAIN)):
        _ensure_jump_first(parent, chain)


def _install_guest_firewall() -> None:
    """安装 guest 隔离规则;失败抛异常(调用方据此拒绝启动,fail closed)。"""
    subprocess.run(["iptables-restore", "--noflush"], input=_guest_firewall_restore_input(),
                   text=True, check=True)
    ensure_guest_firewall_jumps()
    # guest 不配 IPv6(tap 上也已 disable_ipv6):IPv6 方向一律丢弃(尽力而为,
    # 宿主未启用 ip6tables 时忽略)。
    for parent in ("INPUT", "FORWARD"):
        drop = [parent, "-i", "fctap+", "-j", "DROP"]
        try:
            if subprocess.run(["ip6tables", "-C", *drop], stderr=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL).returncode != 0:
                subprocess.run(["ip6tables", "-I", parent, "1", "-i", "fctap+", "-j", "DROP"],
                               stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        except OSError:
            break


def _disable_ipv6(tap: str) -> None:
    try:
        with open(f"/proc/sys/net/ipv6/conf/{tap}/disable_ipv6", "w") as f:
            f.write("1")
    except OSError:
        pass  # 宿主未启用 IPv6 时该文件不存在,本就无 IPv6 面


def _teardown_tap(tap: str) -> None:
    subprocess.run(["ip", "link", "del", tap], stderr=subprocess.DEVNULL)
    # 同时删掉 _setup_tap 追加的 FORWARD 规则,否则每次创建都残留一条,
    # 高密度/长时间运行后 FORWARD 链线性膨胀。
    subprocess.run(
        ["iptables", "-D", "FORWARD", "-i", tap, "-o", _host_iface(),
         "-j", "ACCEPT"],
        stderr=subprocess.DEVNULL,
    )


def _host_iface() -> str:
    if HOST_IFACE:
        return HOST_IFACE
    r = subprocess.run("ip route | awk '/default/{print $5;exit}'",
                       shell=True, capture_output=True, text=True)
    return r.stdout.strip() or "eth0"


# ---------- Firecracker 宿主运行层(systemd + jailer) ----------

_VMM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")


def _validated_vmm_id(sandbox_id: str) -> str:
    if not _VMM_ID_RE.fullmatch(sandbox_id):
        raise ValueError("sandbox id is not safe for the host runtime")
    return sandbox_id


def _host_control(
    executable: str,
    args: list[str],
    *,
    timeout: float = 30,
) -> dict:
    """Run a narrowly-scoped host helper through PID 1's namespaces."""
    command = [
        HOST_NSENTER,
        "--target", "1",
        "--mount",
        "--uts",
        "--ipc",
        "--net",
        "--pid",
        "--",
        executable,
        *args,
    ]
    completed = subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    output = completed.stdout.strip().splitlines()
    if not output:
        return {}
    try:
        return json.loads(output[-1])
    except ValueError as exc:
        raise RuntimeError(
            f"host helper returned invalid JSON: {output[-1][:512]}"
        ) from exc


def _runtime_unit_name(sandbox_id: str) -> str:
    return f"sbx-vmm-{_validated_vmm_id(sandbox_id)}.service"


def _runtime_uid(sandbox_id: str) -> int:
    # Numeric IDs do not need host passwd entries. Use a 31-bit range so
    # thousand-sandbox fleets have negligible collision probability.
    digest = hashlib.sha256(sandbox_id.encode()).digest()
    return 100000 + int.from_bytes(digest[:4], "big") % 2_000_000_000


def _vmm_writable_dir(sandbox_id: str, path: str) -> None:
    """建 VMM 需要写入的目录(如快照目录)。

    jailer 只在启动时 chown -R 沙盒目录;启动之后由 node-agent(root)新建的
    子目录仍归 root,降权运行的 firecracker 写快照会 EACCES(真机实测
    snapshot/create → Permission denied)。这里把目录交给该 VM 的运行 uid。
    """
    os.makedirs(path, exist_ok=True)
    if VMM_LAUNCH_MODE == "host-systemd" and VMM_USE_JAILER:
        uid = _runtime_uid(sandbox_id)
        os.chown(path, uid, uid)


def _runtime_bind_dirs(sandbox_id: str, extra_dirs=None) -> list[str]:
    candidates = [f"{SBX_BASE}/{sandbox_id}", *(extra_dirs or [])]
    result: list[str] = []
    for path in candidates:
        managed = _managed_sandbox_dir(str(path))
        if not managed:
            raise ValueError(f"unsafe jail bind path: {path}")
        if managed not in result:
            result.append(managed)
    return result


def _link_runtime_socket(sandbox_id: str, socket_name: str, target: str,
                         *, replace: bool = True) -> None:
    """Keep the historical socket path stable for restart recovery.

    只替换旧的 symlink,绝不删真实的 socket / 文件(可能是仍活着的 VMM 的端点)。
    replace=False(重启恢复):路径已存在就不动。"""
    compatibility_path = f"{SBX_BASE}/{sandbox_id}/{socket_name}"
    if os.path.abspath(compatibility_path) == os.path.abspath(target):
        return
    try:
        if os.path.lexists(compatibility_path):
            if not replace or not os.path.islink(compatibility_path):
                return
            os.remove(compatibility_path)
        os.symlink(target, compatibility_path)
    except OSError:
        # The actual target remains authoritative; the compatibility link only
        # improves restart discovery and legacy diagnostics.
        pass


# ---------- vCPU 绑核与 vCPU 准入 ----------
# 嵌套虚拟化(r8i/m8i/c8i 标准实例)下,L2 vCPU 线程在宿主 CPU 之间迁移会随机触发
# KVM_EXIT_FAIL_ENTRY(reason 7),guest vCPU 总数超过约 9×宿主 vCPU 后频繁出现。
# 每个 vCPU 线程固定到单个宿主 CPU 后,r8i.8xlarge 上 60:1 实测 0 失败;只限定到
# 几个 CPU 一组(线程仍能在组内迁移)无效(报告 §12)。
# 做法:VMM 起来后、vCPU 线程创建前,把进程亲和性限定到分配的 CPU(之后创建的
# 线程继承,jailer exec 也保留);InstanceStart / snapshot load 之后再把每个
# fc_vcpu N 线程各自固定到其中一个 CPU。分配按"已绑定 vCPU 数最少"挑选。
VMM_PIN_VCPUS = os.environ.get("VMM_PIN_VCPUS", "true").lower() == "true"
VMM_PIN_EXCLUDE_CPUS = os.environ.get("VMM_PIN_EXCLUDE_CPUS", "")
# 每宿主 CPU 允许提交的 guest vCPU 数;0 = 不限。绑核时 60(实测上限),
# 不绑核时 8(嵌套虚拟化下 FAIL_ENTRY 出现前的安全档)。
VCPU_OVERCOMMIT_RATIO = float(os.environ.get(
    "NODE_AGENT_VCPU_OVERCOMMIT_RATIO", "60" if VMM_PIN_VCPUS else "8"
))
_VCPU_THREAD_RE = re.compile(r"fc_vcpu (\d+)")
_PIN_LOCK = threading.Lock()
# sid → 第 i 个 vCPU 绑定的宿主 CPU。包含已预留但 VMM 尚未起来的沙盒。
_PINNED: dict[str, list[int]] = {}
# sid → 已提交的 vCPU 数(准入用;不绑核时也计数)。
_COMMITTED_VCPUS: dict[str, int] = {}


def _pin_log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


class VcpuCapacityError(RuntimeError):
    """节点已提交的 vCPU 达到上限 → 409,控制面换节点。"""


def _parse_cpu_list(spec: str) -> set[int]:
    cpus: set[int] = set()
    for part in (spec or "").replace(" ", "").split(","):
        if not part:
            continue
        first, _, last = part.partition("-")
        lo = int(first)
        hi = int(last) if last else lo
        cpus.update(range(lo, hi + 1))
    return cpus


def _host_cpus() -> list[int]:
    try:
        with open("/sys/devices/system/cpu/online", encoding="utf-8") as stream:
            online = _parse_cpu_list(stream.read().strip())
    except OSError:
        online = set(range(os.cpu_count() or 1))
    usable = online - _parse_cpu_list(VMM_PIN_EXCLUDE_CPUS)
    return sorted(usable or online)


def _vcpu_capacity() -> int:
    if VCPU_OVERCOMMIT_RATIO <= 0:
        return 0
    return int(len(_host_cpus()) * VCPU_OVERCOMMIT_RATIO)


def _vcpu_usage() -> dict:
    with _PIN_LOCK:
        committed = sum(_COMMITTED_VCPUS.values())
    capacity = _vcpu_capacity()
    return {
        "vcpu_committed": committed,
        "vcpu_capacity": capacity,
        # 不限时上报 -1,控制面视为无限
        "vcpu_free": max(0, capacity - committed) if capacity else -1,
        "vcpu_pinning": VMM_PIN_VCPUS,
    }


def _reserve_vcpus(sid: str, vcpus: int) -> list[int]:
    """准入 + 按已绑定数最少分配 vcpus 个不同的宿主 CPU(同一沙盒重复调用会补足/复用)。"""
    vcpus = max(1, int(vcpus))
    with _PIN_LOCK:
        previous = _COMMITTED_VCPUS.get(sid, 0)
        capacity = _vcpu_capacity()
        committed = sum(_COMMITTED_VCPUS.values()) - previous
        if capacity and committed + vcpus > capacity:
            raise VcpuCapacityError(
                f"vcpu_capacity_exceeded: committed={committed} "
                f"requested={vcpus} capacity={capacity}"
            )
        _COMMITTED_VCPUS[sid] = vcpus
        if not VMM_PIN_VCPUS:
            return []
        current = list(_PINNED.get(sid, []))[:vcpus]
        if len(current) == vcpus:
            _PINNED[sid] = current
            return current
        load = {cpu: 0 for cpu in _host_cpus()}
        for other, cpus in _PINNED.items():
            if other == sid:
                continue
            for cpu in cpus:
                if cpu in load:
                    load[cpu] += 1
        for cpu in current:
            load.pop(cpu, None)
        extra = sorted(load, key=lambda cpu: (load[cpu], cpu))
        current.extend(extra[: vcpus - len(current)])
        _PINNED[sid] = current
        return current


def _release_vcpus(sid: str) -> None:
    with _PIN_LOCK:
        _PINNED.pop(sid, None)
        _COMMITTED_VCPUS.pop(sid, None)


def _vcpu_threads(pid: int) -> list[tuple[int, int]]:
    """[(vcpu_index, tid)],按 index 排序。读不到(进程已退出/权限)返回 []。"""
    out = []
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return []
    for tid in tids:
        try:
            with open(f"/proc/{pid}/task/{tid}/comm", encoding="utf-8") as stream:
                match = _VCPU_THREAD_RE.fullmatch(stream.read().strip())
        except OSError:
            continue
        if match:
            out.append((int(match.group(1)), int(tid)))
    return sorted(out)


def _prepin_vmm(sid: str, pid: int, vcpus: int) -> None:
    """vCPU 线程创建前把 VMM 现有线程限定到分配的 CPU 集合(新线程继承)。"""
    if not VMM_PIN_VCPUS or pid <= 0:
        return
    cpus = set(_reserve_vcpus(sid, vcpus))
    try:
        tids = [int(t) for t in os.listdir(f"/proc/{pid}/task")]
    except OSError:
        tids = [pid]
    for tid in tids:
        try:
            os.sched_setaffinity(tid, cpus)
        except OSError as exc:
            _pin_log(f"[pin] {sid}: prepin tid {tid} failed: {exc}")


def _pin_vcpu_threads(sid: str, pid: int, timeout: float = 5.0) -> list[int]:
    """InstanceStart / snapshot load 之后,把每个 fc_vcpu N 线程固定到单个 CPU。

    实际 vCPU 数以线程为准(resume 时调用方给的只是提示),多出来的会补分配。
    失败只记日志不中断:VM 已在运行,绑不上只是失去 FAIL_ENTRY 防护。
    """
    if not VMM_PIN_VCPUS or pid <= 0:
        return []
    deadline = time.monotonic() + timeout
    threads = _vcpu_threads(pid)
    while not threads and time.monotonic() < deadline:
        time.sleep(0.02)
        threads = _vcpu_threads(pid)
    if not threads:
        _pin_log(f"[pin] {sid}: no fc_vcpu threads found for pid {pid}")
        return []
    try:
        cpus = _reserve_vcpus(sid, len(threads))
    except VcpuCapacityError as exc:
        # 线程比预留多(resume 提示偏小)且节点已满:仍按已有预留轮转绑定
        _pin_log(f"[pin] {sid}: {exc}; reuse existing reservation")
        with _PIN_LOCK:
            cpus = list(_PINNED.get(sid, [])) or [_host_cpus()[0]]
    for index, tid in threads:
        cpu = cpus[index % len(cpus)]
        try:
            os.sched_setaffinity(tid, {cpu})
        except OSError as exc:
            _pin_log(f"[pin] {sid}: pin vcpu {index} (tid {tid}) to cpu {cpu} failed: {exc}")
    # 其余线程(API、virtio/vsock 设备模拟)不进 KVM_RUN、不持有 VMCS,迁移不会触发
    # FAIL_ENTRY;放开到全部 CPU,避免它们和本 VM 的 vCPU 抢同一个核。真机 A/B
    # (1920 VM、64 个繁忙)对空闲 VM 的 exec 延迟没有可测差异(报告 §13)。
    _unpin_vmm_threads(sid, pid, {tid for _index, tid in threads})
    return cpus


def _unpin_vmm_threads(sid: str, pid: int, vcpu_tids: set[int]) -> None:
    cpus = set(_host_cpus())
    try:
        tids = [int(t) for t in os.listdir(f"/proc/{pid}/task")]
    except OSError:
        return
    for tid in tids:
        if tid in vcpu_tids:
            continue
        try:
            os.sched_setaffinity(tid, cpus)
        except OSError as exc:
            _pin_log(f"[pin] {sid}: unpin vmm thread {tid} failed: {exc}")


def _adopt_pinning(sid: str, pid: int) -> None:
    """node-agent 重启后,从存活 VMM 的线程亲和性重建预留表(不改动绑定)。"""
    threads = _vcpu_threads(pid) if pid > 0 else []
    cpus = []
    for _index, tid in threads:
        try:
            allowed = os.sched_getaffinity(tid)
        except OSError:
            continue
        if len(allowed) == 1:
            cpus.append(next(iter(allowed)))
    with _PIN_LOCK:
        _COMMITTED_VCPUS[sid] = max(1, len(threads))
        if cpus:
            _PINNED[sid] = cpus


def _launch_vmm(
    sandbox_id: str,
    socket_name: str,
    mem_mib: int,
    *,
    bind_dirs=None,
    log_name: str = "vmm.log",
    bind_aliases=None,
    bind_owners=(),
) -> tuple[int, str, str]:
    """Launch one VMM and return (pid, host_api_socket, runtime_unit).

    bind_owners:bind 目录的实际运行时属主中,不能由目录名推出的那些(被转移的暖池目录
    的认领者),交给 helper 在清理 / chown 之前一并确认已停。

    bind_aliases: [(sandbox_dir, alias_id)],在 jail 内把该目录再挂到
    /var/lib/sbx/{alias_id}(内存模板恢复用,见 op_create_from_template)。
    """
    sid = _validated_vmm_id(sandbox_id)
    _require_compatible_firecracker()
    d = f"{SBX_BASE}/{sid}"
    os.makedirs(d, exist_ok=True)
    if socket_name not in {"api.sock", "api-resume.sock"}:
        raise ValueError("unsupported Firecracker API socket name")
    # 宿主 start 会删 API socket 和 jail、legacy 分支会删 socket:上一个 VMM 必须明确已停。
    _require_vmm_stopped(sid, "launch", VmmStartRefused)

    if VMM_LAUNCH_MODE == "host-systemd":
        uid = _runtime_uid(sid)
        args = [
            "start",
            "--id", sid,
            "--socket-name", socket_name,
            # Guest memory plus VMM/device overhead. The service cgroup is
            # independent from the node-agent Pod cgroup.
            "--memory-mib", str(
                int(mem_mib) + max(1024, int(mem_mib) // 4)
            ),
            "--uid", str(uid),
            "--gid", str(uid),
            "--jailer", "1" if VMM_USE_JAILER else "0",
            # 旧 helper 遇到未知参数在任何改动前退出:缓存的能力检查跨过 helper 回滚也不会误启动。
            "--contract", str(HOST_HELPER_START_CONTRACT),
        ]
        for path in _runtime_bind_dirs(sid, bind_dirs):
            args.extend(["--bind-dir", path])
        for path, alias in bind_aliases or []:
            managed = _managed_sandbox_dir(str(path))
            if not managed or not _VMM_ID_RE.fullmatch(str(alias)):
                raise ValueError(f"unsafe jail bind alias: {path}:{alias}")
            args.extend(["--bind-alias", f"{managed}:{alias}"])
        for owner in bind_owners:
            args.extend(["--bind-owner", _validated_vmm_id(owner)])
        try:
            result = _host_control(HOST_VMM_CTL, args, timeout=45)
        except subprocess.CalledProcessError as exc:
            if exc.returncode == HOST_START_REFUSED_RC:
                log_event("error", "vmm_start_refused", sandbox_id=sid)
                raise VmmStartRefused(VmmStopUnconfirmed.PUBLIC_MESSAGE) from exc
            raise
        if result.get("already_running") is not False:
            # 旧版 helper 对 active 的 unit 回 already_running:true,返回的是上一个进程:
            # 不能接管、不能往里 load 快照,也不能当成本次启动的 VMM 去停 / 删 tap。
            log_event("error", "vmm_start_already_running", sandbox_id=sid)
            raise VmmStopUnconfirmed(VmmStopUnconfirmed.PUBLIC_MESSAGE)
        pid = int(result.get("pid", 0) or 0)
        sock = str(result.get("socket", ""))
        unit = str(result.get("unit", "")) or _runtime_unit_name(sid)
        if pid > 0:
            _LAUNCHED_PIDS[sandbox_id] = pid
        if pid <= 0 or not sock:
            raise RuntimeError("host runtime did not return pid/socket")
        _link_runtime_socket(sid, socket_name, sock)
        return pid, sock, unit

    if VMM_LAUNCH_MODE != "subprocess":
        raise RuntimeError(
            f"unsupported VMM_LAUNCH_MODE={VMM_LAUNCH_MODE!r}"
        )
    if bind_aliases:
        raise RuntimeError("bind aliases require host-systemd + jailer")
    if VMM_USE_JAILER:
        raise RuntimeError(
            "VMM_USE_JAILER requires VMM_LAUNCH_MODE=host-systemd"
        )

    sock = f"{d}/{socket_name}"
    try:
        os.remove(sock)
    except FileNotFoundError:
        pass
    with open(f"{d}/{log_name}", "w") as log_file:
        process = subprocess.Popen(
            [FC_BIN, "--api-sock", sock],
            stdout=log_file,
            stderr=log_file,
        )
    _LAUNCHED_PIDS[sandbox_id] = process.pid
    return process.pid, sock, ""


def _runtime_status(sandbox_id: str, *, strict: bool = False) -> dict:
    if VMM_LAUNCH_MODE != "host-systemd":
        return {}
    try:
        return _host_control(
            HOST_VMM_CTL,
            ["status", "--id", _validated_vmm_id(sandbox_id)],
            timeout=5,
        )
    except Exception:
        if strict:
            raise
        return {}


def _legacy_vmm_pid(api_socket, *, strict: bool = False) -> int | None:
    """Find a pre-systemd Firecracker child during an in-place rollout.

    api_socket 可以是单个路径或路径集合。strict=True 时进程表不可读按"无法判断"
    抛错,而不是当成没有 VMM。
    """
    sockets = [api_socket] if isinstance(api_socket, str) else list(api_socket)
    expected = set(sockets) | {os.path.realpath(path) for path in sockets}
    try:
        proc_entries = os.scandir("/proc")
    except OSError:
        if strict and sys.platform.startswith("linux"):
            raise
        return None
    with proc_entries:
        for entry in proc_entries:
            if not entry.name.isdigit():
                continue
            try:
                raw = _read_proc_cmdline(
                    f"/proc/{entry.name}/cmdline"
                )
                argv = [
                    value.decode(errors="replace")
                    for value in raw.split(b"\0")
                    if value
                ]
                for index, value in enumerate(argv[:-1]):
                    if value == "--api-sock" and argv[index + 1] in expected:
                        return int(entry.name)
            except (FileNotFoundError, ProcessLookupError):
                continue  # 进程在枚举期间退出
            except (OSError, ValueError):
                if strict:
                    raise  # 读不了(权限等):无法排除它就是 VMM
                continue
    return None


def _read_proc_cmdline(path: str) -> bytes:
    """Small indirection kept patchable in unit tests."""
    with open(path, "rb") as stream:
        return stream.read()


def _stop_vmm_best_effort(sandbox_id: str, vm: dict) -> None:
    """发出停止指令,但不让宿主侧的 stop 失败(helper 非零退出 / 超时)变成通用 500。
    是否真的停了由唯一的严格检查 _confirm_vmm_stopped 判定:未确认 → 隔离 / 不删 TAP / 类型化 409。"""
    try:
        _stop_vmm(sandbox_id, vm)
    except Exception as exc:
        log_event("error", "vmm_stop_failed", sandbox_id=sandbox_id,
                  error_type=type(exc).__name__)


def _stop_vmm(sandbox_id: str, vm: dict) -> None:
    """Stop a host-owned service or the legacy child process."""
    _release_vcpus(sandbox_id)
    if vm.get("runtime_unit"):
        _host_control(
            HOST_VMM_CTL,
            [HOST_STRICT_STOP_VERB, "--id", _validated_vmm_id(sandbox_id)],
            timeout=30,
        )
        return
    if vm.get("pid"):
        try:
            os.kill(int(vm["pid"]), signal.SIGTERM)
        except (ProcessLookupError, ValueError, TypeError):
            pass
        return
    runtime = _runtime_status(sandbox_id)
    if runtime.get("active") or runtime.get("stopped") is False:  # 含 deactivating / cgroup 未空
        _host_control(
            HOST_VMM_CTL,
            [HOST_STRICT_STOP_VERB, "--id", _validated_vmm_id(sandbox_id)],
            timeout=30,
        )


# ---------- Firecracker 启动 ----------

def _clear_stale_vsock_socket(sandbox_id: str) -> None:
    """清掉上一次(已停止的)VMM 遗留在 {SBX_BASE}/{id}/v.sock 的 UDS。

    vsock 现在是必需设备(Continuum #3):VMM 在 PUT /vsock 之后退出会把 socket 文件
    留在状态目录里,同 ID 的创建重试就会卡在 EADDRINUSE。只删这一个固定的 per-ID 路径,
    且只在确认该 ID 的运行时已明确停止后才删;与该 ID 的 create/destroy/resume 共用
    同一对生命周期锁(均可重入),不会和它们交错。无法确认(状态不可得、仍 active、仍被
    跟踪)一律拒绝而不是猜测。
    """
    sid = _validated_vmm_id(sandbox_id)
    with _vm_operation_lock(sid), _vm_lifecycle(sid):
        with _LOCK:
            tracked = sid in _VMS
        if tracked:
            raise RuntimeError(f"sandbox {sid} is tracked; refusing to clear vsock socket")
        # 与 destroy / 回滚路径共用唯一的严格停止检查:systemd 明确 stopped(含空 cgroup)、
        # 没有遗留 legacy 进程、进程表可读、已知 pid 已退出;任何不明状态都拒绝而不是猜测。
        if not _confirm_vmm_stopped(sid, timeout=0):
            log_event("error", "vmm_stop_unconfirmed", sandbox_id=sid, action="clear_vsock")
            raise VmmStartRefused(VmmStopUnconfirmed.PUBLIC_MESSAGE)
        path = f"{SBX_BASE}/{sid}/v.sock"
        if os.path.islink(path) or (os.path.lexists(path) and not os.path.isdir(path)):
            os.remove(path)


def _start_fc(sandbox_id: str, rootfs: str, tap: str, cpu: int,
               mem_mib: int, kernel: str, env: dict,
               guest_ip: str = "", host_ip: str = "",
               balloon: dict | None = None) -> tuple[int, str, str]:
    """
    启动 Firecracker，返回 (pid, api_sock, runtime_unit)。
    生产模式由宿主 systemd + jailer 提供独立 cgroup/chroot。
    """
    if JUICEFS_ENABLED:
        raise RuntimeError(JUICEFS_UNSUPPORTED_MSG)
    d    = f"{SBX_BASE}/{sandbox_id}"
    os.makedirs(d, exist_ok=True)
    # 同 ID 重试:先清上次遗留的 v.sock,否则必需的 PUT /vsock 会 EADDRINUSE。
    _clear_stale_vsock_socket(sandbox_id)
    pid, sock, runtime_unit = _launch_vmm(
        sandbox_id,
        "api.sock",
        mem_mib,
        bind_dirs=[d],
        log_name="vm.log",
    )

    if not _wait_sock(sock, timeout=30.0):
        _stop_vmm_best_effort(
            sandbox_id,
            {"pid": pid, "runtime_unit": runtime_unit},
        )
        raise RuntimeError("firecracker API socket 未就绪")

    try:
        _prepin_vmm(sandbox_id, pid, cpu)
        # 配置 VM。boot_args 只含网络参数,绝不放任何凭据/共享基础设施地址(见 JUICEFS_UNSUPPORTED_MSG)。
        # 里程碑 B: 注入 guest 网络(SBX_IP/SBX_GW),让 init 配成 node-agent 期望的
        # 172.18.{tap_idx}.2,从而宿主能 SSH 到 guest 做 exec。
        net_args = (
            f"SBX_IP={guest_ip} SBX_GW={host_ip} "
            if guest_ip and host_ip else ""
        )
        boot_args = (
            "console=ttyS0 reboot=k panic=1 pci=off "
            f"init=/sbin/sbxinit {net_args}"
        )

        _fc(sock, "PUT", "/boot-source", {
            "kernel_image_path": kernel,
            "boot_args": boot_args,
        })
        _fc(sock, "PUT", "/drives/rootfs", {
            "drive_id": "rootfs", "path_on_host": rootfs,
            "is_root_device": True, "is_read_only": False,
        })
        # track_dirty_pages=True:开启脏页跟踪,是 Diff 增量快照的前提。
        _fc(sock, "PUT", "/machine-config", {
            "vcpu_count": cpu,
            "mem_size_mib": mem_mib,
            "track_dirty_pages": True,
        })
        _fc(sock, "PUT", "/network-interfaces/eth0", {
            "iface_id": "eth0",
            "host_dev_name": tap,
        })
        # 可选 virtio-balloon(只能 boot 前配置):free_page_reporting 让 guest
        # 把释放的页还给宿主(宿主 RSS 随之下降),是内存超分的前提之一。
        if balloon:
            _fc(sock, "PUT", "/balloon", {
                "amount_mib": int(balloon.get("amount_mib", 0)),
                "deflate_on_oom": bool(balloon.get("deflate_on_oom", True)),
                "stats_polling_interval_s": int(
                    balloon.get("stats_polling_interval_s", 0)
                ),
                **({"free_page_reporting": True}
                   if balloon.get("free_page_reporting") else {}),
            })
        # vsock 是必需设备:resume 总是用 vsock_override 把 UDS 固定到 {d}/v.sock
        # (Continuum #3),而 Firecracker 对无 vsock 设备的快照会拒绝该 override。
        # 配置失败即创建失败,保证每个快照都带 vsock 设备。
        vsock_path = f"{d}/v.sock"
        _fc(sock, "PUT", "/vsock", {
            "vsock_id": "vsock0",
            "guest_cid": 3,
            "uds_path": vsock_path,
        })
        _fc(sock, "PUT", "/actions", {"action_type": "InstanceStart"})
        _pin_vcpu_threads(sandbox_id, pid)
    except Exception:
        _stop_vmm_best_effort(
            sandbox_id,
            {"pid": pid, "runtime_unit": runtime_unit},
        )
        raise

    return pid, sock, runtime_unit


def _tap_idx_from_d(d: str) -> int:
    try:
        with _LOCK:
            for v in _VMS.values():
                if v.get("dir") == d:
                    return v.get("tap_idx", 1)
    except Exception:
        pass
    return 1


# ---------- Firecracker UDS HTTP ----------

def _fc(
    sock: str,
    method: str,
    path: str,
    body=None,
    timeout: float = 15,
) -> dict:
    conn = http.client.HTTPConnection("localhost", timeout=timeout)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    conn.sock = s
    try:
        s.connect(sock)
        data = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data,
                     headers={"Content-Type": "application/json"})
        r = conn.getresponse()
        raw = r.read()
        if r.status >= 400:
            raise RuntimeError(f"firecracker {method} {path} → {r.status}: {raw.decode(errors='replace')}")
        return json.loads(raw) if raw else {}
    finally:
        conn.close()


def _wait_sock(path: str, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(path):
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(0.1)
                    s.connect(path)
                return True
            except OSError:
                pass
        time.sleep(0.05)  # nosemgrep: arbitrary-sleep -- 轮询 socket 就绪的退避间隔
    return False


# ---------- S3 helpers(调 aws cli,零额外依赖) ----------

def _s3_upload_sync(local_dir: str, s3_prefix: str, retries: int = 3) -> None:
    """
    同步把 local_dir 里的快照上传到 s3_prefix,失败指数退避重试。
    全部失败则抛异常 —— 调用方(op_suspend)据此决定不释放 VMM 内存,
    保证不变式:标 suspended ⟺ S3 确有快照(P0-2,杜绝静默丢数据)。
    """
    if not s3_prefix:
        return
    started = time.monotonic()
    last_err: Exception | None = None
    for attempt in range(retries):
        r = subprocess.run(
            ["aws", "s3", "sync", local_dir, s3_prefix,
             "--region", AWS_REGION, "--only-show-errors"],
            capture_output=True, text=True,
        )
        if r.returncode == 0:
            record_snapshot_transfer(
                "upload", "success", time.monotonic() - started
            )
            return
        last_err = RuntimeError(
            f"aws s3 sync rc={r.returncode}: {r.stderr.strip()[:500]}")
        if attempt < retries - 1:
            time.sleep(2 ** attempt)  # nosemgrep: arbitrary-sleep -- 上传重试退避
    record_snapshot_transfer("upload", "error", time.monotonic() - started)
    record_snapshot_error("upload")
    raise last_err or RuntimeError("s3 upload failed")


def _s3_download(s3_prefix: str, local_dir: str) -> None:
    """同步从 S3 拉三件套到 local_dir(resume 前调用)。"""
    if not s3_prefix:
        return
    os.makedirs(local_dir, exist_ok=True)
    started = time.monotonic()
    # 只拉快照约定的顶层文件,前缀下其它 key(子目录、任意文件名)一律不落盘。
    include_args: list[str] = ["--exclude", "*"]
    for name in (*_SNAPSHOT_FILES, _SNAPSHOT_MANIFEST, "rootfs.ext4"):
        include_args += ["--include", name]
    try:
        subprocess.run(
            ["aws", "s3", "sync", s3_prefix, local_dir, *include_args,
             "--region", AWS_REGION, "--quiet"],
            check=True,
        )
        record_snapshot_transfer(
            "download", "success", time.monotonic() - started
        )
    except Exception:
        record_snapshot_transfer(
            "download", "error", time.monotonic() - started
        )
        record_snapshot_error("download")
        raise


_SNAPSHOT_MANIFEST = "integrity.json"
_SNAPSHOT_FILES = (
    "vm.snapshot",
    "vm.mem",
    "vm.snapshot.base",
    "vm.mem.base",
)
_BASE_SNAPSHOT_FILES = frozenset(("vm.snapshot.base", "vm.mem.base"))
_BASE_HASH_CACHE: dict[str, tuple[tuple[int, int, int, int, int], str]] = {}
_BASE_HASH_CACHE_LOCK = threading.Lock()

# Diff 快照的落盘方式:
#   sparse  旧方式。Diff 写成新的稀疏文件,resume 时按 SEEK_DATA/SEEK_HOLE 叠加到
#           base 上。要求文件系统的空洞粒度精确到 4 KiB 页(XFS/ext4 满足);
#           ZFS(空洞粒度=recordsize)和 Lustre 不满足 → 未写的页被当成"有数据"
#           以零覆盖 base,resume 后 guest 静默损坏(真机实测 triple fault)。
#   inplace 先把 base block-clone 成同尺寸 vm.mem,再让 Firecracker 把 Diff 原地
#           写进去(Firecracker 对已存在且尺寸匹配的 mem 文件做原地合并),结果即
#           完整内存镜像,resume 直接 load,不依赖 SEEK_DATA。
#   auto    ZFS 上用 inplace,其余用 sparse(默认)。
SNAPSHOT_DIFF_MODE = os.environ.get("SNAPSHOT_DIFF_MODE", "auto").strip().lower()
_INPLACE_MARKER = "vm.mem.inplace"
# 这些文件系统自带端到端块校验,inplace 的整份 vm.mem 不在关键路径上再做
# sha256(否则每个沙盒要冷读一遍完整内存镜像,吃掉 Spot 窗口的 EBS 带宽)。
_CHECKSUMMING_FS = frozenset(("zfs",))


def _fs_type(path: str) -> str:
    try:
        return subprocess.run(
            ["stat", "-f", "-c", "%T", path],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    except Exception:
        return ""


def _diff_mode(snap_dir: str) -> str:
    if SNAPSHOT_DIFF_MODE in ("sparse", "inplace"):
        return SNAPSHOT_DIFF_MODE
    return "inplace" if _fs_type(snap_dir) == "zfs" else "sparse"


class SnapshotIntegrityError(RuntimeError):
    pass


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _file_identity(path: str) -> tuple[int, int, int, int, int]:
    stat = os.stat(path)
    return (
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
    )


# 内存模板文件(.memtpl/*/vm.mem)发布后只读、被各沙盒硬链接为 vm.mem.base。
# 硬链接/jailer chown 会改 ctime,按 (dev, ino) + size/mtime 认模板摘要,
# 避免每个沙盒都把同一份模板冷读一遍。
_TEMPLATE_DIGESTS: dict[tuple[int, int], tuple[int, int, str]] = {}


def _template_digest(path: str) -> str | None:
    st = os.stat(path)
    with _BASE_HASH_CACHE_LOCK:
        hit = _TEMPLATE_DIGESTS.get((st.st_dev, st.st_ino))
    if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
        return hit[2]
    return None


def _snapshot_file_hash(path: str, name: str) -> str:
    if name not in _BASE_SNAPSHOT_FILES:
        return _sha256_file(path)
    template = _template_digest(path)
    if template:
        return template
    identity = _file_identity(path)
    with _BASE_HASH_CACHE_LOCK:
        cached = _BASE_HASH_CACHE.get(path)
    if cached and cached[0] == identity:
        return cached[1]
    digest = _sha256_file(path)
    with _BASE_HASH_CACHE_LOCK:
        _BASE_HASH_CACHE[path] = (identity, digest)
    return digest


def _clear_base_hash_cache(sandbox_dir: str) -> None:
    prefix = os.path.abspath(sandbox_dir) + os.sep
    with _BASE_HASH_CACHE_LOCK:
        stale = [
            path for path in _BASE_HASH_CACHE
            if os.path.abspath(path).startswith(prefix)
        ]
        for path in stale:
            del _BASE_HASH_CACHE[path]


_FS_INTEGRITY_FILES = frozenset(("vm.mem", "vm.mem.base"))


def _fs_checksummed_mem(snap_dir: str) -> bool:
    """inplace 模式且文件系统自带块校验:整份内存镜像交给文件系统担保。"""
    return (
        _diff_mode(snap_dir) == "inplace"
        and _fs_type(snap_dir) in _CHECKSUMMING_FS
    )


def _write_snapshot_manifest(snap_dir: str) -> dict:
    files = {}
    fs_checksummed = _fs_checksummed_mem(snap_dir)
    for name in _SNAPSHOT_FILES:
        path = os.path.join(snap_dir, name)
        if os.path.isfile(path):
            if fs_checksummed and name in _FS_INTEGRITY_FILES:
                files[name] = {
                    "size": os.path.getsize(path),
                    "integrity": f"filesystem:{_fs_type(snap_dir)}",
                }
                continue
            files[name] = {
                "size": os.path.getsize(path),
                "sha256": _snapshot_file_hash(path, name),
            }
    if "vm.snapshot" not in files or "vm.mem" not in files:
        raise SnapshotIntegrityError("snapshot is missing required files")
    manifest = {"version": 1, "algorithm": "sha256", "files": files}
    target = os.path.join(snap_dir, _SNAPSHOT_MANIFEST)
    temporary = f"{target}.tmp"
    with open(temporary, "w", encoding="ascii") as stream:
        json.dump(manifest, stream, sort_keys=True, separators=(",", ":"))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)
    return manifest


def _verify_snapshot_manifest(snap_dir: str) -> dict:
    target = os.path.join(snap_dir, _SNAPSHOT_MANIFEST)
    try:
        with open(target, encoding="ascii") as stream:
            manifest = json.load(stream)
    except (OSError, ValueError) as exc:
        raise SnapshotIntegrityError("snapshot integrity manifest is unavailable") from exc
    if manifest.get("version") != 1 or manifest.get("algorithm") != "sha256":
        raise SnapshotIntegrityError("snapshot integrity manifest is unsupported")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise SnapshotIntegrityError("snapshot integrity manifest is empty")
    for name, expected in files.items():
        if name not in _SNAPSHOT_FILES or not isinstance(expected, dict):
            raise SnapshotIntegrityError("snapshot integrity manifest is invalid")
        path = os.path.join(snap_dir, name)
        if not os.path.isfile(path):
            raise SnapshotIntegrityError(f"snapshot file is missing: {name}")
        if os.path.getsize(path) != expected.get("size"):
            raise SnapshotIntegrityError(f"snapshot size mismatch: {name}")
        integrity = expected.get("integrity")
        if integrity:
            # 只接受由自带块校验的文件系统担保的 inplace 内存镜像
            if (
                name not in _FS_INTEGRITY_FILES
                or integrity != f"filesystem:{_fs_type(snap_dir)}"
                or _fs_type(snap_dir) not in _CHECKSUMMING_FS
            ):
                raise SnapshotIntegrityError(
                    f"snapshot integrity mode unsupported here: {name} {integrity}"
                )
            continue
        if _snapshot_file_hash(path, name) != expected.get("sha256"):
            raise SnapshotIntegrityError(f"snapshot checksum mismatch: {name}")
    if "vm.snapshot" not in files or "vm.mem" not in files:
        raise SnapshotIntegrityError("snapshot manifest omits required files")
    return manifest


def _record_snapshot_verification(snap_dir: str) -> dict:
    started = time.monotonic()
    try:
        manifest_path = os.path.join(snap_dir, _SNAPSHOT_MANIFEST)
        if not os.path.exists(manifest_path):
            try:
                _write_snapshot_manifest(snap_dir)
                record_snapshot_legacy_migration("success")
                log_event(
                    "warning",
                    "legacy_snapshot_manifest_created",
                    snapshot_dir=snap_dir,
                )
            except Exception:
                record_snapshot_legacy_migration("error")
                raise
        manifest = _verify_snapshot_manifest(snap_dir)
        record_snapshot_verify("success", time.monotonic() - started)
        return manifest
    except Exception:
        record_snapshot_verify("error", time.monotonic() - started)
        record_snapshot_error("verify")
        raise


# ---------- 操作实现 ----------

def _op_create_locked(body: dict) -> dict:
    sid      = _sandbox_id(body.get("id"))
    tap_idx  = _int_in_range(body.get("tap_idx"), 0, MAX_TAP_IDX, "tap_idx")
    cpu      = _int_in_range(body.get("cpu", 2), 1, MAX_VCPU, "cpu")
    mem_mib  = _int_in_range(body.get("mem_mib", 4096), 128, MAX_MEM_MIB, "mem_mib")
    kernel   = _kernel_path(body.get("kernel"))
    env      = body.get("env", {})
    # rootfs 路径不由调用方决定:固定 {SBX_BASE}/{id}/rootfs.ext4;若传了必须与约定一致。
    if body.get("rootfs_path") not in (None, ""):
        _, owner = _sandbox_path(body["rootfs_path"], "rootfs.ext4", "rootfs_path")
        if owner != sid:
            raise RequestValidationError("path_owner_mismatch", "rootfs_path")

    # Operator reconciliation is level-triggered: after a watch reconnect or
    # process crash it may repeat a create whose side effect already
    # succeeded. Make the node boundary idempotent so the retry cannot start a
    # second Firecracker process or overwrite the running VM's rootfs.
    with _LOCK:
        existing = _VMS.get(sid)
        if existing and existing.get("state") == "running":
            return {
                "state": "running",
                "ip": existing.get("ip", ""),
                "already_exists": True,
            }
        if existing:
            raise RuntimeError(
                f"sandbox {sid} already exists in state "
                f"{existing.get('state', 'unknown')}"
            )

    # vCPU 准入放在拷 rootfs 之前:节点已满时尽快 409,控制面换节点。
    return _with_vcpu_reservation(
        sid, cpu,
        lambda: _create_reserved(sid, body, tap_idx, cpu, mem_mib, kernel, env),
    )


def op_create(body: dict) -> dict:
    # 整个准备(rootfs / tap / helper start)都持有本 ID 的操作锁 + 生命周期锁(可重入),
    # 同 ID 的并发生命周期调用不能在停止证明之后、启动之前插进来。
    sid = _sandbox_id(body.get("id"))
    with _vm_operation_lock(sid), _vm_lifecycle(sid):
        return _op_create_locked(body)


def _refuse_adopted_dir(fences: ExitStack, sid: str) -> None:
    """create / template / destroy 共用的属主围栏:本沙盒目录若已被别的沙盒认领(持久化的
    反向归属,重启后也在),先给认领者加锁(忙 → 409),再拒绝覆盖 / 删除。"""
    _, claimers, _ = _fence_bind_owners(
        fences, sid, lambda: [f"{SBX_BASE}/{sid}"])
    if claimers:
        log_event("error", "directory_adopted", sandbox_id=sid)
        raise DirectoryAdopted(DirectoryAdopted.PUBLIC_MESSAGE)


def _create_reserved(sid: str, body: dict, tap_idx: int, cpu: int,
                     mem_mib: int, kernel: str, env: dict) -> dict:
    with ExitStack() as fences:
        _refuse_adopted_dir(fences, sid)
        return _create_reserved_fenced(sid, body, tap_idx, cpu, mem_mib, kernel, env)


def _create_reserved_fenced(sid: str, body: dict, tap_idx: int, cpu: int,
                            mem_mib: int, kernel: str, env: dict) -> dict:
    # 覆盖 rootfs、建 tap 之前:同 ID 的旧运行时必须明确已停(预留之前,失败不隔离)。
    _preflight_runtimes_stopped(sid, "create")
    # 先预留 tap 名 + /30(冲突尽早 409,不写任何文件);失败路径一律回滚预留。
    rollback_tap = _reserve_tap(sid, tap_idx)
    try:
        return _create_with_tap(sid, body, tap_idx, cpu, mem_mib, kernel, env)
    except VmmStartRefused:
        rollback_tap()          # 什么都没启动:干净释放,不隔离
        raise
    except BaseException:
        with _LOCK:
            registered = (_VMS.get(sid) or {}).get("state") == "running"
        if not registered:
            _release_or_quarantine(sid, rollback_tap)
        raise


def _create_with_tap(sid: str, body: dict, tap_idx: int, cpu: int,
                     mem_mib: int, kernel: str, env: dict) -> dict:
    d = f"{SBX_BASE}/{sid}"
    _no_symlink(d, "id")
    os.makedirs(d, exist_ok=True)

    # CoW 复制基础 rootfs 到沙盒目录(src 是全局基础镜像,dst 是沙盒私有副本)。
    # 按控制面传的 rootfs_template 选模板 /opt/sbx/rootfs-{name}.ext4;不存在则回退默认 ROOTFS。
    dest_rootfs = f"{d}/rootfs.ext4"
    src_rootfs  = _cached_rootfs_template(
        _rootfs_template_path(body.get("rootfs_template", ""))
    )
    subprocess.run(["cp", "--reflink=auto", src_rootfs, dest_rootfs], check=True)
    os.chmod(dest_rootfs, 0o644)

    tap, host_ip, guest_ip = _setup_tap(tap_idx, sid)

    try:
        pid, sock, runtime_unit = _start_fc(
            sid,
            dest_rootfs,
            tap,
            cpu,
            mem_mib,
            kernel,
            env,
            guest_ip=guest_ip,
            host_ip=host_ip,
            balloon=body.get("balloon") or (
                _DEFAULT_BALLOON if BALLOON_ENABLED else None
            ),
        )
    except VmmStartRefused:
        _teardown_owned_tap(sid, tap, nothing_launched=True)
        raise
    except Exception:
        _teardown_owned_tap(sid, tap)
        raise

    vm = {
        "state":   "running",
        "pid":     pid,
        "sock":    sock,
        "tap":     tap,
        "tap_idx": tap_idx,
        "ip":      guest_ip,
        "dir":     d,
        "runtime_unit": runtime_unit,
        "vcpus":   cpu,
        "mem_mib": mem_mib,
        "last_exec_ts": time.time(),
    }
    with _LOCK:
        _VMS[sid] = vm
    try:
        _persist_runtime_metadata(sid, vm)
    except Exception:
        with _LOCK:
            if _VMS.get(sid) is vm:
                _VMS.pop(sid, None)
        _stop_vmm_best_effort(sid, vm)
        _teardown_owned_tap(sid, tap, (pid,))
        raise
    return {"state": "running", "ip": guest_ip}


def _managed_sandbox_dir(path: str) -> str | None:
    """Return a normalized direct child of SBX_BASE, or None if unsafe."""
    base = os.path.abspath(SBX_BASE)
    candidate = os.path.abspath(path)
    if os.path.dirname(candidate) != base:
        return None
    return candidate


def _runtime_metadata_path(sid: str) -> str:
    return f"{SBX_BASE}/{_validated_vmm_id(sid)}/runtime.json"


def _persist_runtime_metadata(sid: str, vm: dict) -> None:
    """Persist host-network identity needed after node-agent Pod restart."""
    sandbox_dir = _managed_sandbox_dir(f"{SBX_BASE}/{sid}")
    if not sandbox_dir:
        raise ValueError("unsafe sandbox runtime metadata path")
    os.makedirs(sandbox_dir, exist_ok=True)
    owned_dirs = [
        managed
        for path in vm.get("owned_dirs") or []
        if (managed := _managed_sandbox_dir(str(path)))
    ]
    _write_ownership(
        sid,
        owned_dirs=vm["owned_dirs"] if "owned_dirs" in vm else None,
    )
    payload = {
        "version": 1,
        "state": str(vm.get("state", "")),
        "tap": str(vm.get("tap", "")),
        "tap_idx": int(vm.get("tap_idx", 0) or 0),
        "ip": str(vm.get("ip", "")),
        "runtime_unit": str(vm.get("runtime_unit", "")),
        "owned_dirs": sorted(set(owned_dirs)),
        "vcpus": int(vm.get("vcpus", 0) or 0),
    }
    if vm.get("suspend_pending_stop"):
        # 快照已定稿、等停止确认:node-agent 重启后必须还能认出来(否则重试会再打一次 Diff 覆盖快照)
        payload["suspend_pending_stop"] = str(vm["suspend_pending_stop"])
        payload["suspend_pending_meta"] = list(vm.get("suspend_pending_meta") or ("diff", 0.0))
    target = _runtime_metadata_path(sid)
    temporary = (
        f"{target}.tmp-{os.getpid()}-{threading.get_ident()}"
    )
    try:
        with open(temporary, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    finally:
        try:
            os.remove(temporary)
        except FileNotFoundError:
            pass


def _load_runtime_metadata(sid: str) -> dict:
    try:
        with open(
            _runtime_metadata_path(sid),
            encoding="utf-8",
        ) as stream:
            payload = json.load(stream)
    except (OSError, ValueError, TypeError):
        return {}
    if payload.get("version") != 1:
        return {}
    return payload


# ---- 目录归属账本(Continuum #3 / CWE-73)----
# owned_dirs 决定 resume 时哪些目录 bind 进 jail(并 chown 给该 VM 的 uid)、destroy 时
# rmtree 哪些目录,必须只来自节点自己可信的记录。runtime.json 位于沙盒目录内,
# 该目录会 chown 给 VMM uid(VMM 可改写),旧版本还曾把快照解析出的路径写进去,
# 故归属改存在 {SBX_BASE}/.ownership/(root 0700;"." 开头不是合法沙盒 id,
# 永远不会被 bind 进任何 jail)。该目录随状态 EBS 一起迁移。
_OWNERSHIP_DIR = os.path.join(SBX_BASE, ".ownership")
_OWNERSHIP_VERSION = 2


def _ownership_path(sid: str) -> str:
    return os.path.join(_OWNERSHIP_DIR, f"{_validated_vmm_id(sid)}.json")


def _ownership_dir_trusted() -> bool:
    try:
        st = os.lstat(_OWNERSHIP_DIR)
    except OSError:
        return False
    return (
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == os.geteuid()
        and not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    )


def _valid_owned_dir_list(sid: str, value) -> list[str] | None:
    if not isinstance(value, list):
        return None
    own = _managed_sandbox_dir(f"{SBX_BASE}/{sid}")
    result: list[str] = []
    for path in value:
        managed = _managed_sandbox_dir(path) if isinstance(path, str) else None
        if (not managed or managed != path
                or not _VMM_ID_RE.fullmatch(os.path.basename(managed))):
            return None
        if managed not in result:
            result.append(managed)
    if own not in result:
        return None
    return sorted(result)


def _read_ownership(sid: str) -> dict | None:
    """读取并校验归属账本;不存在/不可信/格式不符一律返回 None。"""
    path = _ownership_path(sid)
    if not os.path.lexists(path):
        return None
    try:
        st = os.lstat(path)
        if (not _ownership_dir_trusted() or not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.geteuid()
                or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            raise ValueError("untrusted ownership record")
        with open(path, encoding="utf-8") as stream:
            payload = json.load(stream)
        if not isinstance(payload, dict) or payload.get("version") != _OWNERSHIP_VERSION:
            raise ValueError("unsupported ownership record")
        if set(payload) != {"version", "owned_dirs"}:
            raise ValueError("unexpected ownership record fields")
        owned_dirs = _valid_owned_dir_list(sid, payload.get("owned_dirs"))
        if owned_dirs is None:
            raise ValueError("invalid ownership record")
    except (OSError, ValueError, TypeError) as exc:
        log_event("error", "ownership_record_rejected", sandbox_id=sid,
                  error_type=type(exc).__name__)
        return None
    return {"owned_dirs": owned_dirs}


def _write_ownership(sid: str, owned_dirs=None) -> None:
    """写归属账本。owned_dirs 为 None 时保留已有值(无记录则只含自身目录)。"""
    own = _managed_sandbox_dir(f"{SBX_BASE}/{_validated_vmm_id(sid)}")
    if not own:
        raise ValueError("unsafe sandbox ownership path")
    existing = _read_ownership(sid) or {}
    if owned_dirs is None:
        owned_dirs = existing.get("owned_dirs") or [own]
    dirs = _valid_owned_dir_list(
        sid,
        sorted({own, *(m for p in owned_dirs
                       if (m := _managed_sandbox_dir(str(p))))}),
    )
    if dirs is None:
        raise ValueError("unsafe sandbox ownership dirs")
    os.makedirs(_OWNERSHIP_DIR, mode=0o700, exist_ok=True)
    os.chmod(_OWNERSHIP_DIR, 0o700)
    target = _ownership_path(sid)
    temporary = f"{target}.tmp-{os.getpid()}-{threading.get_ident()}"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                     | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"version": _OWNERSHIP_VERSION, "owned_dirs": dirs},
                      stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.remove(temporary)
        except FileNotFoundError:
            pass


def _remove_ownership(sid: str) -> None:
    try:
        os.remove(_ownership_path(sid))
    except FileNotFoundError:
        pass


def _verified_legacy_owned_dirs(sid: str, candidates) -> list[str]:
    """旧版(v1 runtime.json)归属记录一律隔离,只保留 sid 自己的目录。

    旧版本会把快照解析出的 vsock 路径/symlink 目标写进 owned_dirs,而节点上没有
    独立、可信的 warm claim 历史可用来证明某个额外目录确实属于 sid(重启后合法的
    warm 槽位同样不在 _VMS、也没有存活 socket)。因此 fail closed:额外目录不 bind、
    不 chown、不 rmtree(宁可泄漏也不误删/越权),记录日志供运维人工核对后迁移
    (见 docs/deploy.md)。
    """
    own = _managed_sandbox_dir(f"{SBX_BASE}/{sid}")
    for path in candidates or []:
        managed = _managed_sandbox_dir(str(path))
        if managed and managed != own:
            log_event("warning", "legacy_owned_dir_quarantined", sandbox_id=sid,
                      owned_dir=os.path.basename(managed))
    return [own] if own else []


def _node_owned_dirs(sid: str) -> list[str]:
    """sid 拥有的目录,只来自节点可信记录,绝不取自快照内容或 VMM 可写文件。

    有账本就用账本;没有(升级前的旧沙盒)则只认 sid 自己的目录,旧记录里的额外
    目录被隔离,并把结果写入账本固化(一次性迁移)。不取 _LOCK,可在任意上下文调用。
    """
    record = _read_ownership(sid)
    if record:
        return list(record["owned_dirs"])
    verified = _verified_legacy_owned_dirs(
        sid, _load_runtime_metadata(sid).get("owned_dirs") or []
    )
    if os.path.isdir(f"{SBX_BASE}/{sid}"):
        try:
            _write_ownership(sid, verified)
        except Exception as exc:
            log_event("error", "ownership_migration_failed", sandbox_id=sid,
                      error_type=type(exc).__name__)
    return verified


def _node_owned_dirs_readonly(sid: str) -> list[str]:
    """同 _node_owned_dirs,但绝不写账本(预检 / 幂等返回在拿锁、过证明之前调用)。"""
    record = _read_ownership(sid)
    if record:
        return list(record["owned_dirs"])
    return _verified_legacy_owned_dirs(
        sid, _load_runtime_metadata(sid).get("owned_dirs") or [])


def _claims_on(sid: str, targets: set[str]) -> dict[str, set[str]]:
    """反向归属(只读):哪些其它沙盒(账本 + _VMS)把 targets 里的目录列为自己的 owned_dir。
    返回 {认领者: 它的 owned_dirs}。账本目录读不了 → 认不出属主 → 409(fail closed)。"""
    claims: dict[str, set[str]] = {}
    try:
        ledger = sorted(os.listdir(_OWNERSHIP_DIR)) if os.path.isdir(_OWNERSHIP_DIR) else []
    except OSError as exc:
        raise VmmStopUnconfirmed(VmmStopUnconfirmed.PUBLIC_MESSAGE) from exc
    for name in ledger:
        other = name[:-5] if name.endswith(".json") else ""
        if not _VMM_ID_RE.fullmatch(other or "-") or other == sid:
            continue
        record = _read_ownership(other)
        if record and targets & set(record["owned_dirs"]):
            claims.setdefault(other, set()).update(record["owned_dirs"])
    with _LOCK:
        for other, vm in _VMS.items():
            dirs = {str(path) for path in vm.get("owned_dirs") or []}
            if other != sid and targets & dirs:
                claims.setdefault(other, set()).update(dirs)
    # 隔离中的认领者:warm resume 在停止未确认时把来源目录记在隔离里(它的 VMM 可能还在用),
    # 此时 _VMS 里没有它的条目、账本也可能还没写 —— 同样算认领。
    with _TAP_ADDR_LOCK:
        for other, dirs in _TAP_QUARANTINE_DIRS.items():
            if other != sid and targets & set(dirs):
                claims.setdefault(other, set()).update(dirs)
    return claims


def _bind_dir_owners(sid: str, dirs) -> tuple[list[str], list[str]]:
    """bind 集合里每个目录的实际运行时属主(只读):目录名本身对应的沙盒,加上账本 /
    _VMS 里把它列为 owned_dir 的其它沙盒(被转移的暖池目录由认领者的 VMM 使用,
    只看目录名认不出来)。返回 (除 sid 外的全部属主, 其中不能由目录名推出的属主)。"""
    managed = [m for m in (_managed_sandbox_dir(str(d)) for d in dirs) if m]
    owners = [os.path.basename(m) for m in managed]
    claimers = list(_claims_on(sid, set(managed)))
    everyone = [o for o in dict.fromkeys([*owners, *claimers]) if o != sid]
    extra = [o for o in claimers if o not in owners]
    return everyone, extra


def _fence_bind_owners(fences: ExitStack, sid: str, dirs_fn) -> tuple[list[str], list[str], list[str]]:
    """先按目录身份(目录名)加锁,再重新扫描实际属主(含刚出现的认领者),反复直到持锁集合
    不再增长;返回 (定下来的目录集合, 全部属主, 目录名推不出的属主),锁挂在 fences 上。
    之后必须原样使用这个目录集合:持锁期间进程内没有别的操作能改变归属。
    属主忙(正在 resume / destroy / suspend)→ 409 sandbox_busy。"""
    held: set[str] = set()
    for _ in range(8):
        dirs = dirs_fn()
        owners, extra = _bind_dir_owners(sid, dirs)
        new = [owner for owner in owners if owner not in held]
        if not new:
            return dirs, owners, extra
        for owner in new:
            if not fences.enter_context(_try_vm_operation_lock(owner)):
                raise SandboxBusy(f"runtime owner {owner} busy")
            held.add(owner)
    raise SandboxBusy("bind set did not settle")


def _resume_bind_set(sid: str, snap_dir: str) -> list[str]:
    """resume 要 bind 进 jail 的目录:本沙盒、快照来源、账本里已有的 owned_dirs(只读)。"""
    d = _managed_sandbox_dir(f"{SBX_BASE}/{sid}")
    result = [d, _managed_sandbox_dir(os.path.dirname(snap_dir))]
    for managed in _node_owned_dirs_readonly(sid):
        if managed and managed not in result and os.path.isdir(managed):
            result.append(managed)
    return [path for path in result if path]


def _reconcile_recovered_entry(sid: str) -> None:
    """重启恢复出来、但当时 helper 没报 active 的条目(deactivating / 状态不明却 socket 还通)
    不可信:用新的 helper 状态核对。明确 active → 转为可信;明确已停 → 去掉陈旧条目,
    让 resume 走正常路径;其它 → 409(不返回陈旧的成功,也不永久卡住)。"""
    with _LOCK:
        entry = _VMS.get(sid)
    if not entry or not entry.get("recovered_unverified"):
        return
    if entry.get("suspend_pending_stop") or entry.get("state") == "suspending":
        # 快照已定稿、只差停止确认:不能丢弃这个条目(重试 suspend 靠它收尾:停止 / 确认 /
        # 删 tap / 解除隔离),也不在这里判定。
        return
    pid = int(entry.get("pid") or 0)
    if VMM_LAUNCH_MODE == "host-systemd":
        try:
            status = _runtime_status(sid, strict=True)
        except Exception:
            status = {}
        live = (status.get("active") is True and status.get("active_state") == "active"
                and type(status.get("pid")) is int and status["pid"] > 0)
    else:
        live = bool(pid) and _pid_alive(pid)
    if live and _wait_sock(str(entry.get("sock", "")), timeout=1.0):
        with _LOCK:
            entry.pop("recovered_unverified", None)
        return
    if _confirm_vmm_stopped(sid, timeout=0, pids=(pid,)):
        with _LOCK:
            if _VMS.get(sid) is entry:
                _VMS.pop(sid, None)
        log_event("warning", "recovered_entry_dropped_vmm_stopped", sandbox_id=sid)
        return
    log_event("error", "vmm_stop_unconfirmed", sandbox_id=sid, action="recovered_entry")
    raise VmmStopUnconfirmed(VmmStopUnconfirmed.PUBLIC_MESSAGE)


def _exec_vsock_path(sid: str, sandbox_dir: str) -> str | None:
    """exec 可用的 vsock UDS。{d}/v.sock 若是 symlink(只可能是旧版本按快照内容
    建的),一律拒绝:其目标无法被可信记录证明属于本沙盒,跟随它可能把命令路由到
    其他租户的 guest。新版本 resume 总是把 vsock 直接绑在 {d}/v.sock。"""
    path = os.path.join(sandbox_dir, "v.sock")
    if os.path.islink(path):
        log_event("warning", "legacy_vsock_link_refused", sandbox_id=sid)
        return None
    return path if os.path.exists(path) else None


def _try_persist_runtime_metadata(sid: str, vm: dict) -> bool:
    try:
        _persist_runtime_metadata(sid, vm)
        return True
    except Exception as exc:
        log_event(
            "error",
            "runtime_metadata_persist_failed",
            sandbox_id=sid,
            error_type=type(exc).__name__,
        )
        return False


def _snapshot_source(sid: str, snap_dir: str) -> tuple[str | None, str | None]:
    """Identify a distinct managed sandbox directory backing a snapshot."""
    source_dir = _managed_sandbox_dir(os.path.dirname(snap_dir))
    sandbox_dir = _managed_sandbox_dir(f"{SBX_BASE}/{sid}")
    if not source_dir or source_dir == sandbox_dir:
        return None, None
    return os.path.basename(source_dir), source_dir


def _register_resumed_vm(sid: str, vm: dict, snap_dir: str) -> None:
    """Atomically transfer a warm snapshot's local ownership to real sid."""
    sandbox_dir = _managed_sandbox_dir(f"{SBX_BASE}/{sid}")
    source_sid, source_dir = _snapshot_source(sid, snap_dir)
    owned_dirs = {
        path for path in (sandbox_dir, source_dir)
        if path is not None
    }
    # After a node-agent restart a suspended warm-claimed sandbox is absent
    # from _VMS; keep the warm source recorded in the ownership ledger too.
    owned_dirs.update(_node_owned_dirs(sid))
    with _LOCK:
        # A warm-claimed sandbox can later suspend into real_id/snap and
        # resume again. That second resume no longer exposes warm_id through
        # snap_dir, so retain the ownership transferred by the first claim.
        previous = _VMS.get(sid) or {}
        for path in previous.get("owned_dirs") or []:
            managed = _managed_sandbox_dir(str(path))
            if managed:
                owned_dirs.add(managed)
        vm["owned_dirs"] = sorted(owned_dirs)
        _VMS[sid] = vm
        if source_sid:
            source = _VMS.get(source_sid)
            if source and source.get("state") == "suspended":
                _VMS.pop(source_sid, None)
    _persist_runtime_metadata(sid, vm)
    if source_sid:
        # 源目录归属已转给 sid;删掉源自己的账本,避免两份记录同时声明它。
        _remove_ownership(source_sid)


def _owned_runtime_dirs(sid: str, vm: dict) -> list[str]:
    """Return only safe per-sandbox directories owned by a runtime."""
    candidates = list(vm.get("owned_dirs") or [])
    candidates.extend((vm.get("dir", ""), f"{SBX_BASE}/{sid}"))
    result: list[str] = []
    for candidate in candidates:
        managed = _managed_sandbox_dir(str(candidate)) if candidate else None
        if managed and managed not in result:
            result.append(managed)
    return result


def _live_runtime_socket(sandbox_dir: str) -> str | None:
    for name in ("api.sock", "api-resume.sock"):
        sock = os.path.join(sandbox_dir, name)
        if os.path.exists(sock) and _wait_sock(sock, timeout=0.2):
            return sock
    return None


def op_destroy(body: dict) -> dict:
    sid = _sandbox_id(body.get("id"))
    with _vm_operation_lock(sid), _vm_lifecycle(sid), ExitStack() as fences:
        # 本沙盒目录及其 owned_dirs 的实际属主(持久化的反向归属,重启后也在)整段加锁。
        _fence_bind_owners(fences, sid, lambda: [
            f"{SBX_BASE}/{sid}", *_node_owned_dirs_readonly(sid)])
        return _op_destroy_locked(sid)


def _op_destroy_locked(sid: str) -> dict:
    with _LOCK:
        vm = _VMS.get(sid)
    sandbox_dir = _managed_sandbox_dir(f"{SBX_BASE}/{sid}")
    if not vm and VMM_LAUNCH_MODE == "host-systemd":
        try:
            runtime = _runtime_status(sid, strict=True)
        except Exception as exc:
            raise VmmStopUnconfirmed(VmmStopUnconfirmed.PUBLIC_MESSAGE) from exc
        # 只有"明确已停"才可以跳过 stop:deactivating / 状态不明 / cgroup 非空都要再发一次 stop。
        if not _status_proves_stopped(runtime):
            metadata = _load_runtime_metadata(sid)
            vm = {
                "state": "running",
                "pid": int(runtime.get("pid", 0) or 0),
                "sock": str(runtime.get("socket", "")),
                "tap": str(metadata.get("tap", "")),
                "tap_idx": int(metadata.get("tap_idx", 0) or 0),
                "ip": str(metadata.get("ip", "")),
                "dir": sandbox_dir or "",
                "runtime_unit": (
                    str(runtime.get("unit", ""))
                    or _runtime_unit_name(sid)
                ),
                "owned_dirs": _node_owned_dirs(sid),
            }
    if not vm and sandbox_dir and _live_runtime_socket(sandbox_dir):
        log_event("error", "destroy_untracked_live_socket", sandbox_id=sid)
        raise VmmStopUnconfirmed(VmmStopUnconfirmed.PUBLIC_MESSAGE)
    if vm:
        try:
            _stop_vmm_best_effort(sid, vm)
        except Exception as exc:
            log_event("error", "vmm_stop_failed", sandbox_id=sid,
                      error_type=type(exc).__name__)
    # 只有确认 VMM 已停,才删 tap、删目录、释放预留;否则保持原样(调用方重试 destroy)。
    known_pids = (int(vm.get("pid") or 0),) if vm else ()
    if not _confirm_vmm_stopped(sid, pids=known_pids):
        log_event("error", "vmm_stop_unconfirmed", sandbox_id=sid)
        raise VmmStopUnconfirmed(VmmStopUnconfirmed.PUBLIC_MESSAGE)
    if vm:
        if not _teardown_owned_tap(sid, vm.get("tap", ""), known_pids):
            raise VmmStopUnconfirmed(VmmStopUnconfirmed.PUBLIC_MESSAGE)
        with _LOCK:
            if _VMS.get(sid) is vm:
                _VMS.pop(sid, None)
        # A warm claim restores from the warm source directory because the
        # Firecracker snapshot embeds paths to its rootfs/vsock/memory files.
        # The real sandbox therefore owns both its runtime directory and that
        # source directory until destroy. Remove both after the VMM is dead.
    cleanup_vm = vm or {
        "dir": sandbox_dir or "",
        "owned_dirs": (
            _recovered_owned_dirs(sandbox_dir)
            if sandbox_dir else []
        ),
    }
    # 暖池 claim 后,warm 来源目录归真实沙盒所有(它的 VMM 正映射着里面的快照/rootfs)。
    # 销毁 warm id 时绝不能删别的沙盒仍拥有的目录。
    with _LOCK:
        others = {
            managed
            for other, entry in _VMS.items() if other != sid
            for path in [entry.get("dir", ""), *(entry.get("owned_dirs") or [])]
            if path and (managed := _managed_sandbox_dir(str(path)))
        }
    with _TAP_ADDR_LOCK:
        others.update(
            d for other, dirs in _TAP_QUARANTINE_DIRS.items() if other != sid for d in dirs
        )
    runtime_dirs = _owned_runtime_dirs(sid, cleanup_vm)
    # 持久化的反向归属:别的沙盒(含重启后不在 _VMS 里的 suspended 认领者)的账本把这些目录
    # 列为它的 —— 不能删。
    for claimer, claimed in _claims_on(sid, set(runtime_dirs)).items():
        others.update(claimed & set(runtime_dirs))
    for owned_dir in runtime_dirs:
        if owned_dir in others:
            log_event("warning", "destroy_skipped_adopted_dir", sandbox_id=sid)
            continue
        shutil.rmtree(owned_dir, ignore_errors=True)
        _clear_base_hash_cache(owned_dir)
    # VM 已停、目录(含 runtime.json / 隔离标记)已删,才释放 tap/子网预留并解除隔离。
    _LAUNCHED_PIDS.pop(sid, None)
    _remove_ownership(sid)
    with _TAP_ADDR_LOCK:
        _TAP_RESERVATIONS.pop(sid, None)
        _TAP_QUARANTINE.discard(sid)
        _TAP_QUARANTINE_DIRS.pop(sid, None)
    return {"deleted": True}


def op_snapshot_base(body: dict) -> dict:
    """
    方案C 预热:在 sandbox 运行期打一次 Full base 快照(不 kill VMM,打完继续跑)。
    目的:spot 疏散时才能走 Diff(只写脏页),而 Diff 的前提是已有 base。
    创建后由控制面异步调用一次;off 关键路径(~16s 无所谓)。
    """
    sid      = _sandbox_id(body.get("id"))
    snap_dir = _owned_snapshot_dir(body, sid)
    with _LOCK:
        vm = _VMS.get(sid)
    if not vm:
        raise KeyError(sid)
    _vmm_writable_dir(sid, snap_dir)
    sock = vm["sock"]
    base_snap = f"{snap_dir}/vm.snapshot.base"
    base_mem  = f"{snap_dir}/vm.mem.base"

    if os.path.exists(base_mem):
        return {"base_exists": True, "skipped": True}

    t0 = time.monotonic()
    _fc(sock, "PATCH", "/vm", {"state": "Paused"})
    try:
        # Full 快照直接写 base 文件(不覆盖后续 Diff 用的 vm.snapshot/vm.mem)
        # timeout=600: base Full 写 2GB;多个 base 并发时共享 EBS 带宽,单个可能耗时数分钟,
        # 必须给足超时,否则 _fc 超时抛异常会跳过下面 finally 的 Resumed → VM 卡在 Paused。
        _fc(sock, "PUT", "/snapshot/create", {
            "snapshot_type": "Full",
            "snapshot_path": base_snap,
            "mem_file_path": base_mem,
        }, timeout=600)
    finally:
        # 打完 base 立即恢复运行(base 是运行期快照,不释放 RAM)
        _fc(sock, "PATCH", "/vm", {"state": "Resumed"})
    dt = time.monotonic() - t0
    # 趁 base 刚写完(大概率仍在页缓存)把哈希算进缓存。否则 Spot 回收时第一次
    # suspend 要把 dense base 从 EBS 冷读一遍,与快照写入争抢实例 EBS 带宽
    # (真机实测读流量 200~630 MiB/s,checkpoint 有效写入只剩 ~450 MiB/s)。
    # 只预热缓存,校验逻辑不变。
    try:
        for name in ("vm.snapshot.base", "vm.mem.base"):
            if name in _FS_INTEGRITY_FILES and _fs_checksummed_mem(snap_dir):
                continue  # 由文件系统块校验担保,不做 sha256
            _snapshot_file_hash(f"{snap_dir}/{name}", name)
    except OSError:
        pass
    return {"base_created": True, "base_snapshot_time_s": round(dt, 3),
            "base_mem_bytes": os.path.getsize(base_mem)}


# ---------- 周期性原地 checkpoint ----------
# 运行中定期把"自上次 base 以来的脏页"落盘并转正为新 base:暂停 → Diff(原地写进 base
# 的 reflink 克隆) → 立即恢复 → 原子替换 base。Firecracker 写 Diff 成功后会重置脏页
# 位图,于是 Spot 回收时 suspend 的 Diff 只剩"最近一个周期内"的脏页。
def op_checkpoint(body: dict) -> dict:
    sid = _sandbox_id(body.get("id"))
    with _LOCK:
        vm = _VMS.get(sid)
    if not vm or vm.get("state") != "running":
        raise RuntimeError(f"sandbox {sid} not running")
    snap_dir = f"{SBX_BASE}/{sid}/snap"
    base_mem = f"{snap_dir}/vm.mem.base"
    base_snap = f"{snap_dir}/vm.snapshot.base"
    if not os.path.exists(base_mem):
        raise RuntimeError(f"sandbox {sid} has no base snapshot")
    ck_mem = f"{snap_dir}/vm.mem.ckpt"
    ck_snap = f"{snap_dir}/vm.snapshot.ckpt"
    for leftover in (ck_mem, ck_snap):
        try:
            os.remove(leftover)
        except FileNotFoundError:
            pass
    t_clone = time.monotonic()
    subprocess.run(["cp", "--reflink=always", base_mem, ck_mem],
                   check=True, capture_output=True)
    if VMM_LAUNCH_MODE == "host-systemd" and VMM_USE_JAILER:
        uid = _runtime_uid(sid)
        os.chown(ck_mem, uid, uid)
    clone_s = time.monotonic() - t_clone
    sock = vm["sock"]
    t_pause = time.monotonic()
    _fc(sock, "PATCH", "/vm", {"state": "Paused"})
    try:
        _fc(sock, "PUT", "/snapshot/create", {
            "snapshot_type": "Diff",
            "snapshot_path": ck_snap,
            "mem_file_path": ck_mem,
        }, timeout=float(body.get("timeout_s", 120)))
    finally:
        _fc(sock, "PATCH", "/vm", {"state": "Resumed"})
    paused_s = time.monotonic() - t_pause
    written = 0
    try:
        # 本轮新写入的块 = 克隆后不再与 base 共享的部分;用分配量差近似(XFS/ZFS 都适用)
        written = max(0, os.stat(ck_mem).st_blocks * 512)
    except OSError:
        pass
    os.replace(ck_mem, base_mem)
    os.replace(ck_snap, base_snap)
    _clear_base_hash_cache(f"{SBX_BASE}/{sid}")
    return {"checkpoint": True, "paused_s": round(paused_s, 3),
            "clone_s": round(clone_s, 3), "allocated_bytes": written}


# ---------- 内存模板(共享 base) ----------
_MEMTPL_DIR = os.path.join(SBX_BASE, ".memtpl")
# 从模板拉起的沙盒,其快照里固化的 rootfs 路径一直是模板源沙盒的目录;
# 记下源 id,之后每次 resume 都要在 jail 内挂同一个别名。
_TEMPLATE_SOURCE_FILE = "template.source"


def _template_alias(sandbox_dir: str) -> list[tuple[str, str]]:
    try:
        with open(os.path.join(sandbox_dir, _TEMPLATE_SOURCE_FILE)) as stream:
            source = stream.read().strip()
    except OSError:
        return []
    if not _VMM_ID_RE.fullmatch(source):
        return []
    return [(sandbox_dir, source)]
_TEMPLATE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")


def _template_dir(name) -> str:
    if not isinstance(name, str) or not _TEMPLATE_NAME_RE.fullmatch(name):
        raise RequestValidationError("bad_template", "template")
    return os.path.join(_MEMTPL_DIR, name)


def op_template_publish(body: dict) -> dict:
    """把一个运行中的沙盒发布成内存模板:同一时刻的完整内存 + VM 状态 + rootfs。"""
    sid = _sandbox_id(body.get("id"))
    tdir = _template_dir(body.get("template"))
    with _LOCK:
        vm = _VMS.get(sid)
    if not vm or vm.get("state") != "running":
        raise RuntimeError(f"sandbox {sid} not running")
    d = f"{SBX_BASE}/{sid}"
    stage = f"{d}/snap"
    _vmm_writable_dir(sid, stage)
    t_mem, t_snap = f"{stage}/tpl.mem", f"{stage}/tpl.snapshot"
    sock = vm["sock"]
    t0 = time.monotonic()
    _fc(sock, "PATCH", "/vm", {"state": "Paused"})
    try:
        _fc(sock, "PUT", "/snapshot/create", {
            "snapshot_type": "Full", "snapshot_path": t_snap, "mem_file_path": t_mem,
        }, timeout=600)
        # rootfs 必须与内存同一时刻:VM 暂停期间复制
        os.makedirs(tdir, exist_ok=True)
        subprocess.run(["cp", "--reflink=auto", f"{d}/rootfs.ext4", f"{tdir}/rootfs.ext4.tmp"],
                       check=True, capture_output=True)
    finally:
        _fc(sock, "PATCH", "/vm", {"state": "Resumed"})
    publish_s = time.monotonic() - t0
    os.replace(f"{tdir}/rootfs.ext4.tmp", f"{tdir}/rootfs.ext4")
    os.replace(t_snap, f"{tdir}/vm.snapshot")
    os.replace(t_mem, f"{tdir}/vm.mem")
    for f in ("vm.mem", "vm.snapshot", "rootfs.ext4"):
        os.chmod(f"{tdir}/{f}", 0o444)
    digest = _sha256_file(f"{tdir}/vm.mem")
    st = os.stat(f"{tdir}/vm.mem")
    with _BASE_HASH_CACHE_LOCK:
        _TEMPLATE_DIGESTS[(st.st_dev, st.st_ino)] = (st.st_size, st.st_mtime_ns, digest)
    meta = {"source_id": sid, "mem_bytes": st.st_size, "sha256": digest,
            "vcpus": int(vm.get("vcpus", 0) or 0), "published_at": _now_iso()}
    with open(f"{tdir}/template.json", "w") as stream:
        json.dump(meta, stream)
    return {"template": os.path.basename(tdir), "publish_s": round(publish_s, 3), **meta}


def op_create_from_template(body: dict) -> dict:
    """从内存模板拉起新沙盒:vm.mem.base 硬链接到模板(同一 inode,宿主页缓存共享,
    不再为每个沙盒写 Full base),rootfs 从模板 reflink,网卡/vsock 在 load 时覆盖。"""
    sid = _sandbox_id(body.get("id"))
    with _vm_operation_lock(sid), _vm_lifecycle(sid):
        return _op_create_from_template_locked(sid, body)


def _op_create_from_template_locked(sid: str, body: dict) -> dict:
    tdir = _template_dir(body.get("template"))
    tap_idx = _int_in_range(body.get("tap_idx"), 0, MAX_TAP_IDX, "tap_idx")
    with open(f"{tdir}/template.json") as stream:
        meta = json.load(stream)
    source_id = _sandbox_id(meta["source_id"], "template.source_id")
    if source_id == sid:
        raise RequestValidationError("template_source_reuse", "id")
    with _LOCK:
        if sid in _VMS:
            raise RuntimeError(f"sandbox {sid} already exists")
    return _with_vcpu_reservation(
        sid, int(meta.get("vcpus") or 1),
        lambda: _create_from_template_reserved(sid, tdir, tap_idx, meta, source_id),
    )


def _create_from_template_reserved(sid: str, tdir: str, tap_idx: int,
                                   meta: dict, source_id: str) -> dict:
    with ExitStack() as fences:
        _refuse_adopted_dir(fences, sid)
        return _create_from_template_reserved_fenced(sid, tdir, tap_idx, meta, source_id)


def _create_from_template_reserved_fenced(sid: str, tdir: str, tap_idx: int,
                                          meta: dict, source_id: str) -> dict:
    # 先预留 tap/子网,再写任何文件;失败时回滚预留并删掉本请求创建的产物
    # (否则残留的 vm.mem.base 硬链接会让同 id 换新 tap_idx 的重试在 os.link 上失败)。
    d = f"{SBX_BASE}/{sid}"
    _no_symlink(d, "id")
    # 目标产物已存在(如重启后同 id 的 suspended 沙盒)→ 直接拒绝,绝不进入清理逻辑,
    # 否则回滚会把别人的快照当成本次产物删掉。
    targets = [f"{d}/snap/vm.mem.base", f"{d}/snap/vm.snapshot.base",
               f"{d}/snap/vm.snapshot.tpl", f"{d}/rootfs.ext4", f"{d}/{_TEMPLATE_SOURCE_FILE}"]
    if any(os.path.lexists(path) for path in targets):
        raise RuntimeError(f"sandbox {sid} already has local state")
    _preflight_runtimes_stopped(sid, "create_from_template")
    rollback_tap = _reserve_tap(sid, tap_idx)
    created: list[str] = []
    dir_preexisted = os.path.isdir(d)
    try:
        return _create_from_template_with_tap(sid, tdir, tap_idx, meta, source_id, created)
    except BaseException as exc:
        with _LOCK:
            registered = sid in _VMS
        # 启动前被拒绝(什么都没启动)→ 干净释放、删本次产物;
        # VMM 未确认停止 → 隔离:预留保留、产物原样保留(VMM 可能仍映射着 vm.mem.base 等文件)。
        refused = isinstance(exc, VmmStartRefused)
        if refused:
            rollback_tap()
        if not registered and (refused or _release_or_quarantine(sid, rollback_tap)):
            if dir_preexisted:
                for path in reversed(created):
                    try:
                        os.remove(path)
                    except FileNotFoundError:
                        pass
            else:
                shutil.rmtree(d, ignore_errors=True)
        raise


def _create_from_template_with_tap(sid: str, tdir: str, tap_idx: int, meta: dict,
                                   source_id: str, created: list[str]) -> dict:
    st = os.stat(f"{tdir}/vm.mem")
    with _BASE_HASH_CACHE_LOCK:
        if (st.st_dev, st.st_ino) not in _TEMPLATE_DIGESTS:
            _TEMPLATE_DIGESTS[(st.st_dev, st.st_ino)] = (
                st.st_size, st.st_mtime_ns, meta["sha256"])
    t0 = time.monotonic()
    d = f"{SBX_BASE}/{sid}"
    snap_dir = f"{d}/snap"
    os.makedirs(snap_dir, exist_ok=True)
    # 每个产物落盘成功后才记入 created(回滚只删本请求确实写出的文件)。
    # 中途失败的 cp/copyfile 可能留下半截文件:目标在调用方已确认原本不存在,一并记入。
    os.link(f"{tdir}/vm.mem", f"{snap_dir}/vm.mem.base")
    created.append(f"{snap_dir}/vm.mem.base")
    for dst, write in (
        (f"{snap_dir}/vm.snapshot.base",
         lambda p: shutil.copyfile(f"{tdir}/vm.snapshot", p)),
        (f"{snap_dir}/vm.snapshot.tpl",
         lambda p: shutil.copyfile(f"{tdir}/vm.snapshot", p)),
        (f"{d}/rootfs.ext4",
         lambda p: subprocess.run(["cp", "--reflink=auto", f"{tdir}/rootfs.ext4", p],
                                  check=True, capture_output=True)),
    ):
        try:
            write(dst)
        finally:
            if os.path.lexists(dst):
                created.append(dst)
    os.chmod(f"{d}/rootfs.ext4", 0o644)
    with open(f"{d}/{_TEMPLATE_SOURCE_FILE}", "x") as stream:
        created.append(f"{d}/{_TEMPLATE_SOURCE_FILE}")
        stream.write(source_id)
    tap, host_ip, guest_ip = _setup_tap(tap_idx, sid)
    mem_mib = max(1, st.st_size // (1024 * 1024))
    pid, runtime_unit = 0, ""
    try:
        pid, sock, runtime_unit = _launch_vmm(
            sid, "api-resume.sock", mem_mib, bind_dirs=[d], log_name="vm-resume.log",
            bind_aliases=[(d, source_id)])
        if not _wait_sock(sock):
            _stop_vmm_best_effort(sid, {"pid": pid, "runtime_unit": runtime_unit})
            raise RuntimeError("firecracker resume socket 未就绪")
        _prepin_vmm(sid, pid, int(meta.get("vcpus") or 1))
        t_load = time.monotonic()
        _fc(sock, "PUT", "/snapshot/load", {
            "snapshot_path": f"{snap_dir}/vm.snapshot.tpl",
            "mem_backend": {"backend_path": f"{snap_dir}/vm.mem.base", "backend_type": "File"},
            "track_dirty_pages": True,
            "resume_vm": True,
            "network_overrides": [{"iface_id": "eth0", "host_dev_name": tap}],
            "vsock_override": {"uds_path": f"{d}/v.sock"},
        })
        load_s = time.monotonic() - t_load
        pinned = _pin_vcpu_threads(sid, pid)
    except VmmStartRefused:
        _teardown_owned_tap(sid, tap, nothing_launched=True)
        raise
    except Exception:
        if pid:
            _stop_vmm_best_effort(sid, {"pid": pid, "runtime_unit": runtime_unit})
        _teardown_owned_tap(sid, tap, (pid,))
        raise
    vm = {"state": "running", "pid": pid, "sock": sock, "tap": tap, "tap_idx": tap_idx,
          "ip": guest_ip, "dir": d, "runtime_unit": runtime_unit, "template": meta.get("source_id"),
          "vcpus": len(pinned) or int(meta.get("vcpus") or 1)}
    try:
        _persist_runtime_metadata(sid, vm)
    except Exception:
        _stop_vmm_best_effort(sid, vm)
        _teardown_owned_tap(sid, tap, (pid,))
        raise
    with _LOCK:
        _VMS[sid] = vm
    # guest 内的 IP/网关仍是模板源的,经 vsock 改成本沙盒 tap 的 /30
    net_ok = False
    for _ in range(10):
        try:
            r = _vsock_exec(f"{d}/v.sock",
                            f"ip addr flush dev eth0; ip addr add {guest_ip}/30 dev eth0; "
                            f"ip route replace default via {host_ip}; echo NET_OK", timeout=8,
                            max_reply_bytes=_PROBE_REPLY_BYTES)
            if "NET_OK" in (r.get("stdout") or ""):
                net_ok = True
                break
        except Exception:
            time.sleep(0.3)
    return {"state": "running", "ip": guest_ip, "from_template": os.path.basename(tdir),
            "create_s": round(time.monotonic() - t0, 3), "load_s": round(load_s, 3),
            "guest_net_reconfigured": net_ok}


def op_suspend(body: dict, *, reclaim_checkpoint: bool = False) -> dict:
    """reclaim_checkpoint 只由内部 Spot 回收 checkpoint(_checkpoint_one)以关键字传入,
    HTTP 请求体无法设置它。"""
    sid       = _sandbox_id(body.get("id"))
    snap_dir  = _owned_snapshot_dir(body, sid)
    s3_prefix = _s3_prefix_for(sid, body.get("s3_prefix", ""))

    with _LOCK:
        vm = _VMS.get(sid)
    if not vm:
        raise KeyError(sid)

    # 预检(每次现查):helper 不支持 strict-stop 时,pause / 打快照之后也停不掉 VMM(stop-strict
    # 会被拒绝),只会把 guest 留在暂停态再返回 409。在任何改动(含建目录 / chown)之前就拒绝;
    # "只差停止"的重试不受影响。唯一例外是内部 Spot 回收 checkpoint(协调方决定):节点即将消失,
    # 让持久快照照常落到 EBS 供人工恢复;stop-strict 仍是最终门槛,停止未确认的处理
    # (409、保留文件、suspending、疏散记 checkpoint_failed)不变。普通 /vm/suspend 始终预检。
    if (vm.get("suspend_pending_stop") != snap_dir and vm.get("runtime_unit")
            and not reclaim_checkpoint
            and not _host_strict_stop_available()):
        log_event("error", "suspend_helper_lacks_strict_stop", sandbox_id=sid)
        raise VmmStopUnconfirmed(VmmStopUnconfirmed.PUBLIC_MESSAGE)

    _vmm_writable_dir(sid, snap_dir)
    sock = vm["sock"]

    # 方案 B：JuiceFS 模式下，暂停前先 flush 脏页到 S3
    # writeback 缓存里的脏页只有 flush 后才安全。
    # 通过 SSH/exec 在 guest 内执行 sync；失败不阻断（尽力而为）
    # TCP 经 guest_relay 绑定到本沙盒自己的 tap(见 _guest_ssh_argv);确定不了 tap 就不 SSH。
    ssh_argv = (
        _guest_ssh_argv(vm, "sync; juicefs sync --help >/dev/null 2>&1 && sync || sync", 3)
        if JUICEFS_ENABLED else None
    )
    if ssh_argv:
        try:
            subprocess.run(ssh_argv, timeout=10, capture_output=True)
        except Exception:
            pass  # flush 失败不阻断 suspend，但可能丢最近几秒写入

    def _take_snapshot() -> tuple[str, float]:
        # 暂停
        _fc(sock, "PATCH", "/vm", {"state": "Paused"})

        # 快照策略(方案C + Diff):
        #   已有 base(op_snapshot_base 预热打过) → Diff 快照(只写脏页,~百MB,秒级)
        #   无 base(未预热/预热失败) → Full 快照(写全量内存)并留一份作 base,后续可 Diff
        # 快照落 snap_dir(位于持久状态 EBS),spot 终止后卷幸存,无需传 S3。
        # 注:同事曾因"resume 后脏页位图重置 → 再 suspend 时 diff 退化成 full"放弃 Diff 改纯 Full;
        #    本方案 P0(op_resume 里 load 设 track_dirty_pages + merged 转正 base)已解决该问题,
        #    多代接力已实测 PASS,故保留 Diff。
        base_snap  = f"{snap_dir}/vm.snapshot.base"
        base_mem   = f"{snap_dir}/vm.mem.base"
        diff_snap  = f"{snap_dir}/vm.snapshot"
        diff_mem   = f"{snap_dir}/vm.mem"
        has_base   = os.path.exists(base_mem)

        # 正常 suspend 留足 600s；Spot 疏散会传入剩余 deadline，确保阻塞中的
        # Firecracker API 调用不会越过 120s 终止窗口。
        snapshot_budget_s = max(
            0.1, min(600.0, float(body.get("snapshot_timeout_s", 600)))
        )
        snapshot_started = time.monotonic()

        def remaining_snapshot_timeout() -> float:
            remaining = snapshot_budget_s - (
                time.monotonic() - snapshot_started
            )
            if remaining <= 0:
                raise TimeoutError("snapshot deadline exhausted")
            return max(0.1, remaining)

        t0 = time.monotonic()
        snap_type = "diff"
        try:
            if not has_base:
                # 无 base:Full 快照,同时保留一份作 base(供本 sandbox 后续 Diff)。
                # 状态盘使用 reflink-enabled XFS，避免物理复制整份内存文件再次消耗
                # EBS 吞吐和 120s 预算。
                snap_type = "full"
                _fc(sock, "PUT", "/snapshot/create", {
                    "snapshot_type": "Full",
                    "snapshot_path": diff_snap,
                    "mem_file_path": diff_mem,
                }, timeout=remaining_snapshot_timeout())
                subprocess.run(
                    ["cp", "--reflink=auto", diff_snap, base_snap],
                    check=True,
                )
                subprocess.run(
                    ["cp", "--reflink=auto", diff_mem, base_mem],
                    check=True,
                )
            else:
                # 有 base:Diff 快照(只写自 base 以来的脏页)
                marker = f"{snap_dir}/{_INPLACE_MARKER}"
                inplace = False
                if _diff_mode(snap_dir) == "inplace":
                    staged = f"{diff_mem}.clone"
                    clone = subprocess.run(
                        ["cp", "--reflink=always", base_mem, staged],
                        capture_output=True, text=True,
                    )
                    if clone.returncode == 0:
                        if VMM_LAUNCH_MODE == "host-systemd" and VMM_USE_JAILER:
                            uid = _runtime_uid(sid)
                            os.chown(staged, uid, uid)
                        os.replace(staged, diff_mem)
                        with open(marker, "w") as stream:
                            stream.write("full\n")
                        inplace = True
                        snap_type = "diff-inplace"
                    else:
                        try:
                            os.remove(staged)
                        except FileNotFoundError:
                            pass
                if not inplace:
                    try:
                        os.remove(marker)
                    except FileNotFoundError:
                        pass
                try:
                    _fc(sock, "PUT", "/snapshot/create", {
                        "snapshot_type": "Diff",
                        "snapshot_path": diff_snap,
                        "mem_file_path": diff_mem,
                    }, timeout=remaining_snapshot_timeout())
                except Exception:
                    # Diff 失败(如未开 track_dirty_pages)→ 降级 Full，但必须
                    # 继续复用原始硬截止时间，不能重新获得一整份 timeout。
                    snap_type = "full-fallback"
                    _fc(sock, "PUT", "/snapshot/create", {
                        "snapshot_type": "Full",
                        "snapshot_path": diff_snap,
                        "mem_file_path": diff_mem,
                    }, timeout=remaining_snapshot_timeout())

            # suspend 只有在完整性清单落盘并立即回读通过后才算成功。
            _write_snapshot_manifest(snap_dir)
            _record_snapshot_verification(snap_dir)
        except Exception:
            try:
                _fc(sock, "PATCH", "/vm", {"state": "Resumed"})
            except Exception:
                pass
            with _LOCK:
                vm["state"] = "running"
            _try_persist_runtime_metadata(sid, vm)
            raise
        dt = time.monotonic() - t0
        return snap_type, dt

    # 快照已完整落盘、只差"停 VMM 并确认"(上一次 suspend 在确认处失败):重试只做停止 / 确认 /
    # 删 tap,不再 pause / 重新打快照(VMM 此时可能已经退出,socket 已死)。
    if vm.get("suspend_pending_stop") == snap_dir:
        snap_type, dt = vm.get("suspend_pending_meta", ("diff", 0.0))
    else:
        snap_type, dt = _take_snapshot()
        vm["suspend_pending_stop"] = snap_dir
        vm["suspend_pending_meta"] = (snap_type, dt)
        # 快照已定稿、guest 已暂停:在确认停掉之前沙盒处于 "suspending" —— checkpoint /
        # snapshot_base / 模板发布 / exec 都要求 running,一律拒绝,不会有人恢复 guest 后改动
        # base / rootfs(否则重试里"只停不重打快照"会让旧快照与新数据错配)。
        with _LOCK:
            vm["state"] = "suspending"
        _persist_runtime_metadata(sid, vm)   # 先落盘再停 VMM:重启后仍知道快照已完整

    # 方案C:快照写在持久状态 EBS 上(snap_dir),spot 终止后卷幸存,
    # 故【不传 S3】——删掉最慢的 S3 传输,是 120s 窗口内跑满 50 个的关键。
    # snapshot/create 同步完成即已落 EBS,数据已持久 → 可安全 kill VMM。
    # Stop the host-owned service (or legacy child process) after the durable
    # snapshot is complete, releasing guest RAM without tying lifecycle to the
    # node-agent Pod.
    _stop_vmm_best_effort(sid, vm)
    time.sleep(0.2)  # nosemgrep: arbitrary-sleep -- 等 VMM 退出释放 vm.mem 文件句柄后再读大小

    # diff.mem 是稀疏文件:apparent 是全量大小,真实占盘用 st_blocks*512
    st = os.stat(f"{snap_dir}/vm.mem")
    mem_apparent = st.st_size
    mem_actual   = st.st_blocks * 512

    # kill VMM 后释放 tap 设备,防止泄漏堆积(否则 tap 会一直残留在节点上,
    # tap_idx 复用时与残留设备冲突)。resume 侧 _setup_tap 也会幂等重建,双保险。
    tap_name = vm.get("tap") or f"fctap{vm.get('tap_idx', '')}"
    # 不管有没有 tap 名,都必须先通过严格停止确认才能把沙盒标成 suspended
    if not _confirm_vmm_stopped(sid, pids=(int(vm.get("pid") or 0),)):
        _quarantine_tap(sid)
        raise VmmStopUnconfirmed(VmmStopUnconfirmed.PUBLIC_MESSAGE)
    if tap_name and tap_name != "fctap":
        if not _teardown_owned_tap(sid, tap_name, (int(vm.get("pid") or 0),)):
            # VMM 没确认停掉:不删 tap、不把沙盒标成 suspended(它可能还在跑),交给调用方重试 suspend
            raise VmmStopUnconfirmed(VmmStopUnconfirmed.PUBLIC_MESSAGE)
    _LAUNCHED_PIDS.pop(sid, None)   # 已确认停止:旧 pid 不再有意义(防 pid 复用)
    vm.pop("suspend_pending_stop", None)
    vm.pop("suspend_pending_meta", None)

    with _LOCK:
        vm["state"] = "suspended"
        vm["pid"]   = None
    _try_persist_runtime_metadata(sid, vm)

    # 快照默认上传 S3 作权威副本(控制面 SNAPSHOT_TO_S3 开关决定是否传 upload_s3)。
    # 上传整份 snap_dir(base + diff + manifest),跨机 resume 时 node-agent 从此前缀
    # 拉回并合并再 load。关开关时 s3_prefix 为空 → 只保留在持久状态 EBS(卷幸存靠 attach)。
    snapshot_s3  = ""
    s3_upload_dt = 0.0
    if s3_prefix and body.get("upload_s3", False):
        _t = time.monotonic()
        _s3_upload_sync(snap_dir, s3_prefix)
        s3_upload_dt = round(time.monotonic() - _t, 3)
        snapshot_s3  = s3_prefix

    return {
        "snapshot_type": snap_type,
        "snapshot_create_time_s": round(dt, 3),
        "mem_file_bytes": mem_apparent,
        "mem_actual_bytes": mem_actual,
        # 回填给控制面:已上传则为 S3 前缀(持久到 record.snapshot_s3),否则空串。
        "snapshot_s3": snapshot_s3,
        "s3_upload_time_s": s3_upload_dt,
    }


def _merge_diff_into_base(base_mem: str, diff_mem: str, merged: str) -> None:
    """
    把 Diff 快照的脏页叠加到 base.mem,产出完整内存镜像供 snapshot/load。
    diff_mem 是稀疏文件:只有"写过的区段"是真实数据,其余是空洞(hole)。
    用 SEEK_DATA/SEEK_HOLE 精确找出 diff 的数据区段,逐段覆盖到 base 副本上。
    (不能用"非零块"判断——脏页可能合法为全零,漏写会导致内存不一致。)
    """
    # 1) 先把 base 复制成 merged(reflink 秒级,不占额外空间)
    subprocess.run(["cp", "--reflink=auto", base_mem, merged], check=True)
    # 2) 用 SEEK_DATA/SEEK_HOLE 遍历 diff 的数据区段,覆盖到 merged
    size = os.path.getsize(diff_mem)
    with open(diff_mem, "rb") as fd, open(merged, "r+b") as fm:
        off = 0
        while off < size:
            try:
                data_start = os.lseek(fd.fileno(), off, os.SEEK_DATA)
            except OSError:
                break  # 后面全是空洞,没有更多数据
            try:
                data_end = os.lseek(fd.fileno(), data_start, os.SEEK_HOLE)
            except OSError:
                data_end = size
            fd.seek(data_start)
            fm.seek(data_start)
            remaining = data_end - data_start
            CHUNK = 8 * 1024 * 1024
            while remaining > 0:
                buf = fd.read(min(CHUNK, remaining))
                if not buf:
                    break
                fm.write(buf)
                remaining -= len(buf)
            off = data_end
        fm.flush()
        os.fsync(fm.fileno())


def _existing_resume_result(sid: str, snap_dir: str = "") -> dict | None:
    # Reconciliation may retry after a successful response was lost. Do not
    # start a second Firecracker process or rebuild tap/rootfs. A normal
    # suspend intentionally retains a lightweight _VMS entry with pid=None;
    # that exact suspended state is the valid input to snapshot restore.
    # 只读:不改归属、不弹出来源条目、不写盘。快照来源若不在本条目已记录的 owned_dirs 里,
    # 说明这不是"同一次 resume 的重试"(第一次成功时 _register_resumed_vm 已记下来源)→ 拒绝。
    _reconcile_recovered_entry(sid)
    result: dict | None = None
    with _LOCK:
        existing = _VMS.get(sid)
        if existing and existing.get("state") == "running":
            _, source_dir = _snapshot_source(sid, snap_dir)
            if source_dir and source_dir not in (existing.get("owned_dirs") or []):
                raise RuntimeError(
                    f"sandbox {sid} is already running from a different snapshot source")
            result = {
                "state": "running",
                "ip": existing.get("ip", ""),
                "already_exists": True,
                "restore_time_s": 0,
                "merge_time_s": 0,
                "restore_mode": "existing",
                "net_fix_ok": True,
                "juicefs_mode": JUICEFS_ENABLED,
            }
        elif existing and existing.get("state") != "suspended":
            raise RuntimeError(
                f"sandbox {sid} already exists in state "
                f"{existing.get('state', 'unknown')}"
            )
    return result


def op_resume(body: dict) -> dict:
    sid = _sandbox_id(body.get("id"))
    # 停止证明、恢复文件准备、helper start / stop 全程持有本 ID 的锁(可重入)。
    with _vm_operation_lock(sid), _vm_lifecycle(sid):
        return _with_vcpu_reservation(sid, _resume_vcpu_hint(sid, body),
                                      lambda: _op_resume_impl(body))


def _resume_vcpu_hint(sid: str, body: dict) -> int:
    """resume 的 vCPU 数提示:请求里的 cpu > 本沙盒元数据 > 1。实际数以线程为准。"""
    try:
        if body.get("cpu") not in (None, ""):
            return _int_in_range(body.get("cpu"), 1, MAX_VCPU, "cpu")
    except RequestValidationError:
        pass
    return int(_load_runtime_metadata(sid).get("vcpus") or 1)


def _with_vcpu_reservation(sid: str, vcpus: int, operation):
    """先做 vCPU 准入(满则 409),操作失败且 VM 没在运行时释放预留。"""
    _reserve_vcpus(sid, vcpus)
    try:
        return operation()
    except Exception:
        with _LOCK:
            running = (_VMS.get(sid) or {}).get("state") == "running"
        if not running:
            _release_vcpus(sid)
        raise


def _op_resume_impl(body: dict) -> dict:
    sid        = _sandbox_id(body.get("id"))
    # 快照来源 id(snap_owner)可与 sid 不同(暖池 claim:warm_id → real_id),
    # 但 snapshot_local_path / rootfs_path / s3_prefix 三者必须指向同一个来源沙盒,
    # 且都严格落在服务端路径约定内(见"请求参数校验")。
    snap_dir, snap_owner = _sandbox_path(body.get("snapshot_local_path"), "snap",
                                         "snapshot_local_path")
    rootfs, rootfs_owner = _sandbox_path(body.get("rootfs_path"), "rootfs.ext4",
                                         "rootfs_path")
    if rootfs_owner != snap_owner:
        raise RequestValidationError("path_owner_mismatch", "rootfs_path")
    tap_idx    = _int_in_range(body.get("tap_idx"), 0, MAX_TAP_IDX, "tap_idx")
    s3_prefix  = _s3_prefix_for(snap_owner, body.get("s3_prefix", ""))
    _no_symlink(f"{SBX_BASE}/{sid}", "id")

    if existing_result := _existing_resume_result(sid, snap_dir):
        return existing_result
    # 预留 tap/子网(冲突尽早 409,合并内存/起 VMM 之前)。暖池 claim 时同一把锁内确认来源
    # 未在运行并把来源的预留转给 sid;resume 失败则回滚(预留还给来源)。
    source_sid, _ = _snapshot_source(sid, snap_dir)
    # bind 集合 = 本沙盒目录 + 快照来源 + 账本里的 owned_dirs(只读)。先按目录身份加锁,再重扫
    # 实际属主(含被转移暖池目录的认领者)并补锁,直到稳定;属主若正在 resume / destroy /
    # suspend,立即 409 sandbox_busy,而不是与它并发地接管同一个快照、目录和 tap。
    with ExitStack() as fences:
        bind_set, owners, extra_owners = _fence_bind_owners(
            fences, sid, lambda: _resume_bind_set(sid, snap_dir))
        # 重启恢复出来但未核实的条目(目标和所有属主,含暖池来源):用新状态核对 ——
        # 明确已停的陈旧条目丢掉(否则会卡在 _reserve_tap),待定 suspend 的条目保留。
        for owner in dict.fromkeys([sid, *owners]):
            _reconcile_recovered_entry(owner)
        bind_set, owners, extra_owners = _fence_bind_owners(
            fences, sid, lambda: _resume_bind_set(sid, snap_dir))
        # 写任何恢复文件 / v.sock、预留或转移 TAP、把目录 bind 进 jail(chown)之前:
        # 本沙盒和 bind 集合的全部属主都必须明确已停。
        # 在预留之前失败 = 纯 409,不隔离、不动快照,停稳后同 ID 重试即可。
        _preflight_runtimes_stopped(sid, "resume", owners)
        rollback_tap = _reserve_tap(sid, tap_idx, source_sid)
        try:
            return _resume_with_tap(sid, body, snap_dir, rootfs, tap_idx, s3_prefix,
                                    bind_owners=extra_owners, bind_set=bind_set)
        except VmmStartRefused:
            rollback_tap()      # 启动前就被拒绝:什么都没启动,干净释放,不隔离
            raise
        except BaseException:
            with _LOCK:
                running = (_VMS.get(sid) or {}).get("state") == "running"
            if not running:
                _release_or_quarantine(
                    sid, rollback_tap,
                    (f"{SBX_BASE}/{source_sid}",) if source_sid else ())
            raise


def _resume_with_tap(sid: str, body: dict, snap_dir: str, rootfs: str,
                     tap_idx: int, s3_prefix: str, bind_owners=(), bind_set=None) -> dict:

    # 兜底:若本地无快照文件且传了 s3_prefix,从 S3 拉回。
    # 注:方案C 从不往 S3 上传快照(见 op_suspend 的 upload_s3 分支),控制面传下来的
    # s3_prefix 恒为空 → 这段兜底当前【不会触发】,为未来可选的 S3 归档预留。
    # 现实的跨机恢复靠持久状态 EBS 卷幸存 + attach 到新节点(卷已 attach 则本地就有快照)。
    restore_mode = "local"
    if not os.path.exists(f"{snap_dir}/vm.snapshot") and s3_prefix:
        _s3_download(s3_prefix, snap_dir)
        restore_mode = "s3"

    # 在合并内存和启动新 Firecracker 进程前校验，损坏快照不会进入 guest。
    _record_snapshot_verification(snap_dir)

    d = f"{SBX_BASE}/{sid}"
    os.makedirs(d, exist_ok=True)

    # 快照来源目录:暖池 claim 时 snap_dir=SBX_BASE/{warm_id}/snap,其父目录
    # (warm_id 目录)含快照引用的 rootfs/内存文件,需 bind 进 jail。
    # vsock 一律用 vsock_override 绑到 {d}/v.sock(与 op_create_from_template 一致),
    # 不再从 vm.snapshot 字节里解析 UDS 路径:快照内容不可信(guest 可控寄存器字节/
    # 存储篡改),解析出的路径可能属于同节点其他沙盒(CWE-73)。
    src_dir = os.path.dirname(snap_dir)
    vsock_path = f"{d}/v.sock"

    # rootfs 准备:方案C 下 rootfs 就在状态 EBS 的 {sid}/rootfs.ext4(随卷迁移,含装的软件)。
    # 回退:本地已有→直接用;快照目录里有→复制;都没有→基础镜像 CoW。
    if not os.path.exists(rootfs):
        snap_rootfs = f"{snap_dir}/rootfs.ext4"
        if os.path.exists(snap_rootfs):
            shutil.copy2(snap_rootfs, rootfs)
        else:
            # 最后兜底:按模板 CoW(与 create 一致,未知模板回退默认)
            src = _rootfs_template_path(body.get("rootfs_template", ""))
            subprocess.run(["cp", "--reflink=auto", src, rootfs], check=True)

    # 内存镜像准备:若本次是 Diff 快照(存在 base.mem),需先把 diff 脏页合并到 base。
    #   Diff 快照的 vm.mem 只含脏页,不能独立 load(实测:仅 diff.mem load 失败/内存不全)。
    base_mem = f"{snap_dir}/vm.mem.base"
    diff_mem = f"{snap_dir}/vm.mem"
    mem_backend_path = diff_mem
    merge_time = 0.0
    inplace_image = os.path.exists(f"{snap_dir}/{_INPLACE_MARKER}")
    if inplace_image:
        # inplace:vm.mem 已是完整内存镜像(base 克隆 + 原地 Diff),直接 load。
        pass
    elif os.path.exists(base_mem) and os.path.exists(diff_mem):
        # ⚠️ 正确性:只要存在 base,就【必须】把 vm.mem 合并到 base 上再 load,不能直接 load vm.mem。
        #   原因:Diff 的 mem 是稀疏文件,自 base 以来【未改动的干净页是空洞(读为0)】。
        #   直接 load diff → 干净页变成 0 → 内存损坏。即使 diff 看起来"很满"(满载),
        #   仍可能有少量干净页是空洞,直接 load 会静默损坏这些页。
        #   合并语义:base 副本 + diff 的非空洞页覆盖 = 完整内存。对 Full 的 vm.mem 合并也安全
        #   (Full 无空洞,覆盖=全量拷贝)。故【无条件合并】,不再用稀疏比例启发式判断。
        merged = f"{snap_dir}/vm.mem.merged"
        tm = time.monotonic()
        _merge_diff_into_base(base_mem, diff_mem, merged)
        merge_time = time.monotonic() - tm
        mem_backend_path = merged

    # resume 前清理旧 vsock socket(快照含 vsock 设备,残留的 v.sock 会导致
    # "Address in use" → snapshot load 失败)。这是 Firecracker 快照恢复已知坑。
    # 只清理本沙盒自己的 v.sock(旧版本可能留下指向 warm 源的 symlink,一并删);
    # _op_resume_impl 已在持锁下确认旧 VMM 明确已停,_launch_vmm 启动前还会再确认一次。
    try:
        os.remove(vsock_path)
    except FileNotFoundError:
        pass

    # 精确使用已证明 / 已加锁的 bind 集合;现在重算出来不一样(归属在中间变了)→ 拒绝启动。
    runtime_bind_dirs = _resume_bind_set(sid, snap_dir)
    if bind_set is not None and runtime_bind_dirs != list(bind_set):
        log_event("error", "resume_bind_set_changed", sandbox_id=sid)
        raise VmmStartRefused(VmmStopUnconfirmed.PUBLIC_MESSAGE)
    snapshot_mem_mib = max(
        1,
        (os.path.getsize(mem_backend_path) + 1024 * 1024 - 1)
        // (1024 * 1024),
    )
    pid, sock, runtime_unit = _launch_vmm(
        sid,
        "api-resume.sock",
        snapshot_mem_mib,
        bind_dirs=runtime_bind_dirs,
        log_name="vm-resume.log",
        bind_aliases=_template_alias(d),
        bind_owners=bind_owners,
    )

    if not _wait_sock(sock):
        _stop_vmm_best_effort(
            sid,
            {"pid": pid, "runtime_unit": runtime_unit},
        )
        raise RuntimeError("firecracker resume socket 未就绪")
    _prepin_vmm(sid, pid, _resume_vcpu_hint(sid, body))

    # 先重建 tap,再 load 快照。
    # 顺序关键:snapshot/load(resume_vm=True) 会立即恢复快照里保存的网络设备并
    # 打开宿主 tap(fctap{idx});若此时 tap 尚未就绪(或残留旧设备占用),FC 报
    # "Open tap device failed: Resource busy" → load 失败。因此必须先 setup_tap。
    tap = ""
    try:
        # load 时 vsock_override 会绑定 v.sock。启动前已删掉;新 VMM 还没 load,此刻又出现
        # 说明有别的进程在用它 → 不删(那个进程未确认已停),失败关闭。
        if os.path.lexists(vsock_path):
            raise VmmStopUnconfirmed(VmmStopUnconfirmed.PUBLIC_MESSAGE)
        tap, _, guest_ip = _setup_tap(tap_idx, sid)

        # load 用 mem_backend_path:有 base(Diff 快照)时 = 上面合并出的 merged;
        # 无 base(Full 快照,如暖池首份)时 = vm.mem 本身。
        t0 = time.monotonic()
        _fc(sock, "PUT", "/snapshot/load", {
            "snapshot_path": f"{snap_dir}/vm.snapshot",
            "mem_backend": {
                "backend_path": mem_backend_path,
                "backend_type": "File",
            },
            "track_dirty_pages": True,
            "resume_vm": True,
            # 总是覆盖:快照里固化的 UDS 路径不可信。旧版创建时 PUT /vsock 失败、
            # 不带 vsock 设备的快照会被 Firecracker 拒绝(fail closed,需重建)。
            "vsock_override": {"uds_path": vsock_path},
        })
        dt = time.monotonic() - t0
        pinned = _pin_vcpu_threads(sid, pid)
    except Exception:
        _stop_vmm_best_effort(
            sid,
            {"pid": pid, "runtime_unit": runtime_unit},
        )
        if tap:
            _teardown_owned_tap(sid, tap, (pid,))
        raise

    # ---- P0: merged 转正为新 base(多代接力 + 存储减半)----
    # FC 语义(官方文档):load 时重置脏页位图 → resume 后的 Diff 基准 = 本次 load 的完整内存镜像。
    # 因此 merged 必须成为下一轮 Diff 的 base。同时旧 base/diff 作废,删除以省空间。
    # ⚠️ merged 正被 FC mmap 当运行内存,不能删/不能动它的 inode → 用 os.replace 原子改名(inode 不变)。
    if inplace_image:
        try:
            # 与 merged 同理:完整镜像转正为下一代 base(inode 不变,mmap 不受影响)
            os.replace(diff_mem, base_mem)
            mem_backend_path = base_mem
            os.remove(f"{snap_dir}/{_INPLACE_MARKER}")
        except OSError:
            pass
    elif mem_backend_path.endswith("vm.mem.merged"):
        try:
            # 删旧 diff(已并入 merged)
            if os.path.exists(diff_mem):
                os.remove(diff_mem)
            # merged 原子改名为 base:os.replace 保留 inode + 已建立的 mmap 不受影响,
            # 只是把老 base_mem 的目录项替换掉。老 base 的数据块在 rename 覆盖后被释放。
            os.replace(mem_backend_path, base_mem)  # merged → base(新基准)
            mem_backend_path = base_mem
        except OSError:
            pass  # 转正失败不影响本次已 resume 成功的 VM;下轮 suspend 会降级 Full 兜底

    # 注:tap 已在 snapshot/load 之前重建(见上,顺序关键,避免 Resource busy)。
    # vsock 已由 vsock_override 直接绑到 {d}/v.sock,无需再建 symlink。

    resumed_vm = {
        "state":   "running",
        "pid":     pid,
        "sock":    sock,
        "tap":     tap,
        "tap_idx": tap_idx,
        "ip":      guest_ip,
        "dir":     d,
        "runtime_unit": runtime_unit,
        "vcpus":   len(pinned) or _resume_vcpu_hint(sid, body),
    }
    try:
        _register_resumed_vm(sid, resumed_vm, snap_dir)
    except Exception:
        with _LOCK:
            if _VMS.get(sid) is resumed_vm:
                _VMS.pop(sid, None)
        _stop_vmm_best_effort(sid, resumed_vm)
        _teardown_owned_tap(sid, tap, (pid,))
        raise

    # ---- P1: resume 后经 vsock 加速 guest 网络收敛 ----
    # 跨机 resume 后,guest 内存快照固化了旧宿主 tap 的网关 MAC(stale ARP)。
    # 新宿主 tap 是不同 MAC → guest 发包到旧 MAC → 网络不通,要等内核 ARP STALE 探测
    # 重新学习(实测同机 ~6s、50并发跨机 ~30s)。
    # 修复:经 vsock(不依赖 guest IP 网络,正好此刻网络不通) 下发 ip neigh flush + gratuitous ARP,
    #      清掉 stale 项并主动通告,实测 0.1s 即恢复(见 P1 验证)。
    # 走 vsock 通道(v.sock 存在时),失败不阻断 resume(内核最终也会自愈)。
    net_fix_ok = False
    vsock_uds = f"{d}/v.sock"
    if os.path.exists(vsock_uds):
        # ip neigh flush 清 stale;arping -U 发 gratuitous ARP 让网关/邻居更新对 guest 的映射。
        fix_cmd = ("ip neigh flush all 2>/dev/null; "
                   "ip neigh flush dev eth0 2>/dev/null; "
                   f"(command -v arping >/dev/null 2>&1 && arping -U -c1 -w1 -I eth0 {guest_ip} >/dev/null 2>&1); "
                   "echo NETFIX_DONE")
        for _ in range(8):  # 等 guest vsock agent 就绪(resume 后 agent 随内存恢复,通常立即可用)
            try:
                r = _vsock_exec(vsock_uds, fix_cmd, timeout=8,
                                max_reply_bytes=_PROBE_REPLY_BYTES)
                if "NETFIX_DONE" in (r.get("stdout") or ""):
                    net_fix_ok = True
                    break
            except Exception:
                time.sleep(0.5)  # nosemgrep: arbitrary-sleep -- 等 vsock agent 就绪的退避

    return {"restore_time_s": round(dt, 4), "ip": guest_ip,
            "merge_time_s": round(merge_time, 4),
            "restore_mode": restore_mode,
            "net_fix_ok": net_fix_ok,
            "juicefs_mode": JUICEFS_ENABLED}


def _vm_tap(vm: dict) -> str:
    """VM 自己的 tap 设备名。recover 回来的旧元数据可能没记 tap 名:
    仅当 fctap{tap_idx} 的地址与记录的 IP 一致时才采用;无法确定返回 ""(调用方 fail closed)。"""
    tap = str(vm.get("tap") or "")
    if tap:
        return tap
    tap_idx = int(vm.get("tap_idx", 0) or 0)
    if tap_idx > 0 and _tap_addresses(tap_idx)[1] == str(vm.get("ip") or ""):
        return f"fctap{tap_idx}"
    return ""


_GUEST_RELAY_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guest_relay.py")


def _guest_ssh_argv(vm: dict, remote_cmd: str, connect_timeout: int) -> list[str] | None:
    """root SSH 到 guest 的命令行;TCP 连接经 ProxyCommand=guest_relay.py 绑定到该 VM 自己的 tap
    (SO_BINDTODEVICE),不依赖 IP 路由 —— 即使出现重复 /30 也到不了别的租户的 VM。
    IP / tap 无法确定时返回 None(调用方不走 SSH)。"""
    tap = _vm_tap(vm)
    try:
        guest_ip = str(ipaddress.IPv4Address(str(vm.get("ip") or "")))
    except ValueError:
        return None
    if not tap or not guest_relay.TAP_NAME_RE.fullmatch(tap):
        return None
    proxy = " ".join(
        shlex.quote(part) for part in (
            sys.executable, _GUEST_RELAY_SCRIPT, guest_ip, "22", tap, str(connect_timeout),
        )
    ).replace("%", "%%")  # ssh 对 ProxyCommand 做 % 展开
    return [
        "ssh",
        "-o", f"ProxyCommand={proxy}",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", f"ConnectTimeout={connect_timeout}",
        "-o", "BatchMode=yes",
        f"root@{guest_ip}", "--", remote_cmd,
    ]


def op_exec(body: dict) -> dict:
    """
    在 running 沙盒内执行命令。优先级:
      1. vsock UDS(不依赖 guest 网络，优先)
      2. TAP 网络 SSH(兜底，需 rootfs 内 sshd)
    """
    sid = _sandbox_id(body.get("id"))
    cmd = body.get("cmd", "echo no-cmd")
    if not isinstance(cmd, str):
        raise RequestValidationError("bad_cmd", "cmd")
    timeout = _int_in_range(body.get("timeout", 60), 1, 3600, "timeout")

    with _LOCK:
        vm = _VMS.get(sid)
        if vm:
            vm["last_exec_ts"] = time.time()  # 气球控制器据此优先回收空闲 VM
    if not vm or vm["state"] != "running":
        raise RuntimeError(f"sandbox {sid} not running")

    # --- 方式 1: vsock（优先）---
    # 不依赖 guest 网络配置（tap IP / sshd），只要 guest 内 vsock-exec-agent 在监听。
    # Firecracker vsock: host 端 UDS = {d}/v.sock，需先发 "CONNECT <port>\n" 握手，
    # FC 回 "OK <assigned_port>\n" 后进入透传，再收发与 guest agent 约定的 JSON 协议。
    # create 乐观返回 running，VM 可能仍在 boot / agent 未起 → 短重试等就绪。
    # 整个 op_exec(含重试、SSH 兜底)共用一个单调时钟 deadline;只重试"请求尚未发出"的失败,
    # 请求发出后任何失败都不再重试/回退(否则会重复执行命令)。
    started = time.monotonic()
    deadline = started + timeout
    setup_until = min(deadline, started + VSOCK_SETUP_BUDGET_S)  # vsock 建链/重试的总预算
    d     = vm.get("dir", f"{SBX_BASE}/{sid}")
    vsock = _exec_vsock_path(sid, d)
    if vsock:
        last_err = None
        for attempt in range(10):  # 最多重试 ~10s，覆盖 guest boot + agent 启动
            try:
                return _finalize_exec_result(
                    _vsock_exec(vsock, cmd, timeout, deadline=deadline,
                                setup_deadline=setup_until))
            except ExecNotDispatched as e:
                last_err = e
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ExecDeadlineExceeded(f"exec exceeded {timeout}s deadline") from None
                if time.monotonic() >= setup_until:
                    break  # vsock 建链预算用完 → 回退 SSH(请求从未发出,安全)
                time.sleep(min(1, remaining, max(0.0, setup_until - time.monotonic())))  # nosemgrep: arbitrary-sleep -- 等 guest vsock agent 就绪的退避
        # vsock 始终不通则回退 SSH（记录最后错误供排查）
        _ = last_err

    # --- 方式 2: TAP SSH（兜底，需 rootfs 内 sshd + 正确 guest IP）---
    # TCP 经 guest_relay 绑定到本沙盒自己的 tap(见 _guest_ssh_argv),不按 IP 路由。
    ssh_argv = _guest_ssh_argv(vm, cmd, 5)
    if ssh_argv:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ExecDeadlineExceeded(f"exec exceeded {timeout}s deadline")
        r = _run_bounded(ssh_argv, timeout=remaining, max_bytes=MAX_EXEC_OUTPUT_BYTES)
        if r.returncode != 255:  # 255=SSH 连接失败,其他为命令退出码
            return _finalize_exec_result(
                {"rc": r.returncode, "stdout": r.stdout, "stderr": r.stderr})

    raise RuntimeError(
        f"sandbox {sid}: exec failed (vsock agent unreachable, SSH unreachable). "
        "Ensure guest vsock-exec-agent is running or SSH is configured in rootfs."
    )


def _exec_too_large_msg() -> str:
    return f"exec output exceeded {MAX_EXEC_OUTPUT_BYTES} bytes (MAX_EXEC_OUTPUT_BYTES)"


class _ExecReservation:
    """一次 exec 请求占用的回包内存预算(全局 EXEC_REPLY_BUDGET_BYTES)。"""

    _lock = threading.Lock()
    _used = 0

    def __init__(self) -> None:
        self.reserved = 0

    def add(self, wire_bytes: int) -> int:
        n = wire_bytes * EXEC_REPLY_AMPLIFICATION
        with _ExecReservation._lock:
            if _ExecReservation._used + n > EXEC_REPLY_BUDGET_BYTES:
                raise ExecReplyBudgetExceeded(
                    "too many large exec replies in flight "
                    f"(EXEC_REPLY_BUDGET_BYTES={EXEC_REPLY_BUDGET_BYTES}); retry later")
            _ExecReservation._used += n
        self.reserved += n
        return n

    def give_back(self, n: int) -> None:
        with _ExecReservation._lock:
            _ExecReservation._used -= n
        self.reserved -= n

    def release(self) -> None:
        self.give_back(self.reserved)


_EXEC_TLS = threading.local()


@contextmanager
def _exec_reservation():
    """HTTP 处理线程用它把预算一直持有到响应写完;内部调用者无外层时自建一个。"""
    outer = getattr(_EXEC_TLS, "res", None)
    if outer is not None:
        yield outer
        return
    res = _ExecReservation()
    _EXEC_TLS.res = res
    try:
        yield res
    finally:
        _EXEC_TLS.res = None
        res.release()


# 合法 exec 回包去掉所有 JSON 字符串后,只剩 {"":0,"":"","":""} 这种极小骨架。
_MAX_REPLY_SKELETON = 256
_MAX_REPLY_STRINGS = 16


def _is_flat_object(line) -> bool:
    """线性扫描(只用 bytes.find,不用正则:转义密集输入会让 re 占数百 MB 或二次回溯):
    去掉所有 JSON 字符串后只剩一个 { 的极小骨架,才是扁平对象。"""
    n = len(line)
    pos = 0
    skeleton = b""
    nstr = 0
    while True:
        q = line.find(b'"', pos)
        end = n if q < 0 else q
        if end - pos + len(skeleton) > _MAX_REPLY_SKELETON:
            return False
        skeleton += bytes(line[pos:end])
        if q < 0:
            break
        nstr += 1
        if nstr > _MAX_REPLY_STRINGS:
            return False
        i = q + 1
        while True:
            j = line.find(b'"', i)
            if j < 0:
                return False
            k = j
            while k > i and line[k - 1] == 92:
                k -= 1
            if (j - k) % 2 == 0:
                break
            i = j + 1
        pos = j + 1
    return skeleton.count(b"{") == 1 and b"[" not in skeleton


def _parse_exec_reply(line) -> dict:
    """在分配任何容器/大对象前强制回包为扁平标量 {rc:int, stdout:str, stderr:str}。"""
    if not _is_flat_object(line):
        raise ExecReplyInvalid("guest exec reply is not a flat JSON object")
    try:
        data = json.loads(bytes(line).decode(errors="replace"))
    except ValueError:
        raise ExecReplyInvalid("guest exec reply is not valid JSON") from None
    if not isinstance(data, dict):
        raise ExecReplyInvalid("guest exec reply is not a JSON object")
    rc = data.get("rc", -1)
    out = data.get("stdout", "")
    err = data.get("stderr", "")
    if (not isinstance(rc, int) or isinstance(rc, bool)
            or not isinstance(out, str) or not isinstance(err, str)):
        raise ExecReplyInvalid("guest exec reply has wrong field types")
    return {"rc": rc, "stdout": out, "stderr": err}


def _escaped_json_len(text: str) -> int:
    """json.dumps(text, ensure_ascii=False).encode() 的字节数,不分配序列化后的整串。"""
    n = len(text) if text.isascii() else len(text.encode("utf-8", "replace"))
    n += text.count('"') + text.count("\\")
    for c in "\n\r\t\b\f":
        n += text.count(c)
    other = sum(text.count(chr(i)) for i in range(32) if chr(i) not in "\n\r\t\b\f")
    return n + 5 * other + 2


def _finalize_exec_result(result: dict) -> dict:
    """归一化并按"实际要发出的字节数"复核上限,先算大小再决定是否分配:
    孤立代理字符 → ?(否则 _send 编码抛错,而命令已执行);非法 UTF-8/控制字符转义可能让
    序列化后比 guest 原始行更大。非 ASCII 的归一化/计数会有临时拷贝,先向预算预留。"""
    out, err = result["stdout"], result["stderr"]
    # 字符数 ≤ 序列化字节数:明显超限的直接拒,不做任何拷贝
    if len(out) + len(err) > MAX_EXEC_OUTPUT_BYTES:
        raise ExecOutputTooLarge(_exec_too_large_msg())
    with _exec_reservation() as res:
        temp = res.add(len(out) + len(err))
        try:
            for k in ("stdout", "stderr"):
                if not result[k].isascii():
                    result[k] = result[k].encode("utf-8", "replace").decode("utf-8")
            wire = 64 + _escaped_json_len(result["stdout"]) + _escaped_json_len(result["stderr"])
        finally:
            res.give_back(temp)
    if wire > MAX_EXEC_OUTPUT_BYTES:
        raise ExecOutputTooLarge(_exec_too_large_msg())
    return result


def _run_bounded(argv: list[str], timeout: float, max_bytes: int):
    """subprocess.run(capture_output, text) 的有界版本:stdout+stderr 合计 ≤ max_bytes、
    总耗时 ≤ timeout(墙钟);超限即 kill 子进程并抛 ExecOutputTooLarge / ExecDeadlineExceeded。"""
    import selectors
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    sel = None
    reserved = 0
    try:
        bufs = {proc.stdout: bytearray(), proc.stderr: bytearray()}
        total = 0
        sel = selectors.DefaultSelector()
        for f in bufs:
            sel.register(f, selectors.EVENT_READ)
        with _exec_reservation() as res:
            try:
                while sel.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ExecDeadlineExceeded(f"exec exceeded {int(timeout)}s deadline")
                    for key, _ in sel.select(remaining):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            sel.unregister(key.fileobj)
                            continue
                        total += len(chunk)
                        if total > max_bytes:
                            raise ExecOutputTooLarge(_exec_too_large_msg())
                        # 解码 + 换行归一化 + 转义的临时拷贝比 vsock 路径多,按 2 倍计
                        reserved += res.add(len(chunk) * 2)
                        bufs[key.fileobj] += chunk
                proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise ExecDeadlineExceeded(f"exec exceeded {int(timeout)}s deadline") from None
            except BaseException:
                res.give_back(reserved)  # 失败不占预算;成功则持有到响应写完
                raise
    finally:
        if sel is not None:
            sel.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
        proc.stderr.close()

    def _text(b: bytearray) -> str:
        # 与 subprocess text=True 一致:universal newlines(\r\n、\r → \n)
        return b.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")

    return subprocess.CompletedProcess(
        argv, proc.returncode, _text(bufs[proc.stdout]), _text(bufs[proc.stderr]))


def _vsock_exec(vsock_uds: str, cmd: str, timeout: int, port: int = 2222,
                deadline: float | None = None, setup_deadline: float | None = None,
                max_reply_bytes: int | None = None) -> dict:
    """通过 Firecracker vsock UDS 把命令发给 guest 的 vsock-exec-agent。

    deadline:单调时钟绝对截止时间(op_exec 跨重试共用);缺省 = 现在 + timeout。
    连接/握手/发送阶段失败抛 ExecNotDispatched(可重试);请求发出后的失败一律不可重试。
    建链阶段另有更短的上限(VSOCK_SETUP_TIMEOUT_S / setup_deadline),超时算"未发出"而不是整体超时。
    max_reply_bytes:内部探针(NET_OK 之类的小标记)用,回包硬上限很小,不占全局预算,
    调用方在返回后立即消费、不长期持有 guest 输出。
    """
    now = time.monotonic()
    if deadline is None:
        deadline = now + timeout
    setup_until = min(deadline, now + VSOCK_SETUP_TIMEOUT_S)
    if setup_deadline is not None:
        setup_until = min(setup_until, setup_deadline)
    cap = MAX_EXEC_OUTPUT_BYTES if max_reply_bytes is None else min(max_reply_bytes, MAX_EXEC_OUTPUT_BYTES)

    def _remaining() -> float:
        r = deadline - time.monotonic()
        if r <= 0:
            raise ExecDeadlineExceeded(f"exec exceeded {timeout}s deadline")
        return r

    def _setup_remaining() -> float:
        _remaining()  # 整体 deadline 优先
        r = setup_until - time.monotonic()
        if r <= 0:
            raise ExecNotDispatched("vsock setup timed out")
        return r

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        # ---- 请求发出前:任何失败都证明命令没跑过 ----
        try:
            s.settimeout(_setup_remaining())
            s.connect(vsock_uds)
            # Firecracker vsock 握手：CONNECT <guest_port>\n → "OK <host_port>\n"
            s.sendall(f"CONNECT {port}\n".encode())
            ack = b""
            while b"\n" not in ack:
                s.settimeout(_setup_remaining())
                chunk = s.recv(64)
                if not chunk:
                    raise RuntimeError("vsock handshake: no ACK from firecracker")
                ack += chunk
                if len(ack) > 256:
                    raise RuntimeError("vsock handshake: oversized ACK")
            if not ack.startswith(b"OK"):
                raise RuntimeError(f"vsock handshake failed: {ack!r}")
            # 发请求（一行 JSON）
            s.settimeout(_setup_remaining())
            s.sendall((json.dumps({"cmd": cmd}) + "\n").encode())
        except (ExecDeadlineExceeded, ExecNotDispatched):
            raise
        except socket.timeout:
            if time.monotonic() >= deadline:
                raise ExecDeadlineExceeded(f"exec exceeded {timeout}s deadline") from None
            raise ExecNotDispatched("vsock setup timed out") from None
        except (OSError, RuntimeError) as e:
            raise ExecNotDispatched(str(e)) from e

        # ---- 请求已发出:命令可能已执行,以下失败都不可重试 ----
        # 收响应（一行 JSON）。读取有界:总字节 ≤ MAX_EXEC_OUTPUT_BYTES,总耗时 ≤ deadline(墙钟),
        # 内存计入全局预算;只在新到的 chunk 里找换行,不重复扫描整个缓冲。
        buf = bytearray()
        reserved = 0
        with (_exec_reservation() if max_reply_bytes is None else nullcontext(None)) as res:
            try:
                while True:
                    s.settimeout(_remaining())
                    try:
                        chunk = s.recv(65536)
                    except socket.timeout:
                        raise ExecDeadlineExceeded(f"exec exceeded {timeout}s deadline") from None
                    except OSError as e:
                        raise ExecReplyInvalid(f"vsock read failed: {e}") from e
                    if not chunk:
                        break
                    nl = chunk.find(b"\n")
                    piece = chunk if nl < 0 else chunk[:nl]
                    if len(buf) + len(piece) > cap:
                        raise ExecOutputTooLarge(
                            _exec_too_large_msg() if max_reply_bytes is None
                            else f"internal probe reply exceeded {cap} bytes")
                    if res is not None:
                        reserved += res.add(len(piece))
                    buf += piece
                    if nl >= 0:
                        break
                if not buf:
                    raise ExecReplyInvalid("guest exec agent closed without a reply")
                return _parse_exec_reply(buf)
            except BaseException:
                if res is not None:
                    res.give_back(reserved)  # 失败不占预算;成功则持有到响应写完
                raise
    finally:
        s.close()


def op_get(sid: str) -> dict:
    sid = _sandbox_id(sid)
    with _LOCK:
        vm = _VMS.get(sid)
    if not vm:
        raise KeyError(sid)
    return {"state": vm["state"], "ip": vm.get("ip", ""), "pid": vm.get("pid")}


def op_health() -> dict:
    mem = _free_mem_mib()
    with _LOCK:
        count = len(_VMS)
        draining = bool(_RECLAIM_STATE.get("detected"))
    recovery_role, recovery_group, _ = _node_recovery_identity()
    state_volume_id = _state_volume_id()
    return {
        "node_id": NODE_ID,
        "free_mem_mib": mem,
        "vm_count": count,
        "pool": _detect_pool(),
        "draining": draining,
        "recovery_role": _effective_recovery_role(recovery_role),
        "recovery_group": recovery_group,
        "instance_id": _instance_id(),
        "availability_zone": _availability_zone(),
        "state_volume_id": state_volume_id,
        **_vcpu_usage(),
    }


def _scratch_bytes() -> tuple[int, int]:
    try:
        stat = os.statvfs(SBX_BASE)
        return stat.f_bavail * stat.f_frsize, stat.f_blocks * stat.f_frsize
    except OSError:
        return 0, 0


def _refresh_metrics() -> None:
    with _LOCK:
        states: dict[str, int] = {}
        for vm in _VMS.values():
            state = vm.get("state", "unknown")
            states[state] = states.get(state, 0) + 1
    scratch_free, scratch_total = _scratch_bytes()
    refresh_balloon_metrics(NODE_ID, _BALLOON_STATE)
    refresh_node_metrics(
        NODE_ID,
        states,
        _free_mem_mib() * 1024 * 1024,
        scratch_free,
        scratch_total,
    )


def health_report(require_dependencies: bool) -> tuple[int, dict]:
    checks: dict[str, object] = {"http": "ok"}
    heartbeat_loop_age = time.monotonic() - _HEARTBEAT_LAST_ITERATION
    heartbeat_loop_ok = heartbeat_loop_age <= max(30, HEARTBEAT_EVERY_S * 3)
    checks["heartbeat_loop"] = heartbeat_loop_ok
    healthy = heartbeat_loop_ok
    if require_dependencies:
        checks["kvm"] = os.path.exists("/dev/kvm")
        checks["firecracker"] = os.path.isfile(FC_BIN) and os.access(FC_BIN, os.X_OK)
        if VMM_LAUNCH_MODE == "host-systemd":
            checks["host_nsenter"] = (
                os.path.isfile(HOST_NSENTER)
                and os.access(HOST_NSENTER, os.X_OK)
            )
            try:
                host_runtime = _host_control(
                    HOST_VMM_CTL, ["check"], timeout=3
                )
                checks["host_runtime"] = bool(host_runtime.get("ok"))
                checks["firecracker_version"] = str(
                    host_runtime.get("firecracker_version", ""))
                checks["host_helper_contract"] = host_runtime.get("contract")
                # #47 及更早的 helper 能通过版本检查但不证明 cgroup 为空 → 不就绪。
                checks["host_helper_strict_stop"] = _host_helper_strict_stop(host_runtime)
                checks["host_helper_strict_start"] = _host_helper_strict_start(host_runtime)
            except Exception:
                checks["host_runtime"] = False
                checks["host_helper_strict_stop"] = False
                checks["host_helper_strict_start"] = False
        else:
            checks["host_helper_strict_stop"] = True
            checks["host_helper_strict_start"] = True
            checks["host_nsenter"] = True
            checks["host_runtime"] = not VMM_USE_JAILER
            checks["firecracker_version"] = (
                _local_firecracker_version() if checks["firecracker"] else "")
        # 旧宿主 helper 不报版本或版本过低 → 不就绪(须先滚动宿主再升级 node-agent)。
        checks["firecracker_version_ok"] = _version_at_least(
            checks.get("firecracker_version"), FC_MIN_VERSION)
        checks["node_agent_auth"] = _AUTH.configured
        checks["state_path"] = os.path.isdir(SBX_BASE) and os.access(SBX_BASE, os.W_OK)
        heartbeat_age = (
            time.monotonic() - _HEARTBEAT_LAST_SUCCESS
            if _HEARTBEAT_LAST_SUCCESS else None
        )
        checks["heartbeat_age_seconds"] = (
            round(heartbeat_age, 3) if heartbeat_age is not None else None
        )
        heartbeat_ok = (
            heartbeat_age is not None
            and heartbeat_age <= max(30, HEARTBEAT_EVERY_S * 3)
        )
        checks["heartbeat"] = heartbeat_ok
        healthy = healthy and all((
            checks["kvm"],
            checks["firecracker"],
            checks["host_nsenter"],
            checks["host_runtime"],
            checks["host_helper_strict_stop"],
            checks["host_helper_strict_start"],
            checks["firecracker_version_ok"],
            checks["node_agent_auth"],
            checks["state_path"],
            heartbeat_ok,
        ))
    return (200 if healthy else 503), {
        "status": "ok" if healthy else "unhealthy",
        "checks": checks,
    }


def _free_mem_mib() -> int:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0


# ---------- virtio-balloon 内存回收控制器 ----------
# 策略逻辑在 balloon.py(纯函数,有单测);这里只做 I/O:读宿主 cgroup / PSI、
# 拉各 VM 的 Firecracker 气球统计、下发 PATCH /balloon、刷新指标与状态。

BALLOON_CFG = balloon_ctl.BalloonConfig.from_env()
VMM_SLICE = os.environ.get("VMM_SLICE", "sbx.slice")
# node-agent 是 hostPID 的 privileged Pod:经 /proc/1/root 读宿主 cgroupfs
# (容器自己的 /sys/fs/cgroup 是 cgroup namespace 内视图,看不到 sbx.slice)。
HOST_CGROUP_ROOT = os.environ.get(
    "HOST_CGROUP_ROOT", "/proc/1/root/sys/fs/cgroup"
)
_BALLOON_CTL = balloon_ctl.ControllerState()
_BALLOON_CTL_LOCK = threading.Lock()
_BALLOON_STATE: dict = {
    "enabled": BALLOON_CFG.enabled, "mode": "normal", "at": None,
    "host": {}, "totals": {}, "vms": {}, "recent_actions": [],
    "vms_with_stats": 0, "vms_without_stats": 0, "ticks": 0,
}
_BALLOON_RECENT_MAX = 50


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as stream:
            return stream.read()
    except OSError:
        return None


def _meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    text = _read_text("/proc/meminfo") or ""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            out[parts[0].rstrip(":")] = int(parts[1]) * 1024
    return out


def _host_vmm_memory() -> dict:
    """sbx.slice 的 memory.current / memory.max / swap / PSI;读不到则退回 meminfo。"""
    base = f"{HOST_CGROUP_ROOT}/{VMM_SLICE}"
    info = _meminfo()
    mem_total = info.get("MemTotal", 0)
    current = _read_text(f"{base}/memory.current")
    if current is not None and current.strip().isdigit():
        raw_max = (_read_text(f"{base}/memory.max") or "max").strip()
        swap = (_read_text(f"{base}/memory.swap.current") or "0").strip()
        usage = int(current.strip())
        stat = _cgroup_memory_stat(base)
        # 压力口径用 working set(= usage - inactive_file,与 kubelet/cAdvisor 一致):
        # guest 读写磁盘时 Firecracker 经宿主 page cache 读写 rootfs.ext4,这部分干净
        # 缓存算进 memory.current 但宿主内核随时可回收,不应触发充气。
        working_set = max(0, usage - stat.get("inactive_file", 0))
        return {
            "source": "cgroup",
            "current_bytes": working_set,
            "usage_bytes": usage,
            "anon_bytes": stat.get("anon", 0),
            "file_bytes": stat.get("file", 0),
            "max_bytes": int(raw_max) if raw_max.isdigit() else mem_total,
            "swap_bytes": int(swap) if swap.isdigit() else 0,
            "psi_some_avg10": balloon_ctl.parse_psi_some_avg10(
                _read_text(f"{base}/memory.pressure") or ""
            ),
            "host_mem_total_bytes": mem_total,
            "host_mem_available_bytes": info.get("MemAvailable", 0),
        }
    return {
        "source": "meminfo",
        "current_bytes": max(0, mem_total - info.get("MemAvailable", 0)),
        "max_bytes": mem_total,
        "swap_bytes": max(0, info.get("SwapTotal", 0) - info.get("SwapFree", 0)),
        "psi_some_avg10": 0.0,
        "host_mem_total_bytes": mem_total,
        "host_mem_available_bytes": info.get("MemAvailable", 0),
    }


def _cgroup_memory_stat(path: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in (_read_text(f"{path}/memory.stat") or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def _vm_host_memory(vm: dict) -> dict | None:
    """该 VM 的 systemd service cgroup 内存:usage / anon(≈guest RAM) / file(宿主缓存)。"""
    unit = vm.get("runtime_unit") or ""
    if not unit or "/" in unit:
        return None
    path = f"{HOST_CGROUP_ROOT}/{VMM_SLICE}/{unit}"
    text = _read_text(f"{path}/memory.current")
    if not text or not text.strip().isdigit():
        return None
    stat = _cgroup_memory_stat(path)
    return {"usage": int(text.strip()), "anon": stat.get("anon", 0),
            "file": stat.get("file", 0)}


def _vm_mem_mib(vm: dict) -> int:
    """配置内存;resume/自恢复的 VM 没记录时向 Firecracker 查一次并缓存。"""
    if vm.get("mem_mib"):
        return int(vm["mem_mib"])
    try:
        cfg = _fc(vm["sock"], "GET", "/machine-config", timeout=2)
        mib = int(cfg.get("mem_size_mib") or 0)
    except Exception:
        mib = 0
    if mib:
        vm["mem_mib"] = mib
    return mib


def _balloon_snapshot_vm(sid: str, vm: dict) -> dict | None:
    """读取一个 running VM 的气球统计;没挂气球 / 没开统计返回 None。"""
    try:
        raw = _fc(vm["sock"], "GET", "/balloon/statistics", timeout=2)
    except Exception:
        return None
    parsed = balloon_ctl.parse_stats(raw)
    parsed["mem_mib"] = _vm_mem_mib(vm)
    host = _vm_host_memory(vm)
    parsed["host_bytes"] = host["usage"] if host else None
    parsed["host_anon_bytes"] = host["anon"] if host else None
    parsed["host_file_bytes"] = host["file"] if host else None
    return parsed


def _set_balloon_target(sock: str, amount_mib: int) -> None:
    _fc(sock, "PATCH", "/balloon", {"amount_mib": int(amount_mib)}, timeout=5)


def balloon_tick(now: float | None = None) -> list[balloon_ctl.Action]:
    """控制器一个周期:采集 → 规划 → 下发。返回实际下发成功的调整。"""
    now = time.time() if now is None else now
    host = _host_vmm_memory()
    with _LOCK:
        running = [
            (sid, vm) for sid, vm in _VMS.items()
            if vm.get("state") == "running" and vm.get("sock")
        ]
    inputs: list[balloon_ctl.VmMem] = []
    per_vm: dict[str, dict] = {}
    socks: dict[str, str] = {}
    without_stats = 0
    totals = {"target": 0, "actual": 0, "guest_available": 0,
              "guest_cache": 0, "guest_free": 0, "vm_host": 0}
    for sid, vm in running:
        with _try_balloon_lock(sid) as acquired:
            if not acquired:
                continue  # 正在 suspend/destroy 等生命周期操作,本 tick 跳过
            snap = _balloon_snapshot_vm(sid, vm)
        if snap is None:
            without_stats += 1
            continue
        socks[sid] = vm["sock"]
        per_vm[sid] = {
            "mem_mib": snap["mem_mib"],
            "target_mib": snap["target_mib"],
            "actual_mib": snap["actual_mib"],
            "guest_available_mib": (snap["available_bytes"] or 0) // balloon_ctl.MIB,
            "guest_cache_mib": (snap["cache_bytes"] or 0) // balloon_ctl.MIB,
            "guest_free_mib": (snap["free_bytes"] or 0) // balloon_ctl.MIB,
            "major_faults": snap["major_faults"],
            "host_mib": (snap["host_bytes"] // balloon_ctl.MIB
                         if snap["host_bytes"] is not None else None),
            "host_anon_mib": (snap["host_anon_bytes"] // balloon_ctl.MIB
                              if snap["host_anon_bytes"] is not None else None),
            "host_file_mib": (snap["host_file_bytes"] // balloon_ctl.MIB
                              if snap["host_file_bytes"] is not None else None),
            "idle_s": round(now - float(vm.get("last_exec_ts") or now), 1),
        }
        totals["target"] += snap["target_mib"] * balloon_ctl.MIB
        totals["actual"] += snap["actual_mib"] * balloon_ctl.MIB
        totals["guest_available"] += snap["available_bytes"] or 0
        totals["guest_cache"] += snap["cache_bytes"] or 0
        totals["guest_free"] += snap["free_bytes"] or 0
        totals["vm_host"] += snap["host_bytes"] or 0
        if snap["mem_mib"] <= 0:
            continue
        inputs.append(balloon_ctl.VmMem(
            sid=sid, mem_mib=snap["mem_mib"],
            target_mib=snap["target_mib"], actual_mib=snap["actual_mib"],
            available_bytes=snap["available_bytes"],
            major_faults=snap["major_faults"],
            swap_in_bytes=snap["swap_in_bytes"],
            idle_s=now - float(vm.get("last_exec_ts") or now),
        ))

    applied: list[balloon_ctl.Action] = []
    with _BALLOON_CTL_LOCK:
        host_mem = balloon_ctl.HostMem(
            current_bytes=host["current_bytes"], max_bytes=host["max_bytes"],
            psi_some_avg10=host["psi_some_avg10"],
        )
        if BALLOON_CFG.enabled:
            actions = balloon_ctl.plan(_BALLOON_CTL, host_mem, inputs,
                                       BALLOON_CFG, now)
        else:
            balloon_ctl.update_mode(_BALLOON_CTL, host_mem, BALLOON_CFG)
            actions = []
        mode = _BALLOON_CTL.mode
    for action in actions:
        with _try_balloon_lock(action.sid) as acquired:
            if not acquired:
                continue
            try:
                _set_balloon_target(socks[action.sid], action.target_mib)
            except Exception as exc:
                log_event("warning", "balloon_set_failed", sandbox_id=action.sid,
                          error_type=type(exc).__name__)
                continue
        applied.append(action)
        record_balloon_adjustment(NODE_ID, action.reason)
        per_vm.get(action.sid, {})["target_mib"] = action.target_mib

    _prune_balloon_locks()
    recent = list(_BALLOON_STATE.get("recent_actions") or [])
    for action in applied:
        recent.append({"at": round(now, 3), "id": action.sid,
                       "target_mib": action.target_mib, "reason": action.reason})
    _BALLOON_STATE.update({
        "enabled": BALLOON_CFG.enabled,
        "mode": mode,
        "at": round(now, 3),
        "host": host,
        "host_ratio": round(host_mem.ratio, 4),
        "totals": totals,
        "vms": per_vm,
        "vms_with_stats": len(per_vm),
        "vms_without_stats": without_stats,
        "recent_actions": recent[-_BALLOON_RECENT_MAX:],
        "ticks": int(_BALLOON_STATE.get("ticks", 0)) + 1,
        "config": {
            "high_ratio": BALLOON_CFG.high_ratio,
            "low_ratio": BALLOON_CFG.low_ratio,
            "psi_some_avg10": BALLOON_CFG.psi_some_avg10,
            "step_mib": BALLOON_CFG.step_mib,
            "release_step_mib": BALLOON_CFG.release_step_mib,
            "interval_s": BALLOON_CFG.interval_s,
        },
    })
    return applied


def op_balloon_set(body: dict) -> dict:
    """手动设定气球目标(运维/测试用);保持 hold_s 秒内控制器不接管。"""
    sid = _sandbox_id(body.get("id"))
    with _LOCK:
        vm = _VMS.get(sid)
    if not vm or vm.get("state") != "running":
        raise RuntimeError(f"sandbox {sid} not running")
    mem_mib = _vm_mem_mib(vm) or MAX_MEM_MIB
    amount = _int_in_range(body.get("amount_mib"), 0, mem_mib, "amount_mib")
    hold_s = float(_int_in_range(
        body.get("hold_s", int(BALLOON_CFG.manual_hold_s)), 0, 86400, "hold_s"
    ))
    _set_balloon_target(vm["sock"], amount)
    with _BALLOON_CTL_LOCK:
        track = _BALLOON_CTL.vms.setdefault(sid, balloon_ctl.VmTrack())
        track.manual_until = time.time() + hold_s
        track.stall = 0
    record_balloon_adjustment(NODE_ID, "manual")
    return {"id": sid, "target_mib": amount, "hold_s": hold_s}


def op_balloon_get(sid: str) -> dict:
    sid = _sandbox_id(sid)
    with _LOCK:
        vm = _VMS.get(sid)
    if not vm:
        raise KeyError(sid)
    if vm.get("state") != "running":
        return {"id": sid, "state": vm.get("state"), "stats": None}
    try:
        config = _fc(vm["sock"], "GET", "/balloon", timeout=2)
    except Exception:
        config = None
    snap = _balloon_snapshot_vm(sid, vm)
    return {"id": sid, "state": "running", "config": config, "stats": snap}


def start_balloon_loop() -> None:
    def _loop():
        while True:
            try:
                balloon_tick()
            except Exception as exc:
                print(f"[balloon] tick error: {exc}", file=sys.stderr, flush=True)
            time.sleep(BALLOON_CFG.interval_s)  # nosemgrep: arbitrary-sleep -- 控制器周期
    threading.Thread(target=_loop, daemon=True, name="balloon-ctl").start()


# ---------- 心跳注册(P0-3) ----------

def _advertise_ip() -> str:
    """探测控制面可达的本机内网 IP。NODE_ADVERTISE_IP 优先。"""
    if NODE_ADVERTISE_IP:
        return NODE_ADVERTISE_IP
    try:
        # 无需真正发包:connect 到公网地址让内核选出主网卡源 IP
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


def _heartbeat_once() -> None:
    """
    向 DynamoDB nodes 表 upsert 一条心跳。
    用 aws CLI 子进程(与 S3 快照上传同款依赖),不引入 boto3 —— node-agent 镜像
    只保证装了 awscli,容器里 python3 版本可能与 boto3 安装目标不一致(实测踩坑)。
    """
    global _HEARTBEAT_LAST_SUCCESS
    with _LOCK:
        vm_count = len(_VMS)
        draining = bool(_RECLAIM_STATE.get("detected"))
        reclaim_phase = str(
            (_RECLAIM_STATE.get("plan") or {}).get("phase", "")
        )
        reclaim_session_id = str(
            (_RECLAIM_STATE.get("plan") or {}).get("session_id", "")
        )
    configured_role, recovery_group, identity_resolved = (
        _node_recovery_identity()
    )
    if not identity_resolved:
        raise RuntimeError(
            f"cannot resolve recovery identity for Kubernetes node {NODE_ID}"
        )
    state_volume_id = _state_volume_id()
    # 用 UpdateItem 而不是 PutItem：恢复控制器会在同一节点记录上原子写入
    # recovery_claim_id。心跳必须保留该字段，不能每 30 秒整条覆盖掉。
    names = {
        "#ip": "ip",
        "#free": "free_mem_mib",
        "#vms": "vm_count",
        "#seen": "last_seen",
        "#pool": "pool",
        "#iid": "instance_id",
        "#az": "availability_zone",
        "#vol": "state_volume_id",
        "#role": "recovery_role",
        "#recovery_group": "recovery_group",
        "#draining": "draining",
        "#phase": "reclaim_phase",
        "#session": "reclaim_session_id",
        "#vcpu_free": "vcpu_free",
    }
    values = {
        ":ip": {"S": _advertise_ip()},
        ":free": {"N": str(_free_mem_mib())},
        ":vms": {"N": str(vm_count)},
        ":seen": {"S": datetime.now(timezone.utc).isoformat()},
        # M2:节点池归属(spot / protected),控制面据此做放置决策。
        ":pool": {"S": _detect_pool()},
        ":iid": {"S": _instance_id()},
        ":az": {"S": _availability_zone()},
        ":vol": {"S": state_volume_id},
        ":role": {"S": _effective_recovery_role(configured_role)},
        ":recovery_group": {"S": recovery_group},
        # 不兼容的 Firecracker(< FC_MIN_VERSION)或缺 strict-stop 的旧 helper 按 draining 发布,
        # 控制面不再往这里放置。
        ":draining": {"BOOL": draining or not _firecracker_compatible(fresh=True)},
        ":phase": {"S": reclaim_phase},
        ":session": {"S": reclaim_session_id},
        ":vcpu_free": {"N": str(_vcpu_usage()["vcpu_free"])},
    }
    subprocess.run(
        ["aws", "dynamodb", "update-item",
         "--table-name", NODES_TABLE,
         "--region", AWS_REGION,
         "--key", json.dumps({"node_id": {"S": NODE_ID}}),
         "--update-expression",
         (
             "SET #ip=:ip, #free=:free, #vms=:vms, #seen=:seen, "
             "#pool=:pool, #iid=:iid, #az=:az, #vol=:vol, #role=:role, "
             "#recovery_group=:recovery_group, #draining=:draining, "
             "#phase=:phase, #session=:session, #vcpu_free=:vcpu_free"
         ),
         "--expression-attribute-names", json.dumps(names),
         "--expression-attribute-values", json.dumps(values)],
        check=True, capture_output=True, text=True,
    )
    _HEARTBEAT_LAST_SUCCESS = time.monotonic()


def start_heartbeat_loop() -> None:
    def _loop():
        global _HEARTBEAT_LAST_ITERATION
        while True:
            _HEARTBEAT_LAST_ITERATION = time.monotonic()
            if GUEST_FIREWALL:
                # 周期校正:kube-proxy 等重启后可能把自己的规则插回链首
                try:
                    ensure_guest_firewall_jumps()
                except Exception as e:
                    log_event("error", "guest_firewall_reassert_failed",
                              error_type=type(e).__name__)
            try:
                _heartbeat_once()
            except Exception as e:
                NODE_HEARTBEAT_ERRORS.labels(NODE_ID).inc()
                log_event(
                    "error", "heartbeat_failed",
                    error_type=type(e).__name__,
                )
            time.sleep(HEARTBEAT_EVERY_S)  # nosemgrep: arbitrary-sleep -- 心跳周期
    threading.Thread(target=_loop, daemon=True).start()


# ---------- 启动自恢复(P0-1:重建 _VMS,防重启后状态漂移) ----------

def _recovered_owned_dirs(sandbox_dir: str) -> list[str]:
    """Recover ownership from the node's ownership ledger only.

    Never follow the v.sock symlink: older releases pointed it at a path parsed
    from vm.snapshot, which a hostile guest could steer at another sandbox's
    directory, turning destroy into a cross-sandbox rmtree.
    """
    owned = {_managed_sandbox_dir(sandbox_dir)}
    try:
        owned.update(_node_owned_dirs(os.path.basename(sandbox_dir)))
    except Exception:
        pass
    return sorted(path for path in owned if path)


def _recover_vms() -> int:
    """
    启动时扫 SBX_BASE 下各沙盒目录,对仍有存活 FC api socket 的重建 _VMS。
    探测不到的目录跳过(交给控制面 reconcile 标 orphaned)。返回恢复数量。
    """
    recovered = 0
    if not os.path.isdir(SBX_BASE):
        return 0
    for sid in os.listdir(SBX_BASE):
        if not _VMM_ID_RE.fullmatch(sid):
            continue
        d = f"{SBX_BASE}/{sid}"
        if not os.path.isdir(d):
            continue
        metadata = _load_runtime_metadata(sid)
        runtime = _runtime_status(sid)
        socket_candidates = [
            f"{d}/api.sock",
            f"{d}/api-resume.sock",
        ]
        runtime_socket = str(runtime.get("socket", ""))
        if runtime_socket and runtime_socket not in socket_candidates:
            socket_candidates.insert(0, runtime_socket)
        # create 用 api.sock,resume 用 api-resume.sock —— 依次探测
        for sock in socket_candidates:
            if not os.path.exists(sock):
                continue
            if not _wait_sock(sock, timeout=1.0):
                continue
            # socket 通 → FC 存活,查其真实运行状态(FC: GET / 返回 InstanceInfo)
            try:
                info  = _fc(sock, "GET", "/")
                state = "running" if info.get("state") == "Running" else "paused"
            except Exception:
                state = "running"  # 探不到状态但 socket 通,保守当 running
            recovered_pid = (
                int(runtime.get("pid", 0) or 0)
                or _legacy_vmm_pid(sock)
            )
            socket_name = os.path.basename(sock)
            if socket_name in {"api.sock", "api-resume.sock"}:
                _link_runtime_socket(sid, socket_name, sock, replace=False)
            _adopt_pinning(sid, recovered_pid)
            # 旧版本按快照内容建的 v.sock symlink:恢复时不删(VMM 未经证明已停),
            # exec 一律拒绝跟随 symlink;resume 在停止证明之后才会清理它。
            # 归属迁移会读写账本/记日志,必须在 _LOCK 之外完成(_LOCK 不可重入)。
            recovered_owned_dirs = _recovered_owned_dirs(d)
            with _LOCK:
                _VMS[sid] = {
                    "state": state,
                    "pid":   recovered_pid,
                    "sock":  sock,
                    # Never guess another VM's tap after restart. New
                    # host-systemd runtimes always persist these fields; a
                    # legacy/corrupt record leaves them empty so destroy may
                    # leak one tap but cannot delete a neighbour's interface.
                    "tap": str(metadata.get("tap", "")),
                    "tap_idx": int(metadata.get("tap_idx", 0) or 0),
                    "ip": str(metadata.get("ip", "")),
                    "vcpus": int(metadata.get("vcpus", 0) or 0),
                    "dir":   d,
                    "runtime_unit": (
                        str(runtime.get("unit", ""))
                        if runtime.get("active") else ""
                    ),
                    # Warm-claimed VMs own their snapshot source directory.
                    # Recover it from runtime.json so a later destroy still
                    # removes all locally-owned state after restart.
                    "owned_dirs": recovered_owned_dirs,
                    # socket 通但 helper 没报 active(deactivating / 状态不明):
                    # 先不当真,resume 时用新的状态核对(_reconcile_recovered_entry)。
                    **({"recovered_unverified": True}
                       if VMM_LAUNCH_MODE == "host-systemd"
                       and runtime.get("active_state") != "active" else {}),
                }
            pending = metadata.get("suspend_pending_stop")
            if pending:
                with _LOCK:
                    entry = _VMS.get(sid)
                    if entry is not None:
                        entry["state"] = "suspending"
                        entry["suspend_pending_stop"] = str(pending)
                        meta = metadata.get("suspend_pending_meta") or ["diff", 0.0]
                        entry["suspend_pending_meta"] = (str(meta[0]), float(meta[1]))
            recovered += 1
            break
        else:
            # 没有存活的 API socket,但上次 suspend 已把快照定稿、只差"停止确认":VMM 多半已经退出。
            # 仍要重建条目,让重试 suspend 走"只停止 / 确认 / 删 tap"收尾,而不是 KeyError。
            pending = metadata.get("suspend_pending_stop")
            if pending:
                meta = metadata.get("suspend_pending_meta") or ["diff", 0.0]
                with _LOCK:
                    _VMS[sid] = {
                        "state": "suspending", "pid": 0, "sock": str(runtime.get("socket", "")),
                        "tap": str(metadata.get("tap", "")),
                        "tap_idx": int(metadata.get("tap_idx", 0) or 0),
                        "ip": str(metadata.get("ip", "")),
                        "vcpus": int(metadata.get("vcpus", 0) or 0), "dir": d,
                        "runtime_unit": str(metadata.get("runtime_unit", "")),
                        "owned_dirs": _node_owned_dirs(sid),
                        "suspend_pending_stop": str(pending),
                        "suspend_pending_meta": (str(meta[0]), float(meta[1])),
                    }
                recovered += 1
    return recovered

# ---------- Spot 回收信号监听 → 疏散(Block 1) ----------

def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _imds_token() -> str | None:
    """取 IMDSv2 token(PUT /latest/api/token)。IMDSv1 环境失败返回 None 仍可继续。"""
    try:
        req = urllib.request.Request(
            f"{IMDS_BASE}/latest/api/token", method="PUT",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
        with urllib.request.urlopen(req, timeout=1) as r:
            return r.read().decode()
    except Exception:
        return None


def _imds_get(path: str, token: str | None) -> tuple[int, str]:
    headers = {"X-aws-ec2-metadata-token": token} if token else {}
    try:
        req = urllib.request.Request(f"{IMDS_BASE}{path}", headers=headers)
        with urllib.request.urlopen(req, timeout=1) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, ""      # 正常无信号时 spot/instance-action 返回 404
    except Exception:
        return 0, ""           # IMDS 不可达(本地/非 EC2)


def _metadata_value(path: str) -> str:
    token = _imds_token()
    status, body = _imds_get(path, token)
    return (body or "").strip() if status == 200 else ""


def _instance_id() -> str:
    global _INSTANCE_ID_CACHE
    if not _INSTANCE_ID_CACHE:
        _INSTANCE_ID_CACHE = _metadata_value(
            "/latest/meta-data/instance-id"
        )
    return _INSTANCE_ID_CACHE


def _availability_zone() -> str:
    global _AZ_CACHE
    if not _AZ_CACHE:
        _AZ_CACHE = _metadata_value(
            "/latest/meta-data/placement/availability-zone"
        )
    return _AZ_CACHE


def _normalize_volume_id(raw: str) -> str:
    value = (raw or "").strip().lower().replace(" ", "")
    if not value:
        return ""
    if value.startswith("vol-"):
        return value
    if value.startswith("vol") and len(value) > 3:
        return f"vol-{value[3:]}"
    return ""


def _fetch_node_object() -> dict:
    """Read this pod's Kubernetes Node object through the in-cluster API."""
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
    port = os.environ.get("KUBERNETES_SERVICE_PORT_HTTPS", "443")
    if not host or not NODE_ID:
        raise RuntimeError("Kubernetes service address or NODE_ID is missing")
    token_path = os.path.join(K8S_SERVICE_ACCOUNT_DIR, "token")
    ca_path = os.path.join(K8S_SERVICE_ACCOUNT_DIR, "ca.crt")
    with open(token_path, encoding="utf-8") as token_file:
        token = token_file.read().strip()
    request = urllib.request.Request(
        f"https://{host}:{port}/api/v1/nodes/{quote(NODE_ID, safe='')}",
        headers={"Authorization": f"Bearer {token}"},
    )
    context = ssl.create_default_context(cafile=ca_path)
    with urllib.request.urlopen(
        request, timeout=2, context=context
    ) as response:
        payload = json.loads(response.read().decode())
    if not isinstance(payload, dict):
        raise RuntimeError("Kubernetes Node response is not an object")
    return payload


def _fetch_node_labels() -> dict[str, str]:
    """Read this pod's Kubernetes Node labels through the in-cluster API."""
    payload = _fetch_node_object()
    labels = payload.get("metadata", {}).get("labels", {})
    return {
        str(key): str(value)
        for key, value in labels.items()
    }


def _node_recovery_identity(
    force: bool = False,
) -> tuple[str, str, bool]:
    """Resolve role/group from Node labels, retaining the last good result.

    Downward API metadata.labels refers to Pod labels, not Node labels. A
    failed first lookup is therefore reported as unresolved instead of
    guessing that a root-only standby is active.
    """
    now = time.monotonic()
    with _NODE_RECOVERY_IDENTITY_LOCK:
        cached = dict(_NODE_RECOVERY_IDENTITY_CACHE)
    if (
        not force
        and bool(cached.get("resolved"))
        and now - float(cached.get("fetched_at", 0.0))
        < NODE_LABEL_REFRESH_S
    ):
        return (
            str(cached.get("role", "")),
            str(cached.get("group", "")),
            True,
        )
    try:
        labels = _fetch_node_labels()
        role = (
            labels.get("sandbox.memorion.ai/recovery-role")
            or NODE_RECOVERY_ROLE
            or "active"
        ).strip().lower()
        if role not in {"active", "standby"}:
            raise RuntimeError(f"invalid recovery role label: {role!r}")
        group = (
            labels.get("sandbox.memorion.ai/recovery-group")
            or NODE_RECOVERY_GROUP
        ).strip()
        resolved = {
            "role": role,
            "group": group,
            "resolved": True,
            "fetched_at": now,
        }
        with _NODE_RECOVERY_IDENTITY_LOCK:
            _NODE_RECOVERY_IDENTITY_CACHE.update(resolved)
        return role, group, True
    except Exception:
        if bool(cached.get("resolved")):
            return (
                str(cached.get("role", "")),
                str(cached.get("group", "")),
                True,
            )
        if NODE_RECOVERY_ROLE in {"active", "standby"}:
            return NODE_RECOVERY_ROLE, NODE_RECOVERY_GROUP, True
        return "unknown", "", False


def _configured_recovery_role() -> str:
    role, _, _ = _node_recovery_identity()
    return role


def _findmnt_field(target: str, field: str) -> str:
    try:
        return subprocess.run(
            ["findmnt", "-n", "-o", field, "--target", target],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except Exception:
        return ""


def _state_volume_device(volume_id: str = "") -> str:
    """Return the local NVMe device backing the state volume.

    Nitro exposes EBS volumes as NVMe devices and the requested /dev/sdf name
    is not stable. Match by EBS serial first; otherwise inspect the mounted
    filesystem. ``/opt/sbx`` is a hostPath on the host root filesystem, so its
    device identity is a stable baseline: an empty standby has the same
    MAJ:MIN for ``/var/lib/sbx`` and ``/opt/sbx``; a recovered standby has a
    distinct state-EBS MAJ:MIN even after the node-agent Pod restarts.
    """
    target = _normalize_volume_id(volume_id)
    if target:
        compact = target.replace("-", "")
        wanted = {
            f"nvme-Amazon_Elastic_Block_Store_{compact}",
            f"nvme-Amazon_Elastic_Block_Store_{target}",
        }
        # 只用目录里真实存在的条目名拼路径,不把请求里的 volume_id 拼进文件系统路径
        by_id = "/dev/disk/by-id"
        try:
            entries = sorted(os.listdir(by_id))
        except OSError:
            entries = []
        for entry in entries:
            if entry in wanted:
                return os.path.realpath(os.path.join(by_id, entry))
        try:
            out = subprocess.run(
                ["lsblk", "-ndo", "PATH,SERIAL"],
                check=True, capture_output=True, text=True,
            ).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2 and _normalize_volume_id(parts[-1]) == target:
                    return parts[0]
        except Exception:
            return ""

    source = _findmnt_field(SBX_BASE, "SOURCE")
    state_device_id = _findmnt_field(SBX_BASE, "MAJ:MIN")
    root_device_id = _findmnt_field(ROOTFS_DIR, "MAJ:MIN")
    if (
        not source.startswith("/dev/")
        or not state_device_id
        or not root_device_id
        or state_device_id == root_device_id
    ):
        return ""
    # Bind-mounted root paths can be rendered as
    # /dev/nvme0n1p1[/var/lib/sbx]. Strip the optional bind suffix before
    # resolving the device path.
    return os.path.realpath(source.split("[", 1)[0])


def _state_volume_id() -> str:
    global _STATE_VOLUME_CACHE
    if STATE_VOLUME_ID_OVERRIDE:
        return _normalize_volume_id(STATE_VOLUME_ID_OVERRIDE)
    if _STATE_VOLUME_CACHE:
        return _STATE_VOLUME_CACHE
    device = _state_volume_device()
    if not device:
        return ""
    try:
        serial = subprocess.run(
            ["lsblk", "-ndo", "SERIAL", device],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        _STATE_VOLUME_CACHE = _normalize_volume_id(serial)
    except Exception:
        _STATE_VOLUME_CACHE = ""
    return _STATE_VOLUME_CACHE


def _effective_recovery_role(configured: str) -> str:
    # A standby becomes an active recovery node as soon as a state EBS is
    # mounted. The Kubernetes label can stay immutable; heartbeat reflects the
    # real role used for placement and atomic standby claiming.
    attached_state_volume = (
        _normalize_volume_id(STATE_VOLUME_ID_OVERRIDE)
        or _STATE_VOLUME_CACHE
    )
    if configured == "standby" and attached_state_volume:
        return "active"
    return configured


def _recovery_role() -> str:
    _state_volume_id()
    return _effective_recovery_role(_configured_recovery_role())


def op_recovery_mount(body: dict) -> dict:
    """Mount an attached, pre-existing state EBS on a warm standby.

    EC2 attachment is performed by the control-plane IRSA role. This privileged
    hostNetwork/hostPID DaemonSet only discovers the Nitro NVMe device by EBS
    serial and mounts it at the canonical path required by Firecracker
    snapshots. mountPropagation=Bidirectional makes the host see the mount.
    """
    global _STATE_VOLUME_CACHE
    volume_id = _normalize_volume_id(str(body.get("volume_id", "")))
    if not volume_id:
        raise ValueError("volume_id is required")

    timeout_s = max(1, min(180, int(body.get("timeout_s", 90))))
    deadline = time.monotonic() + timeout_s
    device = ""
    while time.monotonic() < deadline:
        device = _state_volume_device(volume_id)
        if device:
            break
        time.sleep(1)  # nosemgrep: arbitrary-sleep -- wait Nitro device attach
    if not device:
        raise TimeoutError(f"attached device for {volume_id} not found")

    try:
        mounted_source = subprocess.run(
            ["findmnt", "-n", "-o", "SOURCE", "--target", SBX_BASE],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    except Exception:
        mounted_source = ""
    # 同一卷重入(上一轮迁回已 mount、部分沙盒已在本机 resume)是幂等的:驻留的正是这块卷上的沙盒。
    if mounted_source and os.path.realpath(mounted_source) == os.path.realpath(device):
        _STATE_VOLUME_CACHE = volume_id
        return {
            "mounted": True,
            "already_mounted": True,
            "volume_id": volume_id,
            "device": device,
            "sandbox_dirs": sorted(os.listdir(SBX_BASE)),
            "tap_reservations_recovered": _recover_tap_reservations(),
        }

    # 挂一块新卷:本机不得有驻留沙盒(否则两块卷的沙盒混在同一 SBX_BASE 下)。
    with _LOCK:
        resident = sorted(_VMS)
    if resident:
        raise RuntimeError(
            "standby has resident sandboxes and cannot take over volume: "
            f"{resident}"
        )
    os.makedirs(SBX_BASE, exist_ok=True)
    subprocess.run(["sync"], check=False)
    # Production asks host systemd to own the mount, so it survives Pod and
    # mount-namespace replacement and is correct after a host reboot.
    if VMM_LAUNCH_MODE == "host-systemd":
        _host_control(
            HOST_STATE_CTL,
            ["mount", "--device", device],
            timeout=30,
        )
    else:
        # Local/test compatibility path.
        subprocess.run(
            ["mount", "-t", "xfs", "-o", "noatime,nouuid", device, SBX_BASE],
            check=True, capture_output=True, text=True,
        )
    subprocess.run(["sync"], check=False)
    _STATE_VOLUME_CACHE = volume_id
    return {
        "mounted": True,
        "already_mounted": False,
        "volume_id": volume_id,
        "device": device,
        "sandbox_dirs": sorted(os.listdir(SBX_BASE)),
        # 接管来的 suspended 沙盒 guest IP 固化在快照里:mount 后立即预留,防止被新分配抢走。
        "tap_reservations_recovered": _recover_tap_reservations(),
    }


def op_recovery_unmount(body: dict) -> dict:
    """Quiesce and unmount the current state EBS for a controlled handoff."""
    global _STATE_VOLUME_CACHE
    requested_volume = _normalize_volume_id(
        str(body.get("volume_id", ""))
    )
    current_volume = _state_volume_id()
    if requested_volume and current_volume and requested_volume != current_volume:
        raise RuntimeError(
            f"mounted state volume is {current_volume}, not {requested_volume}"
        )

    with _LOCK:
        running = sorted(
            sid for sid, vm in _VMS.items()
            if vm.get("state") not in {"suspended", "stopped"}
        )
    if running:
        raise RuntimeError(
            "state volume still has running sandboxes: "
            f"{running}"
        )
    if not current_volume:
        return {
            "unmounted": True,
            "already_unmounted": True,
            "volume_id": requested_volume,
        }

    device = _state_volume_device(current_volume)
    if not device:
        raise RuntimeError(
            f"device for mounted state volume {current_volume} not found"
        )
    subprocess.run(["sync"], check=False)
    if VMM_LAUNCH_MODE == "host-systemd":
        result = _host_control(
            HOST_STATE_CTL,
            ["unmount", "--device", device],
            timeout=30,
        )
    else:
        subprocess.run(
            ["umount", SBX_BASE],
            check=True,
            capture_output=True,
            text=True,
        )
        result = {"unmounted": True, "already_unmounted": False}
    with _LOCK:
        # Suspended entries have no VMM process and their durable state is now
        # moving with the EBS. They will be reconstructed on the target.
        _VMS.clear()
    # 它们的 tap/子网预留随卷离开本节点(目标节点 mount 后从 runtime.json 重建)。
    with _TAP_ADDR_LOCK:
        _TAP_RESERVATIONS.clear()
        # 隔离标记(tap-quarantine.json)随卷走,目标节点 mount 后重建;本机内存态一并清掉。
        _TAP_QUARANTINE.clear()
        _TAP_QUARANTINE_DIRS.clear()
    _STATE_VOLUME_CACHE = ""
    return {
        **result,
        "volume_id": current_volume,
        "device": device,
    }


# ---------- 节点池归属(M2:受保护池 / 抢占池分离)----------
# 每个节点属于一个"池":
#   spot      —— 抢占实例,随时可能被回收。空闲/可疏散的沙盒优先放这里(便宜)。
#   protected —— on-demand 实例,不会被回收。活跃/交互中的沙盒放这里,避免抢占中断。
# 归属【单次探测缓存】:先看显式覆盖 NODE_POOL(便于本地/测试),否则查 IMDS
# instance-life-cycle("spot" → spot 池;"on-demand"/其它 → protected 池)。
# IMDS 不可达(非 EC2 本地)默认 protected —— 宁可当"不会被回收"避免误疏散。
_POOL_CACHE: str | None = None


def _detect_pool() -> str:
    """探测本节点池归属并缓存。返回 "spot" 或 "protected"。"""
    global _POOL_CACHE
    if _POOL_CACHE is not None:
        return _POOL_CACHE
    override = os.environ.get("NODE_POOL", "").strip().lower()
    if override in ("spot", "protected"):
        _POOL_CACHE = override
        return _POOL_CACHE
    try:
        token = _imds_token()
        st, body = _imds_get("/latest/meta-data/instance-life-cycle", token)
        life = (body or "").strip().lower()
        _POOL_CACHE = "spot" if (st == 200 and life == "spot") else "protected"
    except Exception:
        _POOL_CACHE = "protected"   # 探不到:保守当不可回收
    return _POOL_CACHE


def _check_reclaim_signal() -> dict | None:
    """
    检查 spot 回收信号,返回信号 dict 或 None。
    - 测试注入(_RECLAIM_STATE['injected'])优先 —— EKS 托管节点非 spot,真 ITN 不会触发,
      故用 POST /reclaim/simulate 注入来验证检测→决策链路。
    - spot/instance-action:硬通知(~120s 明确终止)。
    - events/recommendations/rebalance:软通知(更早的再平衡预警)。
    """
    inj = _RECLAIM_STATE.get("injected")
    if inj:
        return inj
    token = _imds_token()
    st, body = _imds_get("/latest/meta-data/spot/instance-action", token)
    if st == 200 and body:
        try:
            info = json.loads(body)
        except Exception:
            info = {"raw": body}
        return {"type": "spot-termination", **info}
    st, body = _imds_get("/latest/meta-data/events/recommendations/rebalance", token)
    if st == 200 and body:
        try:
            info = json.loads(body)
        except Exception:
            info = {"raw": body}
        return {"type": "rebalance-recommendation", **info}
    return None


def _local_running_vms() -> list[str]:
    # suspending:快照已定稿、guest 已暂停但停止未确认;疏散时它同样要被收尾(重试只做"停止 + 确认")。
    with _LOCK:
        return [sid for sid, vm in _VMS.items() if vm.get("state") in ("running", "suspending")]


def _has_local_sandbox_state() -> bool:
    """Return whether the state EBS contains any managed sandbox directory."""
    try:
        return any(
            entry.is_dir(follow_symlinks=False)
            and _VMM_ID_RE.fullmatch(entry.name)
            and _managed_sandbox_dir(entry.path)
            for entry in os.scandir(SBX_BASE)
        )
    except OSError:
        return False


def _dynamodb_attr(value) -> dict:
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, (int, float)):
        return {"N": str(value)}
    return {"S": str(value)}


def _update_sandbox_recovery(sid: str, fields: dict) -> tuple[bool, str]:
    """Best-effort durable progress journal for the 120s reclaim path.

    Snapshot persistence must continue even if DynamoDB is briefly
    unavailable, so callers record the error but never fail the local
    checkpoint solely because the journal write failed.
    """
    if not SANDBOXES_TABLE:
        return False, "DYNAMODB_TABLE is empty"
    names = {"#id": "id"}
    values: dict[str, dict] = {}
    sets: list[str] = []
    for idx, (key, value) in enumerate(fields.items()):
        name = f"#f{idx}"
        token = f":v{idx}"
        names[name] = key
        values[token] = _dynamodb_attr(value)
        sets.append(f"{name}={token}")
    try:
        subprocess.run(
            [
                "aws", "dynamodb", "update-item",
                "--table-name", SANDBOXES_TABLE,
                "--region", AWS_REGION,
                "--key", json.dumps({"id": {"S": sid}}),
                "--update-expression", "SET " + ", ".join(sets),
                "--condition-expression", "attribute_exists(#id)",
                "--expression-attribute-names", json.dumps(names),
                "--expression-attribute-values", json.dumps(values),
            ],
            check=True, capture_output=True, text=True, timeout=10,
        )
        return True, ""
    except Exception as exc:
        return False, str(exc)[:512]


def _signal_deadline(signal: dict) -> tuple[datetime, datetime]:
    """Return (termination_deadline, checkpoint_deadline).

    EC2 interruption notices normally include the future termination time.
    Rebalance recommendations and local simulations may not, so those receive
    the configured 120-second budget from detection.
    """
    now = datetime.now(timezone.utc)
    termination = now + timedelta(seconds=RECLAIM_BUDGET_S)
    raw = str(signal.get("time", "")).strip()
    if raw:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            # Ignore stale injection timestamps and implausibly distant times.
            if now + timedelta(seconds=5) < parsed < now + timedelta(hours=1):
                termination = parsed
        except ValueError:
            pass
    checkpoint = termination - timedelta(seconds=RECLAIM_COMMIT_RESERVE_S)
    return termination, max(checkpoint, now + timedelta(seconds=1))


def _preserve_state_volume() -> dict:
    """Make the state EBS survive this instance's imminent termination.

    State disks are normally DeleteOnTermination=true so failed bootstrap and
    ordinary unhealthy-node replacement cannot leak expensive orphan volumes.
    The Spot critical path flips only the current state attachment to false
    before checkpoint I/O starts, then verifies the EC2 attachment setting.
    """
    instance_id = _instance_id()
    volume_id = _state_volume_id()
    if not instance_id or not volume_id:
        raise RuntimeError(
            "cannot preserve state volume without instance_id and volume_id"
        )

    described = subprocess.run(
        [
            "aws", "ec2", "describe-volumes",
            "--region", AWS_REGION,
            "--volume-ids", volume_id,
            "--output", "json",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(described.stdout or "{}")
    attachments = (
        (payload.get("Volumes") or [{}])[0].get("Attachments") or []
    )
    attachment = next(
        (
            item for item in attachments
            if item.get("InstanceId") == instance_id
        ),
        None,
    )
    if not attachment or not attachment.get("Device"):
        raise RuntimeError(
            f"{volume_id} is not attached to {instance_id}"
        )
    device = str(attachment["Device"])
    subprocess.run(
        [
            "aws", "ec2", "modify-instance-attribute",
            "--region", AWS_REGION,
            "--instance-id", instance_id,
            "--block-device-mappings",
            json.dumps([{
                "DeviceName": device,
                "Ebs": {"DeleteOnTermination": False},
            }]),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    verified = subprocess.run(
        [
            "aws", "ec2", "describe-instances",
            "--region", AWS_REGION,
            "--instance-ids", instance_id,
            "--output", "json",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    instances = [
        item
        for reservation in (
            json.loads(verified.stdout or "{}").get("Reservations") or []
        )
        for item in reservation.get("Instances") or []
    ]
    mappings = instances[0].get("BlockDeviceMappings") if instances else []
    mapping = next(
        (
            item for item in mappings or []
            if item.get("Ebs", {}).get("VolumeId") == volume_id
        ),
        None,
    )
    if (
        not mapping
        or mapping.get("Ebs", {}).get("DeleteOnTermination") is not False
    ):
        raise RuntimeError(
            f"failed to verify DeleteOnTermination=false for {volume_id}"
        )
    return {
        "preserved": True,
        "instance_id": instance_id,
        "volume_id": volume_id,
        "device": device,
    }


def _checkpoint_one(
    sid: str,
    *,
    session_id: str,
    signal: dict,
    termination_deadline: datetime,
    checkpoint_deadline: datetime,
    expected_count: int,
    monotonic_deadline: float,
) -> dict:
    started = time.monotonic()
    common = {
        "recovery_session_id": session_id,
        "recovery_source_node": NODE_ID,
        "recovery_source_instance_id": _instance_id(),
        "recovery_source_volume_id": _state_volume_id(),
        "recovery_az": _availability_zone(),
        "recovery_expected_count": expected_count,
        "interruption_type": signal.get("type", "spot-termination"),
        "interruption_detected_at": _now_iso(),
        "recovery_deadline_at": termination_deadline.isoformat(),
        "recovery_checkpoint_only": bool(
            signal.get("checkpoint_only", False)
        ),
    }
    journal_errors: list[str] = []
    ok, error = _update_sandbox_recovery(
        sid,
        {
            **common,
            "state": "checkpointing",
            "recovery_phase": "checkpointing",
            "recovery_error": "",
            "updated_at": _now_iso(),
        },
    )
    if not ok:
        journal_errors.append(error)

    try:
        remaining = monotonic_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("checkpoint deadline exhausted before start")
        with _vm_operation_lock(sid), _vm_lifecycle(sid):
            info = op_suspend({
                "id": sid,
                "snapshot_local_path": f"{SBX_BASE}/{sid}/snap",
                "snapshot_timeout_s": max(1, int(remaining)),
                # Spot critical path is EBS-only. Cross-AZ S3 replication is
                # asynchronous and must not consume the 120-second window.
                "upload_s3": False,
                "s3_prefix": "",
            }, reclaim_checkpoint=True)
        elapsed = time.monotonic() - started
        completed_at = _now_iso()
        fields = {
            **common,
            **info,
            "state": "checkpointed",
            "recovery_phase": "checkpointed",
            "checkpoint_completed_at": completed_at,
            "checkpoint_elapsed_s": round(elapsed, 3),
            "updated_at": completed_at,
        }
        ok, error = _update_sandbox_recovery(sid, fields)
        if not ok:
            journal_errors.append(error)
        return {
            "id": sid,
            "ok": True,
            "elapsed_s": round(elapsed, 3),
            "actual_bytes": int(info.get("mem_actual_bytes", 0) or 0),
            "snapshot_type": info.get("snapshot_type", ""),
            "journal_errors": journal_errors,
        }
    except Exception as exc:
        elapsed = time.monotonic() - started
        message = str(exc)[:1024]
        ok, error = _update_sandbox_recovery(
            sid,
            {
                **common,
                "state": "recovery_failed",
                "recovery_phase": "checkpoint_failed",
                "recovery_error": message,
                "checkpoint_elapsed_s": round(elapsed, 3),
                "updated_at": _now_iso(),
            },
        )
        if not ok:
            journal_errors.append(error)
        return {
            "id": sid,
            "ok": False,
            "elapsed_s": round(elapsed, 3),
            "error": message,
            "journal_errors": journal_errors,
        }


def _evacuate_local(signal: dict) -> dict:
    """
    收到回收信号 → 疏散本节点所有 running 沙盒。
    - DRY-RUN(默认):只算并记录疏散计划,不真打快照。
    - REAL(RECLAIM_AUTO_EVACUATE=1):对每个本地 running VM 打 Diff 快照到持久 EBS
      (方案C,不传 S3)。状态回写 DynamoDB 由控制面 reconcile 感知(节点消失→
      needs_reschedule),编排层跨机拉起见 Block 2(尚未实现)。
    """
    import sys
    sids = _local_running_vms()
    session_id = uuid.uuid4().hex
    termination_deadline, checkpoint_deadline = _signal_deadline(signal)
    budget_s = max(
        1.0,
        (checkpoint_deadline - datetime.now(timezone.utc)).total_seconds(),
    )
    monotonic_deadline = time.monotonic() + budget_s
    # 疏散耗时粗估:历史满载约 1.3GB/个 Diff；实际验收以结果中的
    # total_actual_bytes / wall_clock 为准，不再把该估算当成功判据。
    est_s = round(len(sids) * 1.3 + 20, 1)
    mode  = "REAL" if RECLAIM_AUTO_EVACUATE else "DRY-RUN"
    plan  = {
        "session_id": session_id,
        "node": NODE_ID,
        "instance_id": _instance_id(),
        "availability_zone": _availability_zone(),
        "state_volume_id": _state_volume_id(),
        "signal": signal,
        "count": len(sids),
        "sandboxes": sids,
        "est_evac_s": est_s,
        "mode": mode,
        "phase": "detected",
        "termination_deadline": termination_deadline.isoformat(),
        "checkpoint_deadline": checkpoint_deadline.isoformat(),
        "snapshot_concurrency": min(
            RECLAIM_SNAPSHOT_CONCURRENCY, max(1, len(sids))
        ),
    }
    _RECLAIM_STATE.update({"detected": True, "signal": signal,
                           "at": _now_iso(), "plan": plan})
    print(f"[reclaim] SIGNAL={signal.get('type')} → evacuate {len(sids)} sandboxes "
          f"on {NODE_ID} (mode={mode}, est~{est_s}s): {sids}",
          file=sys.stderr, flush=True)
    if not RECLAIM_AUTO_EVACUATE:
        print("[reclaim] DRY-RUN: 不实际疏散。设 RECLAIM_AUTO_EVACUATE=1 开启真疏散。",
              file=sys.stderr, flush=True)
        return plan

    checkpoint_only = bool(signal.get("checkpoint_only", False))
    if not sids and not checkpoint_only and not _has_local_sandbox_state():
        # An empty replacement/test node has no state worth retaining. Keep
        # DeleteOnTermination=true so a no-work interruption cannot leak EBS.
        plan.update({
            "phase": "checkpointed",
            "volume_preservation": {
                "preserved": False,
                "skipped": True,
                "reason": "no local sandbox state",
                "elapsed_s": 0.0,
            },
            "completed": 0,
            "evacuated_ok": 0,
            "failed": 0,
            "wall_clock_s": 0.0,
            "total_actual_bytes": 0,
            "effective_write_mib_s": 0,
            "results": [],
        })
        _RECLAIM_STATE["evacuated"] = True
        return plan

    preserve_started = time.monotonic()
    if checkpoint_only:
        plan["volume_preservation"] = {
            "preserved": False,
            "skipped": True,
            "reason": "checkpoint-only benchmark",
            "elapsed_s": 0.0,
        }
    else:
        try:
            plan["volume_preservation"] = {
                **_preserve_state_volume(),
                "elapsed_s": round(
                    time.monotonic() - preserve_started,
                    3,
                ),
            }
        except Exception as exc:
            message = str(exc)[:1024]
            plan["volume_preservation"] = {
                "preserved": False,
                "error": message,
                "elapsed_s": round(
                    time.monotonic() - preserve_started,
                    3,
                ),
            }
            print(
                "[reclaim] failed to preserve state EBS before termination: "
                f"{exc}",
                file=sys.stderr,
                flush=True,
            )
            results = []
            for sid in sids:
                journal_errors: list[str] = []
                ok, error = _update_sandbox_recovery(
                    sid,
                    {
                        "recovery_session_id": session_id,
                        "recovery_source_node": NODE_ID,
                        "recovery_source_instance_id": _instance_id(),
                        "recovery_source_volume_id": _state_volume_id(),
                        "recovery_az": _availability_zone(),
                        "recovery_expected_count": len(sids),
                        "interruption_type": signal.get(
                            "type", "spot-termination"
                        ),
                        "interruption_detected_at": _now_iso(),
                        "recovery_deadline_at": (
                            termination_deadline.isoformat()
                        ),
                        "recovery_checkpoint_only": False,
                        "state": "recovery_failed",
                        "recovery_phase": "volume_preservation_failed",
                        "recovery_error": message,
                        "updated_at": _now_iso(),
                    },
                )
                if not ok:
                    journal_errors.append(error)
                results.append({
                    "id": sid,
                    "ok": False,
                    "error": message,
                    "journal_errors": journal_errors,
                })
            plan.update({
                "phase": "volume_preservation_failed",
                "completed": len(results),
                "evacuated_ok": 0,
                "failed": len(results),
                "wall_clock_s": 0.0,
                "total_actual_bytes": 0,
                "effective_write_mib_s": 0,
                "results": results,
            })
            _RECLAIM_STATE["evacuated"] = False
            return plan

    # REAL 疏散:并发打 Diff 快照以吃满单卷/实例 EBS 带宽。并发度只改变
    # 饱和速度，不能突破实例 EBS 上限；因此必须同时记录真实写入量和墙钟。
    wall_started = time.monotonic()
    plan["phase"] = "checkpointing"
    results: list[dict] = []
    workers = min(RECLAIM_SNAPSHOT_CONCURRENCY, max(1, len(sids)))
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="reclaim-snapshot"
    ) as executor:
        futures = [
            executor.submit(
                _checkpoint_one,
                sid,
                session_id=session_id,
                signal=signal,
                termination_deadline=termination_deadline,
                checkpoint_deadline=checkpoint_deadline,
                expected_count=len(sids),
                monotonic_deadline=monotonic_deadline,
            )
            for sid in sids
        ]
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            plan["completed"] = len(results)
            plan["evacuated_ok"] = sum(1 for item in results if item["ok"])
            plan["failed"] = len(results) - plan["evacuated_ok"]

    wall_s = time.monotonic() - wall_started
    ok = sum(1 for item in results if item["ok"])
    total_actual = sum(int(item.get("actual_bytes", 0)) for item in results)
    plan.update({
        "phase": "checkpointed" if ok == len(sids) else "partial",
        "evacuated_ok": ok,
        "failed": len(sids) - ok,
        "wall_clock_s": round(wall_s, 3),
        "total_actual_bytes": total_actual,
        "effective_write_mib_s": round(
            total_actual / 1024 / 1024 / wall_s, 3
        ) if wall_s > 0 else 0,
        "results": sorted(results, key=lambda item: item["id"]),
    })
    _RECLAIM_STATE["evacuated"] = ok == len(sids)
    print(
        f"[reclaim] REAL evacuation done: {ok}/{len(sids)} "
        f"wall={wall_s:.3f}s actual={total_actual}B",
        file=sys.stderr,
        flush=True,
    )
    return plan


def start_reclaim_watch_loop() -> None:
    """后台轮询 IMDS 回收信号;检出一次即疏散(去重:同一检测只触发一次)。"""
    if not RECLAIM_WATCH:
        return
    import sys

    def _loop():
        while True:
            try:
                sig = _check_reclaim_signal()
                if sig and not _RECLAIM_STATE.get("detected"):
                    _evacuate_local(sig)
            except Exception as e:
                print(f"[reclaim] watch error: {e}", file=sys.stderr, flush=True)
            time.sleep(RECLAIM_POLL_S)  # nosemgrep: arbitrary-sleep -- 回收信号轮询周期

    threading.Thread(target=_loop, daemon=True).start()


# ---------- 入站反代(端口暴露)----------
# guest IP(172.18.{tap_idx}.2)只在本 metal 节点本地可达(tap /30 子网),集群其它 pod
# 路由不到。故由控制面 sandbox-proxy 把请求先转到本节点 node-agent(hostNetwork,能访问
# 本机 tap 网段),再由这里应用层反代进 guest 的目标端口。
# 用应用层反代而非 iptables DNAT:无需管理宿主端口分配 → 天然支持"多沙盒同一内部端口"
# (两个 guest 各自 172.18.A.2:80 / 172.18.B.2:80,靠 sid 区分,不抢宿主端口)。

def _guest_target_for(sid: str) -> tuple[str, str] | None:
    """查本节点 running 沙盒的 (guest IP, tap 设备名);不存在/非 running/无法确定 tap 返回 None。

    反代必须绑定到该沙盒自己的 tap 设备(见 _connect_guest),不能只靠 IP 路由:
    即便将来出现重复 /30,流量也不会被内核路由进别的租户的 tap。
    recover 回来的旧元数据可能没记 tap 名:仅当 fctap{tap_idx} 的地址与记录的 IP 一致时才采用。"""
    with _LOCK:
        vm = _VMS.get(sid)
        if not vm or vm.get("state") != "running" or not vm.get("ip"):
            return None
        vm = dict(vm)
    tap = _vm_tap(vm)
    return (str(vm["ip"]), tap) if tap else None


def _connect_guest(guest_ip: str, port: int, tap: str, timeout: float) -> socket.socket:
    """向 guest 建 TCP 连接,并用 SO_BINDTODEVICE 强制只从该沙盒的 tap 出去(见 guest_relay)。
    tap 为空 → 拒绝(fail closed),绝不退化成纯 IP 路由。"""
    return guest_relay.connect(guest_ip, port, tap, timeout)


class _GuestHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection,连接时绑定到沙盒自己的 tap 设备。"""

    def __init__(self, host: str, port: int, tap: str, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._tap = tap

    def connect(self) -> None:
        self.sock = _connect_guest(self.host, self.port, self._tap, self.timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


def _raw_tunnel(a: socket.socket, b: socket.socket) -> None:
    """在两个已连接 socket 间双向透传字节,任一方关闭即结束。
    用于 WebSocket 等 Upgrade 连接:101 切换后是二进制帧流,代理无需理解帧,只转发字节。"""
    import select
    socks = [a, b]
    try:
        while True:
            r, _, x = select.select(socks, [], socks, 300)
            if x or not r:
                break
            for s in r:
                try:
                    data = s.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                (b if s is a else a).sendall(data)
    finally:
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


# ---------- HTTP handler ----------

# 无需鉴权的只读路由(kubelet 探针 / Prometheus 抓取 / 控制面存活探测),不含租户数据。
# 仍对 guest tap 网段拒绝。其余所有路由都要过:tap 拒绝 → CIDR 白名单 → HMAC 签名。
_PUBLIC_GET_ROUTES = frozenset({"/health", "/livez", "/readyz", "/metrics"})


def _parse_cidrs(value: str) -> list:
    """解析逗号分隔 CIDR;任一非法抛 ValueError(启动时校验,请求时视为拒绝)。"""
    import ipaddress
    return [ipaddress.ip_network(c.strip(), strict=False)
            for c in (value or "").split(",") if c.strip()]


def _ip_in(client_ip: str, cidrs: str) -> bool:
    import ipaddress
    try:
        addr = ipaddress.ip_address(client_ip)
        if getattr(addr, "ipv4_mapped", None):
            addr = addr.ipv4_mapped
        return any(addr in net for net in _parse_cidrs(cidrs))
    except ValueError:
        return False


def _check_caller_allowed(client_ip: str) -> bool:
    """来源 IP 是否在 ALLOWED_CALLER_CIDR 白名单内。白名单为空 → 拒绝(fail closed)。"""
    if not ALLOWED_CALLER_CIDR.strip():
        return False
    return _ip_in(client_ip, ALLOWED_CALLER_CIDR)


def _caller_denied(client_ip: str) -> bool:
    """来源是否属于 guest tap 网段(DENIED_CALLER_CIDR)。配置非法时按"拒绝"处理。"""
    try:
        _parse_cidrs(DENIED_CALLER_CIDR)
    except ValueError:
        return True
    return _ip_in(client_ip, DENIED_CALLER_CIDR)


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
        self._timer = threading.Timer(max(seconds, 0.0), self._fire)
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


def _strip_ws_head_headers(raw: bytes, drop: frozenset) -> bytes:
    """已校验的 101 握手(响应头 + 其后已读到的帧)→ 去掉 drop 中的头(连同其 obs-fold 续行);
    状态行、其余头(含 Upgrade / Connection / Sec-WebSocket-Accept)与其后的帧字节原样保留。"""
    end = raw.find(b"\r\n\r\n")
    lines = raw[:end].split(b"\r\n")
    out, dropping = [lines[0]], False
    for ln in lines[1:]:
        if ln[:1] in (b" ", b"\t"):
            if not dropping:
                out.append(ln)
            continue
        dropping = ln.partition(b":")[0].strip().lower().decode("latin-1") in drop
        if not dropping:
            out.append(ln)
    return b"\r\n".join(out) + raw[end:]


class _NullSock:
    """有界缓冲(spool)时给 _relay_proxy_body 的占位客户端 socket。"""

    def settimeout(self, _t) -> None:
        pass


class Handler(BaseHTTPRequestHandler):
    # 单个 socket 读写超时:防止慢速连接(slowloris)占满线程。长耗时操作(suspend 等)
    # 是服务端计算,不受影响;WebSocket 隧道走 select,空闲 300s 自行结束。
    timeout = int(os.environ.get("NODE_AGENT_SOCKET_TIMEOUT_S", "120"))

    def parse_request(self) -> bool:
        parsed = super().parse_request()
        if parsed:
            self.request_id = new_request_id(self.headers.get("X-Request-ID"))
            self._otel_span, self._otel_token = start_server_span(
                self.headers, self.command, self.path
            )
        return parsed

    def handle_one_request(self) -> None:
        started = time.monotonic()
        self._response_status = 500
        self.command = None
        self.path = None
        self._otel_span = None
        self._otel_token = None
        self._cached_request_body = None
        try:
            super().handle_one_request()
        finally:
            if getattr(self, "command", None) and getattr(self, "path", None):
                duration = time.monotonic() - started
                route = record_http(
                    self.command, self.path, self._response_status, duration
                )
                if route not in {"/livez", "/readyz", "/health", "/metrics"}:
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
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_): pass

    def _run_vm_operation(self, operation: str, fn):
        started = time.monotonic()
        result = "error"
        snapshot_type = ""
        if operation == "resume":
            FC_RESUME_INFLIGHT.inc()
        try:
            response = fn()
            result = "success"
            snapshot_type = response.get("snapshot_type", "")
            if operation == "resume":
                record_restore_mode(response.get("restore_mode", "unknown"))
                for field, stage in (
                    ("merge_time_s", "memory_merge"),
                    ("restore_time_s", "snapshot_load"),
                ):
                    if response.get(field) is not None:
                        record_resume_stage(
                            stage, result, float(response[field])
                        )
            return response
        finally:
            if operation == "resume":
                FC_RESUME_INFLIGHT.dec()
            record_fc_operation(
                operation,
                result,
                time.monotonic() - started,
                snapshot_type,
            )

    def _deny(self, code: int, reason: str, kind: str = "auth_denied",
              **extra) -> None:
        """拒绝请求并留痕(结构化日志 + node_agent_security_events_total 指标,供告警)。"""
        record_security_event(kind, reason)
        log_event(
            "warning", "node_agent_request_rejected",
            kind=kind, reason=reason,
            client_ip=self.client_address[0],
            method=self.command,
            route=normalize_route(urlparse(self.path).path),
        )
        self.close_connection = True
        error = {401: "unauthorized", 403: "forbidden"}.get(code, reason)
        self._send(code, {"error": error, **extra})

    def _authorize(self) -> bool:
        """受保护路由的准入:tap 网段 → CIDR 白名单(空=拒绝)→ HMAC 签名(读 body 之前)。"""
        client_ip = self.client_address[0]
        if _caller_denied(client_ip):
            self._deny(403, "guest_source")
            return False
        if not _check_caller_allowed(client_ip):
            self._deny(403, "caller_not_allowed")
            return False
        try:
            self._content_sha = _AUTH.verify_headers(self.headers, self.command, self.path)
        except agent_auth.AuthError as e:
            self._deny(401, e.reason)
            return False
        return True

    def _read_body(self, limit: int) -> bytes | None:
        """读请求体并比对签名里声明的 sha256。失败时已回包,返回 None。"""
        if self.headers.get("Transfer-Encoding"):
            self._deny(411, "length_required")
            return None
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = -1
        if n < 0:
            self._deny(400, "bad_content_length")
            return None
        if n > limit:
            self._deny(413, "body_too_large")
            return None
        raw = self.rfile.read(n) if n else b""
        if not agent_auth.body_matches(raw, getattr(self, "_content_sha", "")):
            self._deny(401, "body_mismatch")
            return None
        return raw

    def _protected_body(self) -> bytes | None:
        """鉴权 + 读 body(/proxy/ 与控制类路由上限不同)。失败返回 None。"""
        if not self._authorize():
            return None
        is_proxy = urlparse(self.path).path.startswith("/proxy/")
        return self._read_body(MAX_PROXY_BODY_BYTES if is_proxy else MAX_CONTROL_BODY_BYTES)

    # ---------- 入站反代:/proxy/{sid}/{port}/{rest...} → guest {ip}:{port}/{rest} ----------
    def _maybe_proxy(self, req_body: bytes) -> bool:
        """若 path 命中 /proxy/{sid}/{port}/...,反代到 guest 并返回 True;否则返回 False。"""
        parsed = urlparse(self.path)
        parts = parsed.path.strip("/").split("/")
        if len(parts) < 3 or parts[0] != "proxy":
            return False
        sid, port_s = parts[1], parts[2]
        rest = "/".join(parts[3:])
        qs = f"?{parsed.query}" if parsed.query else ""
        upstream_path = f"/{rest}{qs}"

        try:
            port = int(port_s)
        except ValueError:
            self._send(400, {"error": "bad port"}); return True

        target = _guest_target_for(sid)
        if not target:
            self._send(404, {"error": "sandbox not running on this node", "id": sid}); return True
        guest_ip, guest_tap = target

        # WebSocket / Upgrade:开原始 socket 到 guest,原样重放请求行+头,之后双向透传字节。
        if "upgrade" in self.headers.get("Connection", "").lower() and \
           self.headers.get("Upgrade", "").lower() == "websocket":
            return self._tunnel_ws(guest_ip, guest_tap, port, upstream_path)

        req_body = req_body or None

        # 透传除 hop-by-hop 与 node-agent 鉴权头外的请求头(签名不泄露给 guest)
        hop = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailers", "transfer-encoding", "upgrade", "host"}
        fwd_headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in hop and k.lower() not in agent_auth.AUTH_HEADERS
                       and k.lower() not in PROXY_NEVER_FORWARD_HEADERS}
        fwd_headers["Host"] = f"{guest_ip}:{port}"

        deadline = time.monotonic() + PROXY_RESPONSE_DEADLINE_S
        conn = guard = resp = None
        try:
            try:
                conn = _GuestHTTPConnection(guest_ip, port, guest_tap,
                                            timeout=min(30, PROXY_RESPONSE_DEADLINE_S))
                conn.connect()
                sock = conn.sock  # getresponse() 遇 close 语义会清掉 conn.sock,先留引用用于逐块限时
                guard = _DeadlineGuard(sock, deadline - time.monotonic())
                conn.request(self.command, upstream_path, body=req_body, headers=fwd_headers)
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
                self._send(502, {"error": "upstream unreachable",
                                 "hint": f"guest {guest_ip}:{port} — {e}"})
                return True

            # 长度未知:HTTP/1.1 客户端用 chunked 回写(中止时不发结束块,客户端可识别截断);
            # HTTP/1.0 客户端已在上面有界缓冲并改用 Content-Length。
            chunked = length is None and self.request_version == "HTTP/1.1"
            if chunked:
                self.protocol_version = "HTTP/1.1"
            self.close_connection = True
            # 回写上游响应(状态码 + 头 + body),跳过会导致长度冲突的 hop-by-hop 头
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() in hop or k.lower() in ("content-length", "connection") \
                        or k.lower() in PROXY_NEVER_RETURN_HEADERS:
                    continue
                # 上游是不可信的 guest:丢弃含 CR/LF 的头,防止响应头注入/拆分
                if any(c in k or c in v for c in ("\r", "\n")):
                    continue
                self.send_header(k.replace("\r", "").replace("\n", ""),
                                 v.replace("\r", "").replace("\n", ""))
            if length is not None:
                self.send_header("Content-Length", str(length))
            elif chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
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

    def _tunnel_ws(self, guest_ip: str, guest_tap: str, port: int, upstream_path: str) -> bool:
        """WebSocket 反代:向 guest 建原始 TCP,重放本请求(含 Upgrade 头),
        校验 guest 的 101 握手后在 client<->guest 间双向透传字节。"""
        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key:
            self._send(400, {"error": "missing Sec-WebSocket-Key"})
            return True
        deadline = time.monotonic() + min(30.0, PROXY_RESPONSE_DEADLINE_S)
        try:
            up = _connect_guest(guest_ip, port, guest_tap, 10)
        except OSError as e:
            self._send(502, {"error": "ws upstream unreachable", "hint": f"{guest_ip}:{port} — {e}"})
            return True
        try:
            # 重放请求行 + 原始头(WS 握手头如 Sec-WebSocket-Key 必须原样带上;Host 改成 guest)
            lines = [f"{self.command} {upstream_path} HTTP/1.1"]
            for k, v in self.headers.items():
                if k.lower() == "host" or k.lower() in agent_auth.AUTH_HEADERS \
                        or k.lower() in PROXY_NEVER_FORWARD_HEADERS:
                    continue
                lines.append(f"{k}: {v}")
            lines.append(f"Host: {guest_ip}:{port}")
            try:
                up.settimeout(max(deadline - time.monotonic(), 0.001))
                up.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
                head = _read_ws_handshake(up, deadline, key)
            except _WsHandshakeRejected as e:
                self.connection.settimeout(10)
                self._send(502, {"error": "ws upgrade rejected by upstream", "status": e.status})
                return True
            except Exception as e:
                self.connection.settimeout(10)
                self._send(502, {"error": "ws upstream handshake failed", "hint": f"{guest_ip}:{port} — {e}"})
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("websocket handshake timed out")
            # 101 响应头(及其后已读到的字节)在握手时限内回给 client,再双向透传;
            # 隧道期间两侧保持有限写超时
            # guest 的认证质询无法满足(Authorization 不会转发给它),101 里同样不回给调用方
            head = _strip_ws_head_headers(head, PROXY_NEVER_RETURN_HEADERS)
            self.connection.settimeout(remaining)
            self.connection.sendall(head)
            up.settimeout(WS_TUNNEL_WRITE_TIMEOUT_S)
            self.connection.settimeout(WS_TUNNEL_WRITE_TIMEOUT_S)
            _raw_tunnel(self.connection, up)
        except Exception as e:
            self.close_connection = True
            print(f"[proxy] ws abort {guest_ip}:{port}: {e!r}", flush=True)
        finally:
            up.close()
        return True

    def do_GET(self):
        path = urlparse(self.path).path
        # 健康检查和指标:不需签名(kubelet / Prometheus 调用),不含租户数据;guest 网段仍拒绝。
        if path in _PUBLIC_GET_ROUTES:
            if _caller_denied(self.client_address[0]):
                return self._deny(403, "guest_source")
            if path == "/health":
                return self._send(200, op_health())
            if path == "/livez":
                code, result = health_report(require_dependencies=False)
                return self._send(code, result)
            if path == "/readyz":
                code, result = health_report(require_dependencies=True)
                return self._send(code, result)
            _refresh_metrics()
            body, content_type = metrics_payload()
            return self._send_bytes(200, body, content_type)
        raw = self._protected_body()
        if raw is None:
            return
        if path.startswith("/proxy/") and self._maybe_proxy(raw):
            return
        try:
            if path == "/reclaim/status":
                return self._send(200, _RECLAIM_STATE)
            if path == "/balloon/status":
                return self._send(200, _BALLOON_STATE)
            if path == "/recovery/status":
                configured_role, recovery_group, _ = (
                    _node_recovery_identity()
                )
                state_volume_id = _state_volume_id()
                return self._send(200, {
                    "node": NODE_ID,
                    "instance_id": _instance_id(),
                    "availability_zone": _availability_zone(),
                    "recovery_role": _effective_recovery_role(
                        configured_role
                    ),
                    "recovery_group": recovery_group,
                    "state_volume_id": state_volume_id,
                    "draining": bool(_RECLAIM_STATE.get("detected")),
                })
            parts = path.strip("/").split("/")
            if len(parts) == 2 and parts[0] == "vm":
                return self._send(200, op_get(parts[1]))
            if len(parts) == 3 and parts[0] == "vm" and parts[2] == "balloon":
                return self._send(200, op_balloon_get(parts[1]))
            self._send(404, {"error": "not found"})
        except RequestValidationError as e:
            self._deny(400, e.reason, kind="invalid_request", field=e.field)
        except KeyError:
            self._send(404, {"error": "not found"})
        except Exception as e:
            log_event(
                "error", "request_failed",
                method="GET", route=normalize_route(path),
                error_type=type(e).__name__,
            )
            self._send(500, {"error": str(e)})

    def do_POST(self):
        raw = self._protected_body()
        if raw is None:
            return
        path = urlparse(self.path).path
        if path.startswith("/proxy/") and self._maybe_proxy(raw):
            return
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self._deny(400, "bad_json", kind="invalid_request")
        if not isinstance(body, dict):
            return self._deny(400, "bad_json", kind="invalid_request")
        try:
            if path == "/vm/balloon" and body.get("id"):
                # 不进 op 锁:长 exec 不应阻塞运维/控制器调整气球
                sid = _sandbox_id(body.get("id"))
                with _vm_lifecycle(sid):
                    return self._send(200, self._run_vm_operation(
                        "balloon", lambda: op_balloon_set(body)))
            if path.startswith("/vm/") and body.get("id"):
                sid = _sandbox_id(body.get("id"))
                lifecycle = (nullcontext() if path == "/vm/exec"
                             else _vm_lifecycle(sid))
                with _vm_operation_lock(sid), lifecycle:
                        if path == "/vm/create":
                            return self._send(200, self._run_vm_operation(
                                "create", lambda: op_create(body)))
                        if path == "/vm/destroy":
                            return self._send(200, self._run_vm_operation(
                                "destroy", lambda: op_destroy(body)))
                        if path == "/vm/snapshot_base":
                            return self._send(200, self._run_vm_operation(
                                "snapshot_base", lambda: op_snapshot_base(body)))
                        if path == "/vm/suspend":
                            return self._send(200, self._run_vm_operation(
                                "suspend", lambda: op_suspend(body)))
                        if path == "/vm/resume":
                            return self._send(200, self._run_vm_operation(
                                "resume", lambda: op_resume(body)))
                        if path == "/vm/exec":
                            with _exec_reservation():  # 回包内存预算持有到响应写完
                                return self._send(200, self._run_vm_operation(
                                    "exec", lambda: op_exec(body)))
                        if path == "/vm/checkpoint":
                            return self._send(200, self._run_vm_operation(
                                "checkpoint", lambda: op_checkpoint(body)))
                        if path == "/vm/template_publish":
                            return self._send(200, self._run_vm_operation(
                                "template_publish", lambda: op_template_publish(body)))
                        if path == "/vm/create_from_template":
                            return self._send(200, self._run_vm_operation(
                                "create_from_template", lambda: op_create_from_template(body)))
            # Spot 恢复:standby 节点接管/交还状态 EBS(控制面签名调用)。
            if path == "/recovery/mount":
                return self._send(200, op_recovery_mount(body))
            if path == "/recovery/unmount":
                return self._send(200, op_recovery_unmount(body))
            # Block 1 测试钩子:仅 NODE_AGENT_ENABLE_TEST_HOOKS=1 时启用,生产默认 404。
            if ENABLE_TEST_HOOKS and path == "/reclaim/simulate":
                # 注入一个回收信号,立即算疏散计划(EKS 节点非 spot,用它验证链路)。
                sig = {"type": str(body.get("type", "spot-termination")),
                       "action": str(body.get("action", "terminate")),
                       "time": str(body.get("time", _now_iso())),
                       "injected": True}
                _RECLAIM_STATE["detected"] = False  # 允许重复测试
                return self._send(200, _evacuate_local(sig))
            # 清除检测态(测试用:恢复后重置,让 watch loop 可再次触发)
            if ENABLE_TEST_HOOKS and path == "/reclaim/reset":
                _RECLAIM_STATE.update({"detected": False, "signal": None, "at": None,
                                       "plan": None, "evacuated": False, "injected": None})
                return self._send(200, {"reset": True})
            self._send(404, {"error": "not found"})
        except VcpuCapacityError as e:
            self._send(409, {"error": str(e), "reason": "vcpu_capacity_exceeded"})
        except TapQuarantined:
            self._send(409, {"error": TapQuarantined.PUBLIC_MESSAGE,
                             "reason": "tap_quarantined"})
        except TapAddressConflict:
            # 固定文案:不回显占用方沙盒 id 等细节(已记在本地日志 tap_address_conflict)。
            self._send(409, {"error": TapAddressConflict.PUBLIC_MESSAGE,
                             "reason": "tap_address_conflict"})
        except TapInventoryError:
            self._send(503, {"error": "tap address inventory unavailable",
                             "reason": "tap_inventory_unavailable"})
        except SandboxBusy:
            self._send(409, {"error": SandboxBusy.PUBLIC_MESSAGE, "reason": "sandbox_busy"})
        except DirectoryAdopted:
            self._send(409, {"error": DirectoryAdopted.PUBLIC_MESSAGE,
                             "reason": "directory_adopted"})
        except VmmStopUnconfirmed:
            self._send(409, {"error": VmmStopUnconfirmed.PUBLIC_MESSAGE,
                             "reason": "vmm_stop_unconfirmed"})
        except RequestValidationError as e:
            self._deny(400, e.reason, kind="invalid_request", field=e.field)
        except ExecOutputTooLarge as e:
            self._send(413, {"error": str(e), "reason": "exec_output_too_large"})
        except ExecDeadlineExceeded as e:
            self._send(504, {"error": str(e), "reason": "exec_deadline_exceeded"})
        except ExecReplyInvalid as e:
            self._send(502, {"error": str(e), "reason": "exec_reply_invalid"})
        except ExecReplyBudgetExceeded as e:
            self._send(503, {"error": str(e), "reason": "exec_reply_budget_exhausted"})
        except KeyError:
            self._send(404, {"error": "not found"})
        except Exception as e:
            log_event(
                "error", "request_failed",
                method="POST", route=normalize_route(path),
                error_type=type(e).__name__,
            )
            self._send(500, {"error": str(e)})

    # 反代需要覆盖 web 常用的其余 method(PUT/DELETE/PATCH/HEAD/OPTIONS)。
    # 这些仅用于 /proxy/,非 proxy 路径返回 404。
    def _proxy_only(self):
        raw = self._protected_body()
        if raw is None:
            return
        if urlparse(self.path).path.startswith("/proxy/") and self._maybe_proxy(raw):
            return
        self._send(404, {"error": "not found"})

    do_PUT     = _proxy_only
    do_DELETE  = _proxy_only
    do_PATCH   = _proxy_only
    do_OPTIONS = _proxy_only
    do_HEAD    = _proxy_only


def _listen_host() -> str:
    """监听地址:显式 NODE_AGENT_LISTEN_HOST 优先,否则本节点主网卡内网 IP(管理面)。"""
    return LISTEN_HOST or _advertise_ip()


def _startup_security_checks() -> None:
    """启动前安全自检,任一不满足即拒绝启动(fail closed)。"""
    import sys
    problems = []
    if not _AUTH.configured:
        problems.append(
            "NODE_AGENT_AUTH_KEY / NODE_AGENT_AUTH_KEY_FILE 未配置或短于 "
            f"{agent_auth.MIN_KEY_BYTES} 字节(控制面与 node-agent 共享的 HMAC 密钥)")
    for name, value in (("ALLOWED_CALLER_CIDR", ALLOWED_CALLER_CIDR),
                        ("DENIED_CALLER_CIDR", DENIED_CALLER_CIDR)):
        try:
            _parse_cidrs(value)
        except ValueError:
            problems.append(f"{name} 不是合法的 CIDR 列表: {value!r}")
    if not ALLOWED_CALLER_CIDR.strip():
        problems.append("ALLOWED_CALLER_CIDR 为空 —— 设为控制面 Pod 所在网段(空值将拒绝全部调用)")
    if JUICEFS_ENABLED:
        problems.append(JUICEFS_UNSUPPORTED_MSG)
    if JUICEFS_LEGACY_ENV and not JUICEFS_LEGACY_ACK:
        problems.append(JUICEFS_LEGACY_MSG)
    if _listen_host() in ("0.0.0.0", "::", ""):
        problems.append("NODE_AGENT_LISTEN_HOST 不能是通配地址,设为节点管理网卡 IP")
    if problems:
        for p in problems:
            print(f"[node-agent] FATAL: {p}", file=sys.stderr, flush=True)
        sys.exit(2)
    if GUEST_FIREWALL:
        try:
            _install_guest_firewall()
        except Exception as e:
            print(f"[node-agent] FATAL: 安装 guest 隔离 iptables 规则失败: {e}",
                  file=sys.stderr, flush=True)
            sys.exit(2)
    else:
        print("[node-agent] WARNING: NODE_AGENT_GUEST_FIREWALL=0,guest→宿主隔离规则需由外部保证",
              file=sys.stderr, flush=True)


if __name__ == "__main__":
    _startup_security_checks()
    # EKS AL2023 can schedule DaemonSet pods while cloud-init is still
    # downloading rootfs assets. When cloud-init finishes, kubelet/containerd
    # may recreate every pod sandbox. Do not register this node or accept
    # Firecracker workloads until the host bootstrap is fully complete.
    _wait_for_node_bootstrap()

    # 先重建 tap/子网预留(含 suspended 沙盒,其 guest IP 固化在快照里),再开始接请求。
    # 失败不吞:预留表缺失会让新分配占掉待恢复沙盒的地址,宁可启动失败。
    n_res = _recover_tap_reservations()
    if n_res:
        print(f"node-agent 重建 {n_res} 个 tap/子网预留")

    # 启动自恢复:重建残留 VM 的操作句柄,避免重启后状态漂移(P0-1)
    try:
        n = _recover_vms()
        if n:
            print(f"node-agent 自恢复 {n} 个残留 VM")
    except Exception as e:
        print(f"node-agent 自恢复失败(忽略): {e}")

    # 心跳注册:控制面据此发现活节点(P0-3)
    start_heartbeat_loop()

    # virtio-balloon 宿主压力控制器(统计 + 按需充/放气)
    if BALLOON_ENABLED:
        start_balloon_loop()
        print(f"[balloon] controller={'on' if BALLOON_CFG.enabled else 'observe-only'} "
              f"stats={BALLOON_STATS_INTERVAL_S}s fpr={'on' if BALLOON_FREE_PAGE_REPORTING else 'off'} "
              f"high={BALLOON_CFG.high_ratio} low={BALLOON_CFG.low_ratio}", flush=True)

    # Block 1:spot 回收信号监听 → 自动疏散(默认 DRY-RUN)
    start_reclaim_watch_loop()
    print(f"[reclaim] watch={'on' if RECLAIM_WATCH else 'off'} "
          f"poll={RECLAIM_POLL_S}s mode={'REAL' if RECLAIM_AUTO_EVACUATE else 'DRY-RUN'}")

    listen_host = _listen_host()
    print(f"node-agent [{NODE_ID}] 在 {listen_host}:{LISTEN_PORT} "
          f"(advertise: {_advertise_ip()}, allowed callers: {ALLOWED_CALLER_CIDR}, "
          f"denied: {DENIED_CALLER_CIDR}, auth: hmac-v1, "
          f"test hooks: {'on' if ENABLE_TEST_HOOKS else 'off'}, "
          f"guest firewall: {'on' if GUEST_FIREWALL else 'off'})")
    class _Server(ThreadingHTTPServer):
        # 默认 listen backlog 只有 5:控制面/批量操作并发直连时(真机 32 路)
        # 连接队列溢出被 RST(ConnectionResetError)。
        request_queue_size = 128
        daemon_threads = True

    _Server((listen_host, LISTEN_PORT), Handler).serve_forever()
