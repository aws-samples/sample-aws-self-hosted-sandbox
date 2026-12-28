"""
FirecrackerDriver — 通过每节点 node-agent HTTP API 操作裸 Firecracker microVM。

职责:
  - 选节点(按 /health 水位)
  - 分配 tap_idx(DynamoDB 原子 counter)
  - 把控制面意图转成 node-agent 调用
  - 触发 S3 快照上传/拉取(由 node-agent 执行)

不直接碰 Firecracker socket / tap / jailer —— 那些都在 node-agent 里。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

from sandbox_api import db
from sandbox_api import node_agent_auth
from sandbox_api import reply_budget
from sandbox_api.observability import (
    current_request_id,
    inject_trace_headers,
    traced_client_request,
)
from sandbox_api.driver import (
    Capabilities,
    RETRYABLE_NODE_ERRORS,
    GuestAddressConflict,  # noqa: F401  (re-export for callers)
    NodeInventoryUnavailable,
    ResumeTargetPinned,
    RetryableNodeError,
    VmmStopUnconfirmed,
    SandboxSpec,
    UnsupportedOperation,
)

# node-agent 监听端口(DaemonSet hostNetwork 模式)
NODE_AGENT_PORT = int(os.environ.get("NODE_AGENT_PORT", "8002"))
# 读取 node-agent 回包的字节上限(有界读取,防止被撑爆控制面内存)。须不小于 node-agent
# MAX_EXEC_OUTPUT_BYTES(默认 16MiB,node-agent 对序列化后的回包同口径限制,含 SSH 兜底)并留封装余量。
# 启动时校验为正数且 ≤1GiB(负数/0 不得变成"无上限"读取)。
MAX_NODE_AGENT_RESPONSE_BYTES = reply_budget.positive_int_env(
    "MAX_NODE_AGENT_RESPONSE_BYTES", 32 * 1024 * 1024, 1024 * 1024 * 1024)
# node-agent 错误体只用于报错信息,只读很小一段。
_ERROR_BODY_BYTES = 4096
KERNEL_PATH     = os.environ.get("FC_KERNEL_PATH", "/opt/sbx/vmlinux")
S3_BUCKET       = os.environ.get("SNAPSHOT_S3_BUCKET", "")
# 快照持久化目标(可选开关)。默认把快照上传 S3 作为权威副本:节点/状态卷丢失后仍可
# 从 S3 跨机恢复。设 SNAPSHOT_TO_S3=0 则只保留在节点持久状态 EBS(方案C,省一次
# 上传的耗时/带宽,但节点连同状态卷一起丢失时该沙盒不可恢复)。
# 实际是否上传 = 开关开启 且 配置了 SNAPSHOT_S3_BUCKET(未配桶则自动退化为纯本地 EBS)。
SNAPSHOT_TO_S3  = os.environ.get("SNAPSHOT_TO_S3", "1").strip().lower() in ("1", "true", "yes")

# 自定义镜像 / rootfs 模板:控制面把 image 字段归一化成模板名,node-agent 据此选
# /opt/sbx/rootfs-{name}.ext4。可用模板名由 SANDBOX_IMAGES(逗号分隔)声明,供 Portal 下拉;
# 节点未构建对应模板时 node-agent 会回退默认 min(不报错)。
SANDBOX_IMAGES = [
    s.strip() for s in os.environ.get("SANDBOX_IMAGES", "min,web").split(",") if s.strip()
]


import re as _re
_IMAGE_NAME_RE = _re.compile(r"^[a-zA-Z0-9_-]+$")
_PLACEMENT_GROUP_RE = _re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$"
)


def normalize_image(image: str) -> str:
    """把用户传的 image 归一化成 rootfs 模板名。
    - 空/default/min → "min"
    - 命中已知模板名(SANDBOX_IMAGES,或形如 ".../web:tag" 取末段去 tag) → 该名
    - 含非法字符(路径注入等)或空 → "min"
    安全:结果会被 node-agent 拼进文件路径,严格限制 [A-Za-z0-9_-];node-agent 侧另有校验(纵深防御)。"""
    img = (image or "").strip()
    if not img or img in ("min", "default"):
        return "min"
    # Stage 2 historically stores the legacy container image URI in
    # SANDBOX_IMAGE. Firecracker has always fallen back to the min rootfs when
    # that template does not exist, so treat that configured default as min
    # for warm-pool eligibility while preserving the public record value.
    configured_default = os.environ.get("SANDBOX_IMAGE", "").strip()
    if configured_default and img == configured_default:
        return "min"
    # 允许传 "web"、"web:latest"、"123.dkr.ecr.../sbx-web:tag" 之类,取末段去 tag
    last = img.rsplit("/", 1)[-1].split(":", 1)[0]
    if not last or not _IMAGE_NAME_RE.match(last):
        return "min"
    return last


def available_images() -> list[str]:
    """可用镜像模板名列表(供 Portal 创建表单下拉)。"""
    return SANDBOX_IMAGES


def requested_placement_group(spec: SandboxSpec) -> str | None:
    """Return an optional hard node recovery-group constraint.

    Pool placement remains backwards-compatible and soft. A placement group is
    deliberately hard: callers using it are asking for an isolated recovery
    cohort, so silently falling back to a production node would invalidate
    recovery guarantees and load-test results.
    """
    raw = (spec.meta or {}).get("placement_group")
    if raw in (None, ""):
        return None
    if not isinstance(raw, str):
        raise ValueError("meta.placement_group must be a string")
    group = raw.strip()
    if not _PLACEMENT_GROUP_RE.fullmatch(group):
        raise ValueError("meta.placement_group has an invalid format")
    return group


# 统一路径约定:所有节点把沙盒文件放同一前缀(跨机 resume 必须)
SBX_BASE        = "/var/lib/sbx"


def _s3_enabled() -> bool:
    """是否把快照上传 S3。默认开;仅当同时配置了 SNAPSHOT_S3_BUCKET 才真正上传。"""
    return SNAPSHOT_TO_S3 and bool(S3_BUCKET)


def _s3_prefix(snap_id: str) -> str:
    """每沙盒的 S3 快照前缀 s3://<bucket>/sbx/{id}/。未启用则返回空串(退化为纯本地 EBS)。"""
    return f"s3://{S3_BUCKET}/sbx/{snap_id}/" if _s3_enabled() else ""


