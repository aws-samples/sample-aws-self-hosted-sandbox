#!/usr/bin/env python3
"""guest 地址唯一性(tap/子网预留)+ 反代/SSH 绑定到沙盒自己的 tap 的单元测试(Continuum #1/#5)。

Linux 上真实内核行为(重复 /30 时 SO_BINDTODEVICE 仍送到正确的 tap)见 LinuxDeviceBinding,
需要 root + iproute2(netns/veth),其它环境自动跳过。可在容器内跑:
  docker run --rm --privileged -v "$PWD":/src -w /src python:3.12-slim \
    sh -c 'apt-get update -qq && apt-get install -y -qq iproute2 >/dev/null &&
           pip install -q boto3 prometheus-client opentelemetry-api opentelemetry-sdk \
               opentelemetry-exporter-otlp-proto-http &&
           python -m unittest node-agent/tap_isolation_test.py -v'
"""
from __future__ import annotations

import hashlib
import importlib.util
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

_HERE = Path(__file__).resolve().parent
# helper status 的完整停止证明(Continuum combined review Medium 2):只有 stopped=true 不够。
STOPPED_PROOF = {"active": False, "stopped": True, "cgroup_empty": True,
                 "active_state": "inactive", "pid": 0}
sys.path.insert(0, str(_HERE))
_TMP = tempfile.TemporaryDirectory()
os.environ.update({"SBX_BASE": _TMP.name})

_SPEC = importlib.util.spec_from_file_location("node_agent_main_tapiso", _HERE / "main.py")
assert _SPEC and _SPEC.loader
agent = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(agent)
_REAL_KERNEL_TAP_ADDRS = agent._kernel_tap_addrs

import agent_auth  # noqa: E402
import guest_relay  # noqa: E402

# 取模回绕:tap_idx 与 tap_idx + 16384 映射到同一 /30(这正是漏洞前提)。
IDX = 300
WRAPPED = IDX + agent._TAP_EXT_BLOCKS


def _vm(idx: int, state: str = "running") -> dict:
    return {"state": state, "tap": f"fctap{idx}", "tap_idx": idx,
            "ip": agent._tap_addresses(idx)[1]}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        agent._VMS.clear()
        agent._TAP_RESERVATIONS.clear()
        p = patch.object(agent, "_kernel_tap_addrs", return_value=[])
        self.kernel = p.start()
        self.addCleanup(p.stop)
        self.addCleanup(agent._VMS.clear)
        self.addCleanup(agent._TAP_RESERVATIONS.clear)


class Reservation(_Base):
    def test_wrap_really_collides(self) -> None:
        self.assertEqual(agent._tap_addresses(IDX), agent._tap_addresses(WRAPPED))

    def test_colliding_idx_rejected_with_sanitized_message(self) -> None:
        agent._reserve_tap("victim-sid", IDX)
        with self.assertRaises(agent.TapAddressConflict) as ctx:
            agent._reserve_tap("attacker", WRAPPED)
        self.assertNotIn("victim-sid", str(ctx.exception))
        self.assertIn("victim-sid", ctx.exception.detail)
        self.assertNotIn("attacker", agent._TAP_RESERVATIONS)

    def test_same_tap_name_of_other_sandbox_rejected(self) -> None:
        agent._reserve_tap("victim", IDX)
        with self.assertRaises(agent.TapAddressConflict):
            agent._reserve_tap("attacker", IDX)

    def test_distinct_blocks_allowed(self) -> None:
        agent._reserve_tap("a", IDX)
        agent._reserve_tap("b", IDX + 1)
        agent._reserve_tap("c", 7)
        self.assertEqual(len(agent._TAP_RESERVATIONS), 3)

    def test_rollback_restores_previous_own_reservation(self) -> None:
        agent._reserve_tap("me", IDX)
        rollback = agent._reserve_tap("me", IDX + 5)
        rollback()
        self.assertEqual(agent._TAP_RESERVATIONS["me"][0], f"fctap{IDX}")

    def test_inventory_failure_fails_closed(self) -> None:
        self.kernel.side_effect = agent.TapInventoryError("no ip")
        with self.assertRaises(agent.TapInventoryError):
            agent._reserve_tap("a", IDX)
        self.assertEqual(agent._TAP_RESERVATIONS, {})
        with patch.object(agent.subprocess, "run", side_effect=OSError("no ip")):
            with self.assertRaises(agent.TapInventoryError):
                _REAL_KERNEL_TAP_ADDRS()

    def test_kernel_devices(self) -> None:
        host_ip, _ = agent._tap_addresses(IDX)
        iface = ipaddress.ip_interface(f"{host_ip}/30")
        # 无主、名字不同但占着子网 → 冲突(不删别人的设备)
        self.kernel.return_value = [("fctap999", iface)]
        with self.assertRaises(agent.TapAddressConflict):
            agent._reserve_tap("a", IDX)
        # 无主同名设备 → 也冲突(不知道背后有没有活着的 VMM,不删不复用)
        self.kernel.return_value = [(f"fctap{IDX}", iface)]
        with self.assertRaises(agent.TapAddressConflict):
            agent._reserve_tap("a", IDX)
        # 自己持有的设备(如重启后从 runtime.json 恢复的预留)→ 允许
        agent._TAP_RESERVATIONS["a"] = (f"fctap{IDX}", agent._tap_block(IDX))
        agent._reserve_tap("a", IDX)
        # 别人持有的设备 → 冲突
        self.kernel.return_value = [(f"fctap{IDX}", iface)]
        with self.assertRaises(agent.TapAddressConflict):
            agent._reserve_tap("b", WRAPPED)

    def test_concurrent_reservations_of_one_subnet_admit_exactly_one(self) -> None:
        barrier = threading.Barrier(16)
        won, lost = [], []

        def worker(i: int) -> None:
            barrier.wait()
            try:
                agent._reserve_tap(f"sbx{i}", IDX + i * agent._TAP_EXT_BLOCKS)
                won.append(i)
            except agent.TapAddressConflict:
                lost.append(i)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(won), 1)
        self.assertEqual(len(lost), 15)
        self.assertEqual(list(agent._TAP_RESERVATIONS), [f"sbx{won[0]}"])

    def test_warm_source_transfer_and_rollback(self) -> None:
        agent._reserve_tap("warm-1", IDX)
        agent._VMS["warm-1"] = _vm(IDX, "suspended")
        rollback = agent._reserve_tap("real", IDX, "warm-1")
        self.assertIn("real", agent._TAP_RESERVATIONS)
        self.assertNotIn("warm-1", agent._TAP_RESERVATIONS)
        # 转移后来源不能再被别人(包括来源自己)拿走
        with self.assertRaises(agent.TapAddressConflict):
            agent._reserve_tap("warm-1", IDX)
        rollback()
        self.assertEqual(list(agent._TAP_RESERVATIONS), ["warm-1"])

    def test_running_warm_source_rejected_inside_handoff(self) -> None:
        agent._reserve_tap("warm-2", IDX)
        agent._VMS["warm-2"] = _vm(IDX, "running")
        with self.assertRaisesRegex(RuntimeError, "still running"):
            agent._reserve_tap("real", IDX, "warm-2")
        self.assertEqual(list(agent._TAP_RESERVATIONS), ["warm-2"])

    def test_setup_tap_requires_reservation(self) -> None:
        with patch.object(agent.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "not reserved"):
                agent._setup_tap(IDX, "nobody")
            agent._reserve_tap("other", IDX)
            with self.assertRaisesRegex(RuntimeError, "not reserved"):
                agent._setup_tap(IDX, "attacker")
        run.assert_not_called()

    def test_teardown_is_owner_checked(self) -> None:
        agent._reserve_tap("victim", IDX)
        with patch.object(agent, "_teardown_tap") as td:
            agent._teardown_owned_tap("attacker", f"fctap{IDX}")
            td.assert_not_called()
            agent._teardown_owned_tap("victim", f"fctap{IDX}")
            td.assert_called_once_with(f"fctap{IDX}")

    def test_destroy_releases_reservation(self) -> None:
        agent._reserve_tap("gone", IDX)
        with patch.object(agent, "_live_runtime_socket", return_value=None):
            agent.op_destroy({"id": "gone"})
        self.assertNotIn("gone", agent._TAP_RESERVATIONS)
        agent._reserve_tap("next", WRAPPED)

    def test_kernel_tap_addrs_parses_only_fctap_devices(self) -> None:
        out = (
            "2: eth0    inet 10.0.1.5/24 brd 10.0.1.255 scope global eth0\n"
            "12: fctap7    inet 172.18.7.1/30 scope global fctap7\n"
            "13: docker0    inet 172.17.0.1/16 scope global docker0\n"
        )
        with patch.object(agent.subprocess, "run", return_value=MagicMock(stdout=out)):
            self.assertEqual(_REAL_KERNEL_TAP_ADDRS(),
                             [("fctap7", ipaddress.ip_interface("172.18.7.1/30"))])


