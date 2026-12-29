"""
Sandbox 数据模型与能力声明。

历史上这里是"可插拔 driver"的 Protocol 抽象(Firecracker / Kata 两个后端)。
Kata 因无法快照/恢复(与本平台 spot 疏散核心诉求不符)已移除,现仅剩
FirecrackerDriver 一个实现,故抽象层已拍平——本模块只保留共享的数据类
(SandboxSpec / ServiceSpec / Capabilities)与 UnsupportedOperation。
"""
from __future__ import annotations

from dataclasses import dataclass, field


class UnsupportedOperation(Exception):
    """Driver 不支持某个操作时抛出,HTTP 层转 501。"""


class RetryableNodeError(RuntimeError):
    """node-agent 报告的可重试条件(快照/沙盒本身完好)。调用方必须保持沙盒的可恢复状态,
    退避后重试,不得转 failed / recovery_failed。reason 与 node-agent JSON 的 reason 一致。"""

    reason = "retryable"
    http_status = 409
    keeps_pin = False  # True:该错误不证明"节点什么都没起",调用方不得放开 resume 钉子
    keeps_record = False  # True:调用方不得删除/重置沙盒记录(里面有未确认的 journal)
    PUBLIC_MESSAGE = "node is temporarily unable to run this operation"

    def __init__(self) -> None:
        super().__init__(self.PUBLIC_MESSAGE)


class GuestAddressConflict(RetryableNodeError):
    """目标节点上该沙盒的 guest 地址(tap / 子网)已被别的沙盒预留(node-agent 409
    tap_address_conflict)。快照完好,冲突解除后可再次 resume。"""

    reason = "tap_address_conflict"
    PUBLIC_MESSAGE = "guest network address is already reserved on the target node"


class GuestAddressQuarantined(RetryableNodeError):
    """沙盒自己的 tap/子网因"VMM 停止未确认"被 node-agent 隔离(409 tap_quarantined)。
    不证明节点上什么都没起:resume 钉子保持,需先 destroy(确认停止)再重试。"""

    reason = "tap_quarantined"
    keeps_pin = True
    PUBLIC_MESSAGE = "guest network address is quarantined pending runtime cleanup"


class NodeSandboxBusy(RetryableNodeError):
    """快照来源正被另一个操作占用(node-agent 409 sandbox_busy)。"""

    reason = "sandbox_busy"
    PUBLIC_MESSAGE = "snapshot source is busy with another operation"


class NodeInventoryUnavailable(RetryableNodeError):
    """node-agent 读不到内核 tap 地址清单(503 tap_inventory_unavailable)。"""

    reason = "tap_inventory_unavailable"
    http_status = 503
    PUBLIC_MESSAGE = "node network inventory is temporarily unavailable"


class VmmStopUnconfirmed(RetryableNodeError):
    """node-agent 无法确认该沙盒的 VMM 已停(409 vmm_stop_unconfirmed):node-agent 什么都没删,
    destroy 必须保持沙盒记录并稍后重试,不得当作已删除。"""

    reason = "vmm_stop_unconfirmed"
    PUBLIC_MESSAGE = "sandbox runtime is not confirmed stopped"


class ClaimUnconfirmed(RetryableNodeError):
    """暖池 claim 失败后无法确认 real id 在目标节点上的运行时已清理(可能有丢了应答的 VM):
    记录与日志保持原样(keeps_record),冲突的冷建被围栏,稍后重试 claim。"""

    reason = "warm_claim_unconfirmed"
    keeps_record = True
    PUBLIC_MESSAGE = "warm claim cleanup is not confirmed; retry later"


class ResumeTargetPinned(RetryableNodeError):
    """沙盒上还有未决的 resume 钉子(指向另一个节点)—— 不允许在没确认那个目标已被接管或已清理之前
    换一个节点 resume。保持可恢复,稍后重试;钉子的节点恢复后会被接管/清理。"""

    reason = "resume_target_pinned"
    keeps_record = True
    PUBLIC_MESSAGE = "an earlier resume target is still unresolved; retry later"


RETRYABLE_NODE_ERRORS: dict[tuple[int, str], type[RetryableNodeError]] = {
    (409, GuestAddressConflict.reason): GuestAddressConflict,
    (409, NodeSandboxBusy.reason): NodeSandboxBusy,
    (409, GuestAddressQuarantined.reason): GuestAddressQuarantined,
    (409, VmmStopUnconfirmed.reason): VmmStopUnconfirmed,
    (503, NodeInventoryUnavailable.reason): NodeInventoryUnavailable,
}


@dataclass
class ServiceSpec:
    port: int
    protocol: str = "tcp"       # tcp | udp
    autostop: bool = False      # 字段占位,唤醒代理下阶段实现
    autostart: bool = False


@dataclass
class SandboxSpec:
    image: str
    cpu: int
    mem_mib: int
    env: dict[str, str] = field(default_factory=dict)
    services: list[ServiceSpec] = field(default_factory=list)
    meta: dict[str, str] = field(default_factory=dict)


@dataclass
class Capabilities:
    suspend_resume: bool   # Firecracker=True
    warm_pool: bool
    migrate: bool          # 跨机迁移