# 节点 vCPU 满时 create 换节点重试的次数
VCPU_FULL_RETRIES = int(os.environ.get("SANDBOX_VCPU_FULL_RETRIES", "3"))
# node-agent 报 tap_address_conflict(该 tap_idx 的 /30 在本节点已被别的沙盒占用)时,
# 同节点换一个新 tap_idx 重试的次数。
TAP_CONFLICT_RETRIES = int(os.environ.get("SANDBOX_TAP_CONFLICT_RETRIES", "5"))


TAP_ADDRESS_CONFLICT = "tap_address_conflict"


class NodeAgentError(RuntimeError):
    """node-agent 返回非 2xx。status / reason(JSON body 的 reason 字段)供调用方精确匹配。"""

    def __init__(self, message: str, status: int, reason: str = ""):
        super().__init__(message)
        self.status = status
        self.reason = reason


def _retryable(exc: BaseException) -> RetryableNodeError | None:
    """node-agent 的可重试错误(精确匹配 status + reason)→ 对应的类型化异常;否则 None。"""
    if not isinstance(exc, NodeAgentError):
        return None
    cls = RETRYABLE_NODE_ERRORS.get((exc.status, exc.reason))
    return cls() if cls else None


def _is_tap_conflict(exc: BaseException) -> bool:
    return (
        isinstance(exc, NodeAgentError)
        and exc.status == 409
        and exc.reason == TAP_ADDRESS_CONFLICT
    )


def _has_vcpu_room(node: dict, vcpus: int) -> bool:
    """心跳里的 vcpu_free:缺失(老节点)或 -1(不限)视为有余量。"""
    if vcpus <= 0 or node.get("vcpu_free") in (None, ""):
        return True
    free = int(node.get("vcpu_free"))
    return free < 0 or free >= vcpus