def _write_runtime(sid: str, vm: dict, owned_dirs: list[str] | None = None) -> None:
    os.makedirs(f"{agent.SBX_BASE}/{sid}", exist_ok=True)
    agent._persist_runtime_metadata(sid, {**vm, "owned_dirs": owned_dirs or []})


def _tuntap_argv(idx: int, sid: str) -> list[str]:
    """跑一遍 _setup_tap(subprocess 打桩),取出它真正下发的 `ip tuntap add` argv。"""
    calls = []

    def fake_run(argv, *a, **k):
        calls.append(argv)
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch.object(agent.subprocess, "run", side_effect=fake_run),
        patch.object(agent, "_host_iface", return_value="eth0"),
        patch.object(agent, "_disable_ipv6"),
    ):
        agent._setup_tap(idx, sid)
    adds = [c for c in calls if isinstance(c, list) and c[:3] == ["ip", "tuntap", "add"]]
    assert len(adds) == 1, calls
    return adds[0]


class TapOwner(_Base):
    """tap 必须归该沙盒 VMM 的 uid/gid(降权 firecracker 才能打开,别的 uid 打不开)。"""

    def test_tap_owned_by_sandbox_vmm_uid_and_gid(self) -> None:
        agent._reserve_tap("sbx-a", IDX)
        uid = str(agent._runtime_uid("sbx-a"))
        self.assertEqual(_tuntap_argv(IDX, "sbx-a"),
                         ["ip", "tuntap", "add", f"fctap{IDX}", "mode", "tap",
                          "user", uid, "group", uid])

    def test_owner_matches_launch_uid_and_differs_per_sandbox(self) -> None:
        agent._reserve_tap("sbx-a", IDX)
        agent._reserve_tap("sbx-b", IDX + 1)
        a, b = _tuntap_argv(IDX, "sbx-a"), _tuntap_argv(IDX + 1, "sbx-b")
        self.assertNotEqual(a[a.index("user") + 1], b[b.index("user") + 1])
        # 与 _launch_vmm 传给 jailer 的 --uid/--gid 同源
        uid = agent._runtime_uid("sbx-b")
        self.assertEqual((b[b.index("user") + 1], b[b.index("group") + 1]), (str(uid), str(uid)))

    def test_tuntap_add_failure_is_fatal(self) -> None:
        agent._reserve_tap("sbx-a", IDX)
        calls = []

        def fake_run(argv, *a, **k):
            calls.append(argv)
            rc = 1 if isinstance(argv, list) and argv[:3] == ["ip", "tuntap", "add"] else 0
            return MagicMock(returncode=rc, stdout="", stderr="File exists")

        with (
            patch.object(agent.subprocess, "run", side_effect=fake_run),
            patch.object(agent, "_host_iface", return_value="eth0"),
            patch.object(agent, "_disable_ipv6") as v6,
        ):
            with self.assertRaisesRegex(RuntimeError, "tuntap add .*File exists"):
                agent._setup_tap(IDX, "sbx-a")
        v6.assert_not_called()
        self.assertFalse(any(isinstance(c, list) and c[:3] == ["ip", "addr", "add"] for c in calls))


class RestartRecovery(_Base):
    def tearDown(self) -> None:
        for name in os.listdir(agent.SBX_BASE):
            shutil.rmtree(f"{agent.SBX_BASE}/{name}", ignore_errors=True)

    def test_suspended_reservations_survive_restart(self) -> None:
        _write_runtime("susp", _vm(IDX, "suspended"))
        _write_runtime("warm-a", _vm(IDX + 1, "suspended"))
        _write_runtime("claimed", _vm(IDX + 1, "running"),
                       [f"{agent.SBX_BASE}/claimed", f"{agent.SBX_BASE}/warm-a"])
        self.assertEqual(agent._recover_tap_reservations(), 2)
        self.assertEqual(set(agent._TAP_RESERVATIONS), {"susp", "claimed"})
        # 新分配撞上待恢复沙盒的 /30 → 409,而不是抢走地址
        with self.assertRaises(agent.TapAddressConflict):
            agent._reserve_tap("newcomer", WRAPPED)
        # 被恢复的沙盒自己 resume 不受影响
        agent._reserve_tap("susp", IDX)


class CreatePaths(_Base):
    def tearDown(self) -> None:
        for name in os.listdir(agent.SBX_BASE):
            shutil.rmtree(f"{agent.SBX_BASE}/{name}", ignore_errors=True)

    def test_create_conflict_writes_nothing(self) -> None:
        agent._reserve_tap("victim", IDX)
        with self.assertRaises(agent.TapAddressConflict):
            agent._create_reserved("attacker", {}, WRAPPED, 1, 128, "vmlinux", {})
        self.assertFalse(os.path.exists(f"{agent.SBX_BASE}/attacker"))

    def test_create_failure_rolls_back_reservation(self) -> None:
        with patch.object(agent, "_create_with_tap", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                agent._create_reserved("c1", {}, IDX, 1, 128, "vmlinux", {})
        self.assertEqual(agent._TAP_RESERVATIONS, {})

    def _template(self) -> tuple[str, dict]:
        tdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tdir, True)
        for name in ("vm.mem", "vm.snapshot", "rootfs.ext4"):
            Path(tdir, name).write_bytes(b"x" * 16)
        return tdir, {"source_id": "tplsrc", "sha256": "0" * 64, "vcpus": 1}

    @staticmethod
    def _fake_run(argv, *a, **k):
        if argv[:1] == ["cp"]:
            shutil.copyfile(argv[-2], argv[-1])
        return MagicMock(returncode=0, stdout="", stderr="")

    def test_template_never_deletes_preexisting_state(self) -> None:
        tdir, meta = self._template()
        snap = Path(agent.SBX_BASE, "t3", "snap")
        snap.mkdir(parents=True)
        (snap / "vm.mem.base").write_bytes(b"precious")
        with self.assertRaisesRegex(RuntimeError, "already has local state"):
            agent._create_from_template_reserved("t3", tdir, IDX, meta, "tplsrc")
        self.assertEqual((snap / "vm.mem.base").read_bytes(), b"precious")
        self.assertEqual(agent._TAP_RESERVATIONS, {})

    def test_template_conflict_writes_nothing(self) -> None:
        tdir, meta = self._template()
        agent._reserve_tap("victim", IDX)
        with self.assertRaises(agent.TapAddressConflict):
            agent._create_from_template_reserved("t1", tdir, WRAPPED, meta, "tplsrc")
        self.assertFalse(os.path.exists(f"{agent.SBX_BASE}/t1"))

    def test_template_failure_rolls_back_artifacts_so_retry_works(self) -> None:
        tdir, meta = self._template()
        with (
            patch.object(agent.subprocess, "run", side_effect=self._fake_run),
            patch.object(agent, "_setup_tap_locked",
                         side_effect=lambda i, _uid: (f"fctap{i}", *agent._tap_addresses(i))),
            patch.object(agent, "_launch_vmm", side_effect=RuntimeError("vmm boom")),
            patch.object(agent, "_teardown_tap"),
        ):
            with self.assertRaisesRegex(RuntimeError, "vmm boom"):
                agent._create_from_template_reserved("t2", tdir, IDX, meta, "tplsrc")
            self.assertFalse(os.path.exists(f"{agent.SBX_BASE}/t2"))
            self.assertEqual(agent._TAP_RESERVATIONS, {})
            # 同 id + 新 tap_idx 重试:不会卡在 os.link 的 FileExistsError
            with self.assertRaisesRegex(RuntimeError, "vmm boom"):
                agent._create_from_template_reserved("t2", tdir, IDX + 1, meta, "tplsrc")

    def test_resume_conflict_before_touching_snapshot(self) -> None:
        agent._reserve_tap("victim", IDX)
        snap = f"{agent.SBX_BASE}/r1/snap"
        with patch.object(agent, "_record_snapshot_verification") as verify:
            with self.assertRaises(agent.TapAddressConflict):
                agent._op_resume_impl({
                    "id": "r1", "snapshot_local_path": snap,
                    "rootfs_path": f"{agent.SBX_BASE}/r1/rootfs.ext4",
                    "tap_idx": WRAPPED,
                })
        verify.assert_not_called()

    def test_resume_failure_keeps_own_suspended_reservation(self) -> None:
        agent._reserve_tap("r2", IDX)
        snap = f"{agent.SBX_BASE}/r2/snap"
        with patch.object(agent, "_resume_with_tap", side_effect=RuntimeError("load failed")):
            with self.assertRaises(RuntimeError):
                agent._op_resume_impl({
                    "id": "r2", "snapshot_local_path": snap,
                    "rootfs_path": f"{agent.SBX_BASE}/r2/rootfs.ext4", "tap_idx": IDX,
                })
        self.assertEqual(agent._TAP_RESERVATIONS["r2"][0], f"fctap{IDX}")