class FirecrackerDriver:

    def capabilities(self) -> Capabilities:
        return Capabilities(suspend_resume=True, warm_pool=True, migrate=True)

    # ------------------------------------------------------------------
    # create
    # ------------------------------------------------------------------

    def create(self, sandbox_id: str, spec: SandboxSpec,
               pool: str | None = None) -> dict:
        # Persist placement before the node side effect. If the operator
        # crashes after node-agent starts Firecracker but before status is
        # published, the next reconciliation retries the same node/tap instead
        # of creating a second VM elsewhere.
        current = db.get(sandbox_id)
        node_id = str((current or {}).get("node", ""))
        tap_idx = int((current or {}).get("tap_idx", 0) or 0)

        if node_id and tap_idx:
            try:
                info = self._agent(node_id, "GET", f"/vm/{sandbox_id}")
                if info.get("state") == "running":
                    return {
                        "node": node_id,
                        "tap_idx": tap_idx,
                        "guest_ip": info.get("ip", ""),
                    }
            except Exception:
                # Reuse the journaled placement when the node itself is
                # reachable and only the VM is absent. If the node is gone,
                # choose a fresh node/tap below.
                try:
                    self._agent(node_id, "GET", "/health")
                except Exception:
                    node_id = ""
                    tap_idx = 0

        if not tap_idx:
            tap_idx = db.alloc_tap_idx()
        rootfs  = f"{SBX_BASE}/{sandbox_id}/rootfs.ext4"

        # 节点 vCPU 已满(node-agent 409 vcpu_capacity_exceeded)时换节点重试。
        # 心跳上报的 vcpu_free 有 30 s 延迟,并发创建时可能同时挑中同一个快满的节点。
        full_nodes: set[str] = set()
        vcpu_retries = 0
        tap_conflicts = 0
        last_typed: RetryableNodeError | None = None
        while True:
            if not node_id:
                # M2:按目标池挑节点(pool=None → 不限池)。目标池无活节点时
                # _pick_node 内部回退不限池。placement_group 若存在则始终为
                # 硬约束，绝不跨恢复组回退。
                try:
                    node_id = self._pick_node(
                        pool=pool,
                        placement_group=requested_placement_group(spec),
                        vcpus=spec.cpu,
                        exclude=full_nodes,
                    )
                except RuntimeError:
                    # 换节点换不出来:保留之前节点给出的类型化可重试结果(如单节点 503)
                    if last_typed is not None:
                        raise last_typed from None
                    raise
            if current is not None:
                db.force_update(
                    sandbox_id,
                    {
                        "node": node_id,
                        "tap_idx": tap_idx,
                        "runtime_operation": "create",
                    },
                )
            try:
                self._agent(node_id, "POST", "/vm/create", {
                    "id":          sandbox_id,
                    "rootfs_path": rootfs,
                    "tap_idx":     tap_idx,
                    "cpu":         spec.cpu,
                    "mem_mib":     spec.mem_mib,
                    "kernel":      KERNEL_PATH,
                    "env":         spec.env,
                    # 自定义镜像:image 归一化后的模板名 → node-agent 选 /opt/sbx/rootfs-{name}.ext4
                    "rootfs_template": normalize_image(spec.image),
                })
                break
            except RuntimeError as exc:
                if _is_tap_conflict(exc) and tap_conflicts < TAP_CONFLICT_RETRIES:
                    tap_conflicts += 1
                    tap_idx = db.alloc_tap_idx()
                    continue
                typed = _retryable(exc)
                node_unusable = (
                    "vcpu_capacity_exceeded" in str(exc)
                    or isinstance(typed, NodeInventoryUnavailable)
                )
                if not node_unusable or vcpu_retries >= VCPU_FULL_RETRIES:
                    if typed is not None:
                        raise typed from None
                    raise
                # 节点 vCPU 满 / 读不到 tap 清单:换节点重试
                last_typed = typed or last_typed
                vcpu_retries += 1
                full_nodes.add(node_id)
                node_id = ""
        # agent 回包含 guest_ip
        info = self._agent(node_id, "GET", f"/vm/{sandbox_id}")
        return {
            "node":      node_id,
            "tap_idx":   tap_idx,
            "guest_ip":  info.get("ip", ""),
        }

    # ------------------------------------------------------------------
    # destroy
    # ------------------------------------------------------------------

    def destroy(self, sandbox_id: str, record: dict) -> None:
        """Legacy best-effort delete kept for the pre-CRD synchronous path."""
        self._destroy(sandbox_id, record, require_ack=False)

    def destroy_confirmed(self, sandbox_id: str, record: dict) -> None:
        """Delete only after node-agent confirms runtime cleanup.

        CRD finalizers must not disappear after a timeout or node-agent 500,
        otherwise Kubernetes reports the sandbox deleted while Firecracker may
        still be running. A missing runtime is already an idempotent 200 in the
        node-agent, so every exception here is a real unconfirmed outcome.
        """
        self._destroy(sandbox_id, record, require_ack=True)

    def _destroy(
        self,
        sandbox_id: str,
        record: dict,
        *,
        require_ack: bool,
    ) -> None:
        # 先读"当前整行"(强一致;调用方此时持有租约),清理目标和 legacy 的 require_ack 策略都由它
        # 推出,而不是由可能陈旧的 record:读不到就抛出,绝不在不知道 journal 的情况下"尽力而为"。
        current = self._current_row(sandbox_id) or {}
        rows = (current, record)
        # 暖池 claim / resume 的 journal 还在(真实目标可能有丢了应答的 VM):必须逐节点确认,
        # 不能吞掉"节点不可达"当作已删除。
        require_ack = require_ack or any(
            row.get("resume_target_node") or row.get("warm_source_id") for row in rows
        )
        # 记录里的 node 之外,还要清理 resume 时钉住的目标节点(丢了应答的 resume 可能已在那里起了 VM)。
        nodes: list[str] = []
        for candidate in (current.get("node"), record.get("node"),
                          current.get("resume_target_node"),
                          record.get("resume_target_node")):
            if candidate and candidate not in nodes:
                nodes.append(str(candidate))
        for node in nodes:
            try:
                self._agent(node, "POST", "/vm/destroy", {"id": sandbox_id})
            except Exception as exc:
                typed = _retryable(exc)
                if typed is not None and isinstance(typed, VmmStopUnconfirmed):
                    # node-agent 明确说"还不能确认已停,什么都没删":绝不能当作已销毁。
                    raise typed from None
                if require_ack:
                    raise
                # Legacy behavior: node down and missing sandbox are treated
                # as best-effort/idempotent cleanup.
                pass
        warm_id = str(current.get("warm_source_id") or record.get("warm_source_id") or "")
        if warm_id:
            # 暖池来源的快照目录已随真实沙盒一起销毁:交给补池循环确认后删记录。
            try:
                if db.get(warm_id):
                    db.force_update(warm_id, {"pool_state": "discard_pending"})
            except Exception:
                pass
        if record.get("tap_idx"):
            db.release_tap_idx(record["tap_idx"])

    # ------------------------------------------------------------------
    # suspend  (Fly suspend 同款:暂停 → Full/diff 快照 → kill → 释放 RAM)
    # ------------------------------------------------------------------

    def snapshot_base(self, sandbox_id: str, record: dict) -> dict:
        """
        方案C 预热:sandbox 运行期打一次 Full base 快照(不释放 RAM),供后续 Diff。
        create 成功后由控制面异步调用;off spot 关键路径。
        """
        node = record["node"]
        snap_local = f"{SBX_BASE}/{sandbox_id}/snap"
        return self._agent(node, "POST", "/vm/snapshot_base", {
            "id": sandbox_id,
            "snapshot_local_path": snap_local,
        }, timeout=180)

    def suspend(self, sandbox_id: str, record: dict) -> dict:
        # 快照落节点持久状态 EBS(snap_local),spot 终止后卷幸存;
        # 默认再上传 S3 作权威副本(SNAPSHOT_TO_S3=0 则纯 EBS 本地,见 _s3_enabled)。
        # 有 base 时走 Diff(只写脏页,秒级);无 base 降级 Full。
        node        = record["node"]
        snap_local  = f"{SBX_BASE}/{sandbox_id}/snap"
        upload      = _s3_enabled()

        # Full 快照在慢速 EBS gp3 上可能 ~100s;开启 S3 时还含整份 snap_dir 上传(内存+磁盘)。
        # 纯本地给 300s;上传 S3 给足 600s 避免 API 超时。
        try:
            resp = self._agent(node, "POST", "/vm/suspend", {
                "id":                   sandbox_id,
                "snapshot_local_path":  snap_local,
                # 默认上传 S3(节点/卷丢失后可跨机恢复);关开关则传空串 → node-agent 只落本地。
                "s3_prefix":            _s3_prefix(sandbox_id),
                "upload_s3":            upload,
            }, timeout=600 if upload else 300)
        except NodeAgentError as exc:
            typed = _retryable(exc)
            if typed is not None:
                # 快照已写好但 VMM 没确认停掉(vmm_stop_unconfirmed):沙盒仍是 running,可重试 suspend。
                raise typed from None
            raise
        return {
            "snapshot_type":          resp.get("snapshot_type", ""),
            "snapshot_size_bytes":    resp.get("mem_file_bytes", 0),
            "snapshot_actual_bytes":  resp.get("mem_actual_bytes", 0),
            "snapshot_create_time_s": resp.get("snapshot_create_time_s", 0),
            # 已上传则回填 S3 前缀(持久到 record.snapshot_s3,resume 跨机时据此从 S3 拉);
            # 未上传则为空串,resume 只会走本地 EBS 路径。
            "snapshot_s3":            resp.get("snapshot_s3", ""),
            "s3_upload_time_s":       resp.get("s3_upload_time_s", 0),
        }

    # ------------------------------------------------------------------
    # resume  (从快照秒级恢复;可在不同节点)
    # ------------------------------------------------------------------

    def resume(self, sandbox_id: str, record: dict,
               snapshot_id: str | None = None) -> dict:
        # snapshot_id:快照来源沙盒的 id(暖池 claim 时 = warm_id;普通 resume 时
        # = sandbox_id 自身)。node-agent 用 sandbox_id 注册 VM,但从 snapshot_id
        # 的快照/rootfs 路径恢复 —— 暖池把 warm VM"改名"成 real_id 上线时,exec
        # 等后续操作按 real_id 路由,若仍用 warm_id 注册会 "not running"。
        snap_id    = snapshot_id or sandbox_id
        snap_local = f"{SBX_BASE}/{snap_id}/snap"
        rootfs     = f"{SBX_BASE}/{snap_id}/rootfs.ext4"
        # S3 前缀:优先用 suspend 时回填到 record 的权威值;缺失时(如老记录)在开关开启下
        # 按 snap_id 推导(与 suspend 上传路径一致)。关开关或未配桶时为空 → 只走本地 EBS。
        snap_s3    = record.get("snapshot_s3", "") or _s3_prefix(snap_id)

        # 优先在快照所在的原节点 resume:该节点本地已有快照文件,resume 亚秒级;
        # 若换节点则需从 S3 下载整份内存镜像(实测跨节点 ~78s,远慢于冷建),
        # 完全背离暖池"秒级 create"的目的。仅当原节点已死/不可达时才跨节点兜底
        # (此时 S3 下载是恢复的必要代价)。
        # Spot recovery claims a specific same-AZ standby and mounts the
        # source node's state EBS there. Do not let generic load balancing pick
        # a different node that lacks the snapshot files.
        # 先把"真正要 resume 到哪个节点"写进 sandbox_id 的记录(resume_target_node),再发请求;
        # 应答丢了 / 超时之后重试必须回到同一节点(那里可能已经有 VM 在跑),
        # 在该目标被接管(成功)或确认已清理之前不得换节点(见 WarmPool.claim 的围栏)。
        # 钉子只在两种情况下放开:node-agent 明确回滚(类型化错误),或 resume 成功被接管。
        # 连不上节点 / 心跳过期都不是"VM 已消失"的证据(node-agent 崩溃时 host-systemd 下的 VM
        # 仍在跑),所以不做"节点已死"的猜测 —— 永久丢失的主机需要权威信号,见 PR follow-ups。
        pinned = self._journaled_resume_target(sandbox_id)   # 强一致读
        we_pinned = not pinned                                # 钉子是不是这次调用写的
        desired = record.get("recovery_target_node", "")
        if pinned and desired and desired != pinned:
            # 未决的钉子不能因为"想去的目标不同"就被替换:先把旧目标接管或清理掉。
            raise ResumeTargetPinned()
        node = desired or pinned or self._resume_node(record.get("node", ""))
        self._journal_resume_target(sandbox_id, node)

        try:
            resp = self._agent(node, "POST", "/vm/resume", {
                "id":                  sandbox_id,
                "snapshot_local_path": snap_local,
                "rootfs_path":         rootfs,        # 路径约定,跨机一致
                "tap_idx":             record["tap_idx"],
                # 同机 resume:本地 EBS 已有快照 → node-agent 跳过 S3 下载(亚秒)。
                # 跨机 resume(原节点已死):本地无 → node-agent 从 s3_prefix 拉 snap_dir 再 load。
                # 默认已上传 S3 故此处非空;若关了 SNAPSHOT_TO_S3 则为空,跨机不可恢复。
                "s3_prefix":           snap_s3,
                # rootfs 缺失时的兜底模板(与 create 一致);正常路径 rootfs 已随卷在,不用它。
                "rootfs_template":     normalize_image(record.get("image", "")),
            }, timeout=180)
        except NodeAgentError as exc:
            typed = _retryable(exc)
            if typed is not None:
                # 地址冲突 / 来源忙 / 清单暂不可用:node-agent 已明确回滚、什么都没留下 →
                # 可以放开围栏;快照完好,保持可恢复,交给调用方退避重试。
                # 只放开"这次调用自己钉的"钉子,且只在 node-agent 证明什么都没起时:
                #   · 之前就有的钉子(上次丢了应答)保持,交给 warm claim 的确认销毁;
                #   · tap_quarantined(沙盒自己的隔离)不证明没起 VM,钉子保持。
                if we_pinned and not getattr(typed, "keeps_pin", False):
                    db.clear_resume_target(sandbox_id, node)
                raise typed from None
            raise  # 其它(含超时 / 应答丢失):目标保持钉住
        info = self._agent(node, "GET", f"/vm/{sandbox_id}")
        return {
            "node":            node,
            "resume_target_node": "",   # 已被接管:调用方落库时清掉围栏
            "guest_ip":        info.get("ip", ""),
            # 透传 node-agent 的恢复指标(P1 网络收敛结果 + 恢复/合并耗时),便于观测/验证。
            "restore_time_s":  resp.get("restore_time_s"),
            "merge_time_s":    resp.get("merge_time_s"),
            "restore_mode":    resp.get("restore_mode"),
            "net_fix_ok":      resp.get("net_fix_ok"),
        }

    @staticmethod
    def _current_row(sandbox_id: str) -> dict | None:
        """强一致读整行(钉子 / warm journal / node)。读失败抛出,调用方 fail closed。"""
        return db.get(sandbox_id, consistent=True)

    @classmethod
    def _journaled_resume_target(cls, sandbox_id: str) -> str:
        return str((cls._current_row(sandbox_id) or {}).get("resume_target_node", "") or "")

    @staticmethod
    def _journal_resume_target(sandbox_id: str, node: str) -> None:
        """条件写钉子(见 db.pin_resume_target):记录不存在就不钉(不凭空建行),已钉了别的节点就拒绝。
        写不进去直接抛出 —— 宁可不 resume,也不要在没有 journal 的情况下起 VM。"""
        result = db.pin_resume_target(sandbox_id, node)
        if result == "conflict":
            raise ResumeTargetPinned()
        if result == "missing":
            # 记录(强一致读)不存在:没地方写 journal(可能刚被并发 DELETE)—— 不能无 journal 地起 VM。
            raise RuntimeError(f"sandbox {sandbox_id} record is missing; refusing to resume")

    def mount_recovery_volume(
        self,
        node: str,
        volume_id: str,
        *,
        timeout_s: int = 90,
    ) -> dict:
        return self._agent(
            node,
            "POST",
            "/recovery/mount",
            {"volume_id": volume_id, "timeout_s": timeout_s},
            timeout=timeout_s + 15,
        )

    def unmount_recovery_volume(
        self,
        node: str,
        volume_id: str,
        *,
        timeout_s: int = 90,
    ) -> dict:
        return self._agent(
            node,
            "POST",
            "/recovery/unmount",
            {"volume_id": volume_id},
            timeout=timeout_s,
        )

    def node_health(self, node: str) -> dict:
        return self._agent(node, "GET", "/health", timeout=15)

    def checkpoint_for_repatriation(
        self,
        sandbox_id: str,
        record: dict,
    ) -> dict:
        """Create a fresh local checkpoint without an unnecessary S3 copy."""
        node = record["node"]
        response = self._agent(
            node,
            "POST",
            "/vm/suspend",
            {
                "id": sandbox_id,
                "snapshot_local_path": (
                    f"{SBX_BASE}/{sandbox_id}/snap"
                ),
                "s3_prefix": "",
                "upload_s3": False,
            },
            timeout=300,
        )
        return {
            "snapshot_type": response.get("snapshot_type", ""),
            "snapshot_size_bytes": response.get("mem_file_bytes", 0),
            "snapshot_actual_bytes": response.get("mem_actual_bytes", 0),
            "snapshot_create_time_s": response.get(
                "snapshot_create_time_s", 0
            ),
        }

    # ------------------------------------------------------------------
    # exec
    # ------------------------------------------------------------------

    def exec(self, sandbox_id: str, record: dict, cmd: str) -> tuple[int, str, str]:
        resp = self._agent(record["node"], "POST", "/vm/exec", {
            "id":  sandbox_id,
            "cmd": cmd,
        }, exec_reply=True)
        return resp.get("rc", -1), resp.get("stdout", ""), resp.get("stderr", "")

    # ------------------------------------------------------------------
    # get_runtime_state
    # ------------------------------------------------------------------

    def get_runtime_state(self, sandbox_id: str, record: dict) -> str:
        node = record.get("node")
        if not node:
            return "unknown"
        try:
            info = self._agent(node, "GET", f"/vm/{sandbox_id}")
            return info.get("state", "unknown")
        except Exception:
            return "unknown"

    # ------------------------------------------------------------------
    # 节点选择:按 node-agent /health 的 free_mem_mib 挑水位最高的
    # ------------------------------------------------------------------

    def _resume_node(self, preferred: str) -> str:
        """
        resume 选点:优先复用快照原节点(本地有快照,亚秒 resume);原节点不存活
        才退到 _pick_node 跨节点兜底(从 S3 下载,慢但能恢复)。
        """
        if preferred:
            try:
                self._agent(preferred, "GET", "/health")
                return preferred
            except Exception:
                pass  # 原节点已死/不可达 → 跨节点兜底
        return self._pick_node()

    def _pick_node(
        self,
        pool: str | None = None,
        placement_group: str | None = None,
        vcpus: int = 0,
        exclude: set[str] | frozenset[str] = frozenset(),
    ) -> str:
        # 优先用注册表里已上报的 free_mem_mib 排序,省去逐个 /health 往返;
        # 拿不到注册表(如本地测试用 FC_NODES)时回退到逐个探 /health。
        # pool:M2 池亲和(spot / protected)。先在目标池内挑;目标池无活节点则
        #   回退不限池(宁可跨池放置也不让 create 失败 —— 池分离是优化非硬约束)。
        # placement_group:恢复组硬约束；即使目标池无节点也只在同组内回退。
        # vcpus:跳过心跳上报 vcpu_free 不足的节点;exclude:本次已返回 vCPU 满的节点。
        registry = self._active_nodes_from_registry(vcpus=vcpus, exclude=exclude)
        if not registry and (vcpus or exclude) and self._active_nodes_from_registry():
            # 有活节点,只是 vCPU 都满了:报容量不足,而不是"节点不可达"
            raise RuntimeError(
                f"vcpu_capacity_exceeded: no node has {vcpus} free vCPUs"
            )
        if registry:
            picked = self._pick_from_registry(
                registry, pool, placement_group
            )
            if picked:
                return picked
            if pool is not None:  # 目标池无可达节点 → 回退不限池
                picked = self._pick_from_registry(
                    registry, None, placement_group
                )
                if picked:
                    return picked
            if placement_group is not None:
                raise RuntimeError(
                    "no reachable node in placement group "
                    f"{placement_group!r}"
                )
            raise RuntimeError("all registered nodes unreachable")

        if placement_group is not None:
            raise RuntimeError(
                "node registry unavailable for placement group "
                f"{placement_group!r}"
            )
        nodes = self._list_metal_nodes()
        if not nodes:
            raise RuntimeError("no available .metal nodes")

        best_node, best_mem = None, -1
        for node_id in nodes:
            try:
                if node_id in exclude:
                    continue
                h = self._agent(node_id, "GET", "/health")
                if not _has_vcpu_room(h, vcpus):
                    continue
                free = h.get("free_mem_mib", 0)
                if free > best_mem:
                    best_mem, best_node = free, node_id
            except Exception:
                continue

        if best_node is None:
            raise RuntimeError("all nodes unreachable")
        return best_node

    def _pick_from_registry(
        self,
        registry: list[tuple[str, int, str, str]],
        pool: str | None,
        placement_group: str | None = None,
    ) -> str | None:
        """在心跳注册表候选里按 free_mem_mib 降序挑第一个可达(且池匹配)的节点。
        pool=None 不限池;placement_group 非空时必须精确匹配。挑不到返回 None。"""
        for node_id, _mem, node_pool, node_group in sorted(
            registry, key=lambda x: -x[1]
        ):
            if pool is not None and node_pool != pool:
                continue
            if (
                placement_group is not None
                and node_group != placement_group
            ):
                continue
            try:
                self._agent(node_id, "GET", "/health")  # 存活兜底确认
                return node_id
            except Exception:
                continue
        return None

    def _active_nodes_from_registry(
        self,
        vcpus: int = 0,
        exclude: set[str] | frozenset[str] = frozenset(),
    ) -> list[tuple[str, int, str, str]]:
        """
        从 DynamoDB 心跳注册表拉活节点,返回
        [(node_ident, free_mem_mib, pool, recovery_group), ...]。
        node_ident 用 ip(node-agent 心跳里写的内网 IP),与 _agent 的 host 解析一致。
        pool 为节点池归属(spot / protected);老节点未上报 pool 时默认 "protected"
        (保守:当作不可回收池,避免把活跃沙盒误放到未知池)。
        表为空(未部署心跳/本地测试)返回 []，调用方回退 FC_NODES。
        """
        try:
            nodes = db.list_active_nodes()
        except Exception:
            return []
        out: list[tuple[str, int, str, str]] = []
        for n in nodes:
            ident = n.get("ip") or n.get("node_id")
            # A reclaiming node must stop receiving new sandboxes immediately.
            # A standby has no active state volume yet and exists only as a
            # same-AZ EBS takeover target.
            if (
                ident
                and not bool(n.get("draining"))
                and (n.get("recovery_role") or "active") != "standby"
                and not n.get("recovery_claim_id")
                and not n.get("repatriation_claim_id")
                and ident not in exclude
                and _has_vcpu_room(n, vcpus)
            ):
                node_pool = (n.get("pool") or "protected").strip().lower()
                recovery_group = str(n.get("recovery_group") or "").strip()
                out.append((
                    ident,
                    int(n.get("free_mem_mib", 0)),
                    node_pool,
                    recovery_group,
                ))
        return out

    def _list_metal_nodes(self) -> list[str]:
        """
        节点发现 fallback:环境变量 FC_NODES=ip1,ip2(本地测试/心跳表未就绪时用)。
        生产走 _active_nodes_from_registry() 的 DynamoDB 心跳注册表(P0-3)。
        """
        raw = os.environ.get("FC_NODES", "")
        return [n.strip() for n in raw.split(",") if n.strip()]

    # ------------------------------------------------------------------
    # node-agent HTTP 调用
    # ------------------------------------------------------------------

    def _agent(self, node: str, method: str, path: str, body: Any = None,
               timeout: int = 120, exec_reply: bool = False) -> dict:
        # node 可以是 "ip" 或 "ip:port";后者已含 port,不再追加
        host = node if ":" in node else f"{node}:{NODE_AGENT_PORT}"
        url  = f"http://{host}{path}"
        data = json.dumps(body).encode() if body is not None else None
        with traced_client_request(method, f"node-agent{path}"):
            headers = {"Content-Type": "application/json"}
            if request_id := current_request_id():
                headers["X-Request-ID"] = request_id
            inject_trace_headers(headers)
            # node-agent 对所有非健康检查路由强制 HMAC 签名(见 node_agent_auth.py)
            headers.update(node_agent_auth.signed_headers(method, path, data))
            req = urllib.request.Request(
                url, data=data, headers=headers, method=method
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r, \
                        reply_budget.reservation() as res:
                    cap = MAX_NODE_AGENT_RESPONSE_BYTES
                    try:
                        declared = int(r.headers.get("Content-Length", "0") or 0)
                    except ValueError:
                        declared = 0
                    if declared > cap:
                        raise RuntimeError(
                            f"node-agent {method} {path} response exceeded {cap} bytes")
                    # 有界读取 + 逐块计入内存预算:不会一次 read() 出任意大的回包。
                    chunks: list[bytes] = []
                    total = reserved = 0
                    try:
                        while True:
                            chunk = r.read(min(65536, cap + 1 - total))
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > cap:
                                raise RuntimeError(
                                    f"node-agent {method} {path} response exceeded {cap} bytes")
                            if exec_reply:  # 只对 exec 回包计预算,生命周期操作不能因预算满而失败
                                reserved += res.add(len(chunk))
                            chunks.append(chunk)
                        raw = b"".join(chunks)
                        del chunks
                        return reply_budget.parse_exec_reply(raw) if exec_reply \
                            else json.loads(raw)
                    except BaseException:
                        res.give_back(reserved)  # 失败不占预算;成功则持有到响应写完
                        raise
            except urllib.error.HTTPError as e:
                try:
                    body_txt = e.read(_ERROR_BODY_BYTES).decode(errors="replace")
                finally:
                    e.close()
                try:
                    reason = str((json.loads(body_txt) or {}).get("reason", ""))
                except (ValueError, AttributeError):
                    reason = ""
                raise NodeAgentError(
                    f"node-agent {method} {path} → {e.code}: {body_txt}",
                    e.code,
                    reason,
                ) from e