class SshFallback(_Base):
    def test_ssh_argv_is_device_bound(self) -> None:
        argv = agent._guest_ssh_argv(_vm(5), "id", 5)
        proxy = next(a for a in argv if a.startswith("ProxyCommand="))
        self.assertIn("guest_relay.py", proxy)
        self.assertIn(" 172.18.5.2 22 fctap5 5", proxy)
        self.assertEqual(argv[-3:], ["root@172.18.5.2", "--", "id"])
        self.assertIsNone(agent._guest_ssh_argv({**_vm(5), "tap": "", "tap_idx": 0}, "id", 5))
        self.assertIsNone(agent._guest_ssh_argv({**_vm(5), "tap": "eth0; rm -rf /"}, "id", 5))

    def test_exec_fallback_uses_device_bound_ssh(self) -> None:
        agent._VMS["e1"] = {**_vm(5), "dir": f"{agent.SBX_BASE}/e1-nodir"}
        with patch.object(agent, "_run_bounded",
                          return_value=MagicMock(returncode=0, stdout="hi", stderr="")) as run:
            out = agent.op_exec({"id": "e1", "cmd": "echo hi"})
        self.assertEqual(out["stdout"], "hi")
        argv = run.call_args[0][0]
        self.assertTrue(any(a.startswith("ProxyCommand=") and "fctap5" in a for a in argv))

    def test_exec_without_known_tap_does_not_ssh(self) -> None:
        agent._VMS["e2"] = {**_vm(5), "tap": "", "tap_idx": 0,
                            "dir": f"{agent.SBX_BASE}/e2-nodir"}
        with patch.object(agent.subprocess, "run") as run, \
                patch.object(agent, "_run_bounded") as bounded:
            with self.assertRaises(RuntimeError):
                agent.op_exec({"id": "e2", "cmd": "id"})
        run.assert_not_called()
        bounded.assert_not_called()

    def test_juicefs_suspend_flush_uses_device_bound_ssh(self) -> None:
        agent._VMS["j1"] = {**_vm(6), "sock": "/nonexistent"}

        class Stop(Exception):
            pass

        with (
            patch.object(agent, "JUICEFS_ENABLED", True),
            patch.object(agent, "_vmm_writable_dir"),
            patch.object(agent, "_fc", side_effect=Stop()),
            patch.object(agent.subprocess, "run") as run,
        ):
            with self.assertRaises(Stop):
                agent.op_suspend({"id": "j1",
                                  "snapshot_local_path": f"{agent.SBX_BASE}/j1/snap"})
        argv = run.call_args[0][0]
        self.assertEqual(argv[0], "ssh")
        self.assertTrue(any(a.startswith("ProxyCommand=") and "fctap6" in a for a in argv))


class GuestRelay(unittest.TestCase):
    def test_connect_binds_before_connect_and_fails_closed(self) -> None:
        sock = MagicMock()
        with patch.object(guest_relay.socket, "socket", return_value=sock):
            self.assertIs(guest_relay.connect("172.18.5.2", 80, "fctap5", 3), sock)
        names = [c[0] for c in sock.method_calls]
        self.assertLess(names.index("setsockopt"), names.index("connect"))
        sock.setsockopt.assert_called_once_with(
            socket.SOL_SOCKET, guest_relay.SO_BINDTODEVICE, b"fctap5\0")
        for bad in ("", "eth0", "fctap5;x"):
            with patch.object(guest_relay.socket, "socket") as mk:
                with self.assertRaises(OSError):
                    guest_relay.connect("172.18.5.2", 80, bad, 3)
            mk.assert_not_called()

    def test_connect_closes_socket_on_failure(self) -> None:
        sock = MagicMock()
        sock.connect.side_effect = OSError("unreachable")
        with patch.object(guest_relay.socket, "socket", return_value=sock):
            with self.assertRaises(OSError):
                guest_relay.connect("172.18.5.2", 80, "fctap5", 3)
        sock.close.assert_called_once()

    def test_relay_pumps_both_directions(self) -> None:
        a, b = socket.socketpair()
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        t = threading.Thread(target=guest_relay._relay, args=(a, in_r, out_w), daemon=True)
        t.start()
        os.write(in_w, b"to-guest")
        self.assertEqual(b.recv(64), b"to-guest")
        b.sendall(b"from-guest")
        self.assertEqual(os.read(out_r, 64), b"from-guest")
        os.close(in_w)
        b.close()
        t.join(5)
        self.assertFalse(t.is_alive())
        for fd in (in_r, out_r, out_w):
            os.close(fd)
        a.close()

    def test_relay_exits_when_guest_never_closes_after_stdin_eof(self) -> None:
        a, b = socket.socketpair()
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        os.close(in_w)  # ssh 已退出
        t = threading.Thread(target=guest_relay._relay, args=(a, in_r, out_w, 0.3),
                             daemon=True)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive())  # guest(b)一直不关,relay 仍在有限时间内退出
        for fd in (in_r, out_r, out_w):
            os.close(fd)
        a.close()
        b.close()

    def test_http_connection_uses_bound_connect(self) -> None:
        sock = MagicMock()
        with patch.object(agent, "_connect_guest", return_value=sock) as cg:
            conn = agent._GuestHTTPConnection("172.18.5.2", 8080, "fctap5", 7)
            conn.connect()
        cg.assert_called_once_with("172.18.5.2", 8080, "fctap5", 7)

    def test_target_requires_running_and_known_tap(self) -> None:
        agent._VMS.clear()
        self.addCleanup(agent._VMS.clear)
        agent._VMS["a"] = _vm(IDX)
        self.assertEqual(agent._guest_target_for("a"),
                         (agent._tap_addresses(IDX)[1], f"fctap{IDX}"))
        agent._VMS["s"] = _vm(IDX + 1, "suspended")
        self.assertIsNone(agent._guest_target_for("s"))
        agent._VMS["r"] = {**_vm(IDX), "tap": ""}
        self.assertEqual(agent._guest_target_for("r")[1], f"fctap{IDX}")
        agent._VMS["bad"] = {**_vm(IDX), "tap": "", "ip": "172.18.99.2"}
        self.assertIsNone(agent._guest_target_for("bad"))


_KEY = b"k" * 48


def _signed(method: str, target: str, body: bytes = b"") -> dict:
    ts, nonce = str(int(time.time())), uuid.uuid4().hex
    sha = hashlib.sha256(body).hexdigest()
    return {
        agent_auth.HEADER_TIMESTAMP: ts,
        agent_auth.HEADER_NONCE: nonce,
        agent_auth.HEADER_CONTENT_SHA256: sha,
        agent_auth.HEADER_SIGNATURE: agent_auth.sign(_KEY, ts, nonce, method, target, sha),
    }


class HandlerWiring(unittest.TestCase):
    """真实 Handler + 真实 socket:反代/WS 都经 _connect_guest(sid 的 tap),409 文案不泄露。"""

    def setUp(self) -> None:
        agent._VMS.clear()
        self.addCleanup(agent._VMS.clear)
        for p in (
            patch.object(agent, "_AUTH", agent_auth.Verifier(_KEY)),
            patch.object(agent, "_check_caller_allowed", return_value=True),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), agent.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.calls: list[tuple] = []

    def _fake_connect(self, upstream_port: int):
        def connect(ip, port, tap, timeout):
            self.calls.append((ip, port, tap))
            return socket.create_connection(("127.0.0.1", upstream_port), timeout=timeout)
        return connect

    def _request(self, method: str, target: str, body: bytes = b"", extra=None):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {**_signed(method, target, body), **(extra or {})}
        conn.request(method, target, body=body or None, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_http_proxy_goes_through_sandbox_tap(self) -> None:
        class Upstream(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = f"guest:{self.path}".encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass

        up = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)
        agent._VMS["web"] = _vm(5)
        with patch.object(agent, "_connect_guest", side_effect=self._fake_connect(up.server_address[1])):
            status, data = self._request("GET", "/proxy/web/8080/hello?q=1")
        self.assertEqual((status, data), (200, b"guest:/hello?q=1"))
        self.assertEqual(self.calls, [("172.18.5.2", 8080, "fctap5")])

    def test_proxy_without_known_tap_is_404(self) -> None:
        agent._VMS["web"] = {**_vm(5), "tap": "", "tap_idx": 0}
        with patch.object(agent, "_connect_guest") as cg:
            status, _ = self._request("GET", "/proxy/web/8080/")
        self.assertEqual(status, 404)
        cg.assert_not_called()

    def test_websocket_tunnel_goes_through_sandbox_tap(self) -> None:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)

        def ws_upstream():
            conn, _ = listener.accept()
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += conn.recv(4096)
            import base64
            accept = base64.b64encode(hashlib.sha1(
                b"dGhlIHNhbXBsZSBub25jZQ==258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                         b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
            conn.sendall(conn.recv(64))
            conn.close()

        threading.Thread(target=ws_upstream, daemon=True).start()
        agent._VMS["ws"] = _vm(9)
        target = "/proxy/ws/7681/ws"
        headers = {**_signed("GET", target), "Host": "x", "Connection": "Upgrade",
                   "Upgrade": "websocket", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
                   "Sec-WebSocket-Version": "13"}
        with patch.object(agent, "_connect_guest",
                          side_effect=self._fake_connect(listener.getsockname()[1])):
            client = socket.create_connection(("127.0.0.1", self.port), timeout=10)
            req = f"GET {target} HTTP/1.1\r\n" + "".join(
                f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
            client.sendall(req.encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += client.recv(4096)
            self.assertIn(b" 101 ", buf.split(b"\r\n", 1)[0])
            client.sendall(b"ping")
            self.assertEqual(client.recv(64), b"ping")
            client.close()
        self.assertEqual(self.calls, [("172.18.9.2", 7681, "fctap9")])

    def test_conflict_is_typed_409_without_other_sandbox_id(self) -> None:
        body = json.dumps({"id": "attacker", "tap_idx": WRAPPED}).encode()
        with patch.object(agent, "op_create",
                          side_effect=agent.TapAddressConflict("reserved by victim-xyz")):
            status, data = self._request("POST", "/vm/create", body,
                                         {"Content-Type": "application/json"})
        self.assertEqual(status, 409)
        payload = json.loads(data)
        self.assertEqual(payload["reason"], "tap_address_conflict")
        self.assertNotIn("victim-xyz", data.decode())

    def test_quarantine_is_typed_409_tap_quarantined(self) -> None:
        body = json.dumps({"id": "x", "tap_idx": 3}).encode()
        with patch.object(agent, "op_create", side_effect=agent.TapQuarantined("q by victim-xyz")):
            status, data = self._request("POST", "/vm/create", body,
                                         {"Content-Type": "application/json"})
        self.assertEqual((status, json.loads(data)["reason"]), (409, "tap_quarantined"))
        self.assertNotIn("victim-xyz", data.decode())

    def test_busy_is_typed_409(self) -> None:
        body = json.dumps({"id": "x", "tap_idx": 3}).encode()
        with patch.object(agent, "op_resume", side_effect=agent.SandboxBusy("warm-secret")):
            status, data = self._request("POST", "/vm/resume", body,
                                         {"Content-Type": "application/json"})
        self.assertEqual((status, json.loads(data)["reason"]), (409, "sandbox_busy"))
        self.assertNotIn("warm-secret", data.decode())

    def test_inventory_failure_is_503(self) -> None:
        body = json.dumps({"id": "x", "tap_idx": 3}).encode()
        with patch.object(agent, "op_create", side_effect=agent.TapInventoryError("x")):
            status, data = self._request("POST", "/vm/create", body,
                                         {"Content-Type": "application/json"})
        self.assertEqual((status, json.loads(data)["reason"]), (503, "tap_inventory_unavailable"))


class HandoffAndCleanup(_Base):
    """暖池接管的并发围栏、原子 teardown、VMM 未确认停止时的持久隔离。"""

    def tearDown(self) -> None:
        agent._TAP_QUARANTINE.clear()
        agent._TAP_QUARANTINE_DIRS.clear()
        for name in os.listdir(agent.SBX_BASE):
            shutil.rmtree(f"{agent.SBX_BASE}/{name}", ignore_errors=True)

    def _resume_body(self, sid: str, source: str) -> dict:
        return {"id": sid, "snapshot_local_path": f"{agent.SBX_BASE}/{source}/snap",
                "rootfs_path": f"{agent.SBX_BASE}/{source}/rootfs.ext4", "tap_idx": IDX}

    def test_claim_is_fenced_while_source_has_an_operation_in_flight(self) -> None:
        agent._reserve_tap("warm-z", IDX)
        agent._VMS["warm-z"] = _vm(IDX, "suspended")  # 仍是 suspended,但它自己正在 resume
        holding, release = threading.Event(), threading.Event()

        def source_op():
            with agent._vm_operation_lock("warm-z"):
                holding.set()
                release.wait(5)

        t = threading.Thread(target=source_op)
        t.start()
        holding.wait(5)
        try:
            with patch.object(agent, "_resume_with_tap") as inner:
                with self.assertRaises(agent.SandboxBusy):
                    agent._op_resume_impl(self._resume_body("real-z", "warm-z"))
            inner.assert_not_called()
            self.assertEqual(list(agent._TAP_RESERVATIONS), ["warm-z"])  # 未转移
        finally:
            release.set()
            t.join(5)
        # 来源空闲后可以接管
        def registered(sid, *a, **k):
            agent._VMS[sid] = _vm(IDX)
            agent._VMS.pop("warm-z", None)
            return {"ok": True}

        with patch.object(agent, "_resume_with_tap", side_effect=registered):
            self.assertEqual(agent._op_resume_impl(self._resume_body("real-z", "warm-z")),
                             {"ok": True})
        self.assertEqual(list(agent._TAP_RESERVATIONS), ["real-z"])

    def test_concurrent_claims_of_one_source_admit_one(self) -> None:
        agent._reserve_tap("warm-y", IDX)
        agent._VMS["warm-y"] = _vm(IDX, "suspended")
        gate = threading.Event()
        results: list[str] = []

        def slow(sid, *a, **k):
            gate.wait(5)
            raise RuntimeError("load failed")

        def claim(sid):
            try:
                with agent._vm_operation_lock(sid):
                    agent._op_resume_impl(self._resume_body(sid, "warm-y"))
            except agent.SandboxBusy:
                results.append("busy")
            except agent.TapAddressConflict:
                results.append("conflict")
            except RuntimeError:
                results.append("failed")

        with patch.object(agent, "_resume_with_tap", side_effect=slow):
            first = threading.Thread(target=claim, args=("real-1",))
            first.start()
            time.sleep(0.3)
            claim("real-2")              # 第一个 claim 还握着来源的锁
            gate.set()
            first.join(5)
        self.assertEqual(sorted(results), ["busy", "failed"])
        self.assertEqual(list(agent._TAP_RESERVATIONS), ["warm-y"])  # 失败后还给来源

    def test_teardown_check_and_delete_are_atomic(self) -> None:
        agent._reserve_tap("own", IDX)
        seen = []
        with patch.object(agent, "_teardown_tap",
                          side_effect=lambda tap: seen.append(agent._TAP_ADDR_LOCK.locked())):
            agent._teardown_owned_tap("own", f"fctap{IDX}")
        self.assertEqual(seen, [True])

    def test_unconfirmed_stop_quarantines_reservation_durably(self) -> None:
        os.makedirs(f"{agent.SBX_BASE}/q1")
        with (
            patch.object(agent, "_create_with_tap", side_effect=RuntimeError("boom")),
            # 预留之前的预检单独测(vmm_stop_test);这里测的是预留之后的失败路径。
            patch.object(agent, "_preflight_runtimes_stopped"),
            patch.object(agent, "_confirm_vmm_stopped", return_value=False),
        ):
            with self.assertRaises(RuntimeError):
                agent._create_reserved("q1", {}, IDX, 1, 128, "vmlinux", {})
        self.assertIn("q1", agent._TAP_RESERVATIONS)
        self.assertIn("q1", agent._TAP_QUARANTINE)
        self.assertTrue(os.path.exists(f"{agent.SBX_BASE}/q1/{agent._TAP_QUARANTINE_FILE}"))
        # 隔离期间:别人拿不到这个 /30,同一 sid 的重试也被拒
        with self.assertRaises(agent.TapAddressConflict):
            agent._reserve_tap("other", WRAPPED)
        with self.assertRaises(agent.TapAddressConflict):
            agent._reserve_tap("q1", IDX + 7)
        # 节点重启:隔离从磁盘恢复
        agent._TAP_RESERVATIONS.clear()
        agent._TAP_QUARANTINE.clear()
        agent._recover_tap_reservations()
        self.assertIn("q1", agent._TAP_QUARANTINE)
        self.assertEqual(agent._TAP_RESERVATIONS["q1"][1], agent._tap_block(IDX))
        # destroy 确认不了停止 → 报错,什么都不删
        with (
            patch.object(agent, "_confirm_vmm_stopped", return_value=False),
            patch.object(agent, "_live_runtime_socket", return_value=None),
        ):
            with self.assertRaises(RuntimeError):
                agent.op_destroy({"id": "q1"})
        self.assertTrue(os.path.isdir(f"{agent.SBX_BASE}/q1"))
        self.assertIn("q1", agent._TAP_RESERVATIONS)
        # 确认停止后 destroy 才清理并解除隔离
        with patch.object(agent, "_live_runtime_socket", return_value=None):
            agent.op_destroy({"id": "q1"})
        self.assertNotIn("q1", agent._TAP_RESERVATIONS)
        self.assertNotIn("q1", agent._TAP_QUARANTINE)
        self.assertFalse(os.path.exists(f"{agent.SBX_BASE}/q1"))

    def test_resume_unconfirmed_stop_keeps_reservation(self) -> None:
        with (
            patch.object(agent, "_resume_with_tap", side_effect=RuntimeError("load")),
            # 预留之前的预检单独测(vmm_stop_test);这里测的是预留之后的失败路径。
            patch.object(agent, "_preflight_runtimes_stopped"),
            patch.object(agent, "_confirm_vmm_stopped", return_value=False),
        ):
            with self.assertRaises(RuntimeError):
                agent._op_resume_impl(self._resume_body("q2", "q2"))
        self.assertIn("q2", agent._TAP_QUARANTINE)
        self.assertIn("q2", agent._TAP_RESERVATIONS)

    def test_template_unconfirmed_stop_keeps_files(self) -> None:
        tdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tdir, True)
        for name in ("vm.mem", "vm.snapshot", "rootfs.ext4"):
            Path(tdir, name).write_bytes(b"x")
        meta = {"source_id": "tplsrc", "sha256": "0" * 64, "vcpus": 1}

        def fake_run(argv, *a, **k):
            if argv[:1] == ["cp"]:
                shutil.copyfile(argv[-2], argv[-1])
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch.object(agent.subprocess, "run", side_effect=fake_run),
            patch.object(agent, "_setup_tap_locked",
                         side_effect=lambda i, _uid: (f"fctap{i}", *agent._tap_addresses(i))),
            patch.object(agent, "_launch_vmm", side_effect=RuntimeError("vmm boom")),
            patch.object(agent, "_teardown_tap"),
            # 预留之前的预检单独测(vmm_stop_test);这里测的是预留之后的失败路径。
            patch.object(agent, "_preflight_runtimes_stopped"),
            patch.object(agent, "_confirm_vmm_stopped", return_value=False),
        ):
            with self.assertRaises(RuntimeError):
                agent._create_from_template_reserved("q3", tdir, IDX, meta, "tplsrc")
        self.assertTrue(os.path.exists(f"{agent.SBX_BASE}/q3/snap/vm.mem.base"))
        self.assertIn("q3", agent._TAP_QUARANTINE)

    def test_destroying_adopted_warm_source_keeps_claimed_vm_files(self) -> None:
        warm_dir, real_dir = f"{agent.SBX_BASE}/warm-k", f"{agent.SBX_BASE}/real-k"
        os.makedirs(f"{warm_dir}/snap")
        os.makedirs(real_dir)
        Path(warm_dir, "rootfs.ext4").write_bytes(b"in use")
        agent._VMS["real-k"] = {**_vm(IDX), "dir": real_dir, "owned_dirs": [real_dir, warm_dir]}
        with patch.object(agent, "_live_runtime_socket", return_value=None):
            agent.op_destroy({"id": "warm-k"})
        self.assertTrue(os.path.exists(f"{warm_dir}/rootfs.ext4"))

    def test_quarantined_claim_protects_warm_source_dir(self) -> None:
        warm_dir = f"{agent.SBX_BASE}/warm-q"
        os.makedirs(f"{warm_dir}/snap")
        Path(warm_dir, "rootfs.ext4").write_bytes(b"mapped by leaked vmm")
        agent._reserve_tap("warm-q", IDX)
        agent._VMS["warm-q"] = _vm(IDX, "suspended")
        with (
            patch.object(agent, "_resume_with_tap", side_effect=RuntimeError("load")),
            # 预留之前的预检单独测(vmm_stop_test);这里测的是预留之后的失败路径。
            patch.object(agent, "_preflight_runtimes_stopped"),
            patch.object(agent, "_confirm_vmm_stopped", return_value=False),
        ):
            with self.assertRaises(RuntimeError):
                agent._op_resume_impl(self._resume_body("real-q", "warm-q"))
        self.assertIn("real-q", agent._TAP_QUARANTINE)
        agent._VMS.pop("warm-q", None)
        with patch.object(agent, "_live_runtime_socket", return_value=None):
            agent.op_destroy({"id": "warm-q"})      # 控制面丢弃 warm 记录
        self.assertTrue(os.path.exists(f"{warm_dir}/rootfs.ext4"))
        # 重启后保护依然在(隔离标记里记了目录)
        agent._TAP_QUARANTINE.clear()
        agent._TAP_QUARANTINE_DIRS.clear()
        agent._TAP_RESERVATIONS.clear()
        agent._recover_tap_reservations()
        self.assertEqual(agent._TAP_QUARANTINE_DIRS["real-q"], [warm_dir])

    def test_confirm_vmm_stopped(self) -> None:
        with patch.object(agent, "VMM_LAUNCH_MODE", "host-systemd"):
            with patch.object(agent, "_runtime_status", return_value=dict(STOPPED_PROOF)):
                self.assertTrue(agent._confirm_vmm_stopped("x", timeout=0))
            with patch.object(agent, "_runtime_status", return_value={"active": False}):  # 无明确 stopped
                self.assertFalse(agent._confirm_vmm_stopped("x", timeout=0))
            with patch.object(agent, "_runtime_status", return_value={"active": True}):
                self.assertFalse(agent._confirm_vmm_stopped("x", timeout=0))
            with patch.object(agent, "_runtime_status", side_effect=RuntimeError("ctl down")):
                self.assertFalse(agent._confirm_vmm_stopped("x", timeout=0))
        with patch.object(agent, "VMM_LAUNCH_MODE", "legacy"):
            with patch.object(agent, "_legacy_vmm_pid", return_value=123):
                self.assertFalse(agent._confirm_vmm_stopped("x", timeout=0))
            with patch.object(agent, "_legacy_vmm_pid", return_value=None):
                self.assertTrue(agent._confirm_vmm_stopped("x", timeout=0))


class RecoveryMountReentry(_Base):
    def _mount(self, mounted_device: str):
        def run(argv, *a, **k):
            if argv[0] == "findmnt":
                return MagicMock(stdout=mounted_device + "\n", returncode=0)
            return MagicMock(stdout="", returncode=0)
        return (patch.object(agent, "_state_volume_device", return_value="/dev/nvme1n1"),
                patch.object(agent.subprocess, "run", side_effect=run))

    def test_same_volume_reentry_is_idempotent_with_resident_peers(self) -> None:
        agent._VMS["peer"] = _vm(5)  # 上一轮迁回已在本机 resume 的沙盒
        dev, run = self._mount("/dev/nvme1n1")
        with dev, run:
            out = agent.op_recovery_mount({"volume_id": "vol-0123456789abcdef0"})
        self.assertTrue(out["already_mounted"])

    def test_new_volume_still_rejected_with_residents(self) -> None:
        agent._VMS["peer"] = _vm(5)
        dev, run = self._mount("/dev/nvme9n1")
        with dev, run:
            with self.assertRaisesRegex(RuntimeError, "resident sandboxes"):
                agent.op_recovery_mount({"volume_id": "vol-0123456789abcdef0"})


def _can_netns() -> bool:
    return (sys.platform.startswith("linux") and os.geteuid() == 0
            and shutil.which("ip") is not None)


@unittest.skipUnless(_can_netns(), "needs Linux root + iproute2 (netns/veth)")
class LinuxDeviceBinding(unittest.TestCase):
    """真实内核:两个 netns 各挂一对 veth,宿主侧两块网卡配同一个 /30(模拟重复地址)。
    纯 IP 路由会走先装的那条;SO_BINDTODEVICE 必须送到指定设备背后的 guest。"""

    NETS = ("sbxA", "sbxB")

    def setUp(self) -> None:
        self.tag = uuid.uuid4().hex[:4]

        def sh(*argv):
            subprocess.run(argv, check=True, capture_output=True)

        self.sh = sh
        self.devs = {}
        for name in self.NETS:
            ns, peer = f"{name}{self.tag}", "eth0"
            host = f"fctap{9000 + len(self.devs)}"
            sh("ip", "netns", "add", ns)
            self.addCleanup(subprocess.run, ["ip", "netns", "del", ns], capture_output=True)
            sh("ip", "link", "add", host, "type", "veth", "peer", "name", f"p{ns}")
            self.addCleanup(subprocess.run, ["ip", "link", "del", host], capture_output=True)
            sh("ip", "link", "set", f"p{ns}", "netns", ns)
            sh("ip", "netns", "exec", ns, "ip", "link", "set", f"p{ns}", "name", peer)
            sh("ip", "netns", "exec", ns, "ip", "addr", "add", "10.250.0.2/30", "dev", peer)
            sh("ip", "netns", "exec", ns, "ip", "link", "set", peer, "up")
            sh("ip", "netns", "exec", ns, "ip", "link", "set", "lo", "up")
            sh("ip", "addr", "add", "10.250.0.1/30", "dev", host)
            sh("ip", "link", "set", host, "up")
            self.devs[name] = (ns, host)
        self.servers = []
        for name, (ns, _) in self.devs.items():
            code = ("import socket;s=socket.socket();"
                    "s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);"
                    "s.bind(('10.250.0.2',8080));s.listen(4)\n"
                    "while True:\n c,_=s.accept();c.sendall(%r);c.close()" % name.encode())
            proc = subprocess.Popen(["ip", "netns", "exec", ns, sys.executable, "-c", code])
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)
        for _, host in self.devs.values():  # 等两个 guest 端监听就绪
            deadline = time.monotonic() + 10
            while True:
                try:
                    guest_relay.connect("10.250.0.2", 8080, host, 1).close()
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.1)

    def _hello(self, tap: str) -> bytes:
        sock = guest_relay.connect("10.250.0.2", 8080, tap, 5)
        try:
            return sock.recv(16)
        finally:
            sock.close()

    def test_bound_connection_reaches_the_named_device_only(self) -> None:
        for name, (_, host) in self.devs.items():
            self.assertEqual(self._hello(host), name.encode())

    def test_plain_ip_routing_is_ambiguous(self) -> None:
        # 对照组:不绑设备时两次都去同一个(先装路由的)guest —— 证明上面的断言有意义。
        got = set()
        for _ in range(2):
            with socket.create_connection(("10.250.0.2", 8080), timeout=5) as sock:
                got.add(sock.recv(16))
        self.assertEqual(len(got), 1)

    def test_ssh_proxy_relay_script_is_device_bound(self) -> None:
        for name, (_, host) in self.devs.items():
            out = subprocess.run(
                [sys.executable, str(_HERE / "guest_relay.py"), "10.250.0.2", "8080", host, "5"],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True,
            ).stdout
            self.assertEqual(out, name.encode())

    def test_unknown_device_fails(self) -> None:
        with self.assertRaises(OSError):
            self._hello("fctap8999")


_TUN_OPEN = """
import fcntl, os, struct, sys
uid = int(sys.argv[2])
os.setgroups([]); os.setgid(uid); os.setuid(uid)
fd = os.open("/dev/net/tun", os.O_RDWR)
try:
    # TUNSETIFF, IFF_TAP | IFF_NO_PI | IFF_VNET_HDR(firecracker 的打开方式)
    fcntl.ioctl(fd, 0x400454ca, struct.pack("16sH22x", sys.argv[1].encode(), 0x0002 | 0x1000 | 0x4000))
except OSError as e:
    sys.exit(e.errno)
"""


@unittest.skipUnless(_can_netns() and os.path.exists("/dev/net/tun"),
                     "needs Linux root + iproute2 + /dev/net/tun")
class LinuxTapOwner(_Base):
    """真实内核:按 _setup_tap 下发的 argv 在独立 netns 里建 tap,
    该沙盒的 VMM uid 能 TUNSETIFF 打开,别的 uid 得 EPERM。"""

    def setUp(self) -> None:
        super().setUp()
        self.ns = f"sbxtap{uuid.uuid4().hex[:4]}"
        subprocess.run(["ip", "netns", "add", self.ns], check=True, capture_output=True)
        self.addCleanup(subprocess.run, ["ip", "netns", "del", self.ns], capture_output=True)

    def _open_as(self, tap: str, uid: int) -> int:
        return subprocess.run(
            ["ip", "netns", "exec", self.ns, sys.executable, "-c", _TUN_OPEN, tap, str(uid)],
            capture_output=True, timeout=10,
        ).returncode

    def test_only_sandbox_vmm_uid_can_open_its_tap(self) -> None:
        import errno
        agent._reserve_tap("sbx-a", IDX)
        agent._reserve_tap("sbx-b", IDX + 1)
        argv = _tuntap_argv(IDX, "sbx-a")
        subprocess.run(["ip", "netns", "exec", self.ns, *argv], check=True, capture_output=True)
        tap, uid, other = argv[3], agent._runtime_uid("sbx-a"), agent._runtime_uid("sbx-b")
        owner = subprocess.run(["ip", "netns", "exec", self.ns, "cat", f"/sys/class/net/{tap}/owner"],
                               check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(owner, str(uid))
        self.assertEqual(self._open_as(tap, uid), 0)
        self.assertEqual(self._open_as(tap, other), errno.EPERM)


if __name__ == "__main__":
    unittest.main()
