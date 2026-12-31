#!/usr/bin/env python3
"""VMM 停止确认(Continuum #1/#5 round 4):

只有"明确已停"(systemd inactive/failed + MainPID=0 + cgroup 为空 + 无遗留 legacy 进程)才算停;
deactivating / 状态读不到 / cgroup 非空 / 遗留进程一律是"未确认",destroy 因此什么都不删。
脚本部分用假 systemctl + 临时 cgroup 目录真实执行 scripts/sbx-vmm-runtime。
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

HERE = pathlib.Path(__file__).resolve().parent
# helper status 的完整停止证明(Continuum combined review Medium 2):只有 stopped=true 不够。
STOPPED_PROOF = {"active": False, "stopped": True, "cgroup_empty": True,
                 "active_state": "inactive", "pid": 0}
sys.path.insert(0, str(HERE))
_TMP = tempfile.TemporaryDirectory()
os.environ.update({"SBX_BASE": _TMP.name, "NODE_AGENT_AUTH_KEY": "k" * 48})

_SPEC = importlib.util.spec_from_file_location("node_agent_main_vmmstop", HERE / "main.py")
assert _SPEC and _SPEC.loader
agent = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(agent)

HELPER = HERE.parent / "scripts" / "sbx-vmm-runtime"
# helper status 的完整"明确已停"证明(所有严格字段)。
FULL_STOP_PROOF = dict(STOPPED_PROOF)

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
case "$1" in
  show)
    [[ -z "${FAKE_SHOW_FAIL:-}" ]] || exit 1
    if [[ -n "${FAKE_STATE_DIR:-}" && -f "$FAKE_STATE_DIR/$2" ]]; then cat "$FAKE_STATE_DIR/$2"; exit 0; fi
    if [[ " $* " == *" --value "* ]]; then sed -n 's/^MainPID=//p' "$FAKE_STATE"
    else cat "$FAKE_STATE"; fi ;;
  stop)
    [[ "${FAKE_STOP_RC:-0}" == "0" ]] || exit "$FAKE_STOP_RC"
    [[ -z "${FAKE_AFTER_STOP:-}" ]] || cp "$FAKE_AFTER_STOP" "$FAKE_STATE"
    exit 0 ;;
  *) exit 0 ;;
esac
"""


def _state(active="inactive", sub="dead", pid=0, load="loaded",
           cgroup="/sbx.slice/sbx-vmm-s1.service") -> str:
    return (f"LoadState={load}\nActiveState={active}\nSubState={sub}\n"
            f"MainPID={pid}\nControlGroup={cgroup}\n")


class _HelperEnv(unittest.TestCase):
    """假 systemctl + 临时 cgroup / jail 目录,真实执行 sbx-vmm-runtime。"""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        sc = bin_dir / "systemctl"
        sc.write_text(FAKE_SYSTEMCTL)
        sc.chmod(sc.stat().st_mode | stat.S_IEXEC)
        self.cg = self.tmp / "cgroup"
        self.cg.mkdir()
        (self.cg / "cgroup.controllers").write_text("cpu memory pids\n")
        (self.cg / "sbx.slice" / "sbx-vmm-s1.service").mkdir(parents=True)
        self.jail_base = self.tmp / "jailer"
        self.jail = self.jail_base / "firecracker" / "s1"
        self.jail.mkdir(parents=True)
        self.state = self.tmp / "state"
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "CGROUP_ROOT": str(self.cg),
            "JAILER_BASE": str(self.jail_base),
            "FC_BIN": "/usr/local/bin/firecracker",
            "SBX_BASE": str(self.tmp / "sbx"),
            "FAKE_STATE": str(self.state),
            "STOP_WAIT_S": "1",
        }

    def _events(self, populated: int) -> None:
        (self.cg / "sbx.slice" / "sbx-vmm-s1.service" / "cgroup.events").write_text(
            f"populated {populated}\nfrozen 0\n")

    def _run(self, cmd: str, **extra):
        env = {**self.env, **{k: str(v) for k, v in extra.items()}}
        return subprocess.run([str(HELPER), cmd, "--id", "s1"], env=env,
                              capture_output=True, text=True)

    def _status(self, **extra) -> dict:
        out = self._run("status", **extra)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)


class ScriptStatusAndStop(_HelperEnv):
    def test_explicit_stopped_requires_inactive_pid0_and_empty_cgroup(self) -> None:
        self.state.write_text(_state("inactive"))
        self._events(0)
        st = self._status()
        self.assertIs(st["stopped"], True)
        self.assertIs(st["cgroup_empty"], True)
        self.assertEqual(st["active_state"], "inactive")

    def test_status_output_is_a_full_stop_proof_only_when_cgroup_is_empty(self) -> None:
        # node-agent 校验证据字段,而不只是 stopped=true(combined review Medium 2)。
        self.state.write_text(_state("failed", "failed"))
        self._events(0)
        self.assertTrue(agent._status_proves_stopped(self._status()))
        self._events(1)                                    # failed + MainPID=0,但还有后代进程
        st = self._status()
        self.assertIs(st["cgroup_empty"], False)
        self.assertFalse(agent._status_proves_stopped(st))

    def test_failed_with_empty_cgroup_is_stopped(self) -> None:
        self.state.write_text(_state("failed", "failed"))
        self._events(0)
        self.assertIs(self._status()["stopped"], True)

    def test_unit_gone_and_cgroup_removed_is_stopped(self) -> None:
        self.state.write_text(_state("inactive", "dead", load="not-found", cgroup=""))
        shutil.rmtree(self.cg / "sbx.slice")
        (self.cg / "sbx.slice").mkdir()
        self.assertIs(self._status()["stopped"], True)

    def test_ambiguous_states_are_never_stopped(self) -> None:
        self._events(0)
        for active, sub in (("deactivating", "stop-sigterm"), ("deactivating", "final-sigkill"),
                            ("activating", "start"), ("reloading", "reload"),
                            ("active", "running"), ("maintenance", "")):
            self.state.write_text(_state(active, sub))
            st = self._status()
            self.assertIs(st["stopped"], False, (active, sub))
            self.assertEqual(st["active"], active == "active")

    def test_inactive_but_cgroup_still_populated_or_unreadable(self) -> None:
        self.state.write_text(_state("inactive"))
        self._events(1)                       # 仍有进程
        self.assertIs(self._status()["stopped"], False)
        (self.cg / "sbx.slice" / "sbx-vmm-s1.service" / "cgroup.events").unlink()
        self.assertIs(self._status()["stopped"], False)  # 目录在、读不到 events → 未确认

    def test_missing_main_pid_is_not_stopped(self) -> None:
        self._events(0)
        for body in ("LoadState=loaded\nActiveState=inactive\nSubState=dead\n"
                     "ControlGroup=/sbx.slice/sbx-vmm-s1.service\n",       # 没有 MainPID 行
                     "LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=\n"
                     "ControlGroup=/sbx.slice/sbx-vmm-s1.service\n"):      # MainPID 为空
            self.state.write_text(body)
            self.assertIs(self._status()["stopped"], False)
        self.state.write_text(_state("inactive", pid=0))
        self.assertIs(self._status()["stopped"], True)                      # 明确的 0 才算

    @unittest.skipIf(os.geteuid() == 0, "root can read everything; cannot simulate EACCES")
    def test_unreadable_cgroup_ancestor_is_not_proof_of_absence(self) -> None:
        self.state.write_text(_state("inactive", cgroup="/sbx.slice/sbx-vmm-s1.service"))
        shutil.rmtree(self.cg / "sbx.slice" / "sbx-vmm-s1.service")
        self.assertIs(self._status()["stopped"], True)              # 祖先可读、确实没有这一级 → 证明不存在
        slice_dir = self.cg / "sbx.slice"
        slice_dir.chmod(0)                                          # 看不见 ≠ 不存在
        self.addCleanup(slice_dir.chmod, 0o755)
        st = self._status()
        self.assertIs(st["stopped"], False)
        self.assertIs(st["cgroup_empty"], False)

    def test_cgroup_entry_that_exists_but_is_not_a_directory_is_not_stopped(self) -> None:
        self.state.write_text(_state("inactive"))
        shutil.rmtree(self.cg / "sbx.slice" / "sbx-vmm-s1.service")
        (self.cg / "sbx.slice" / "sbx-vmm-s1.service").write_text("odd")
        self.assertIs(self._status()["stopped"], False)

    def test_inactive_but_main_pid_set_is_not_stopped(self) -> None:
        self.state.write_text(_state("inactive", pid=4242))
        self._events(0)
        self.assertIs(self._status()["stopped"], False)

    def test_unreadable_systemd_state_is_never_stopped(self) -> None:
        self.state.write_text(_state())
        out = self._run("status", FAKE_SHOW_FAIL="1")      # 查询失败:helper 成功返回,但 stopped=false
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIs(json.loads(out.stdout)["stopped"], False)
        self.state.write_text("LoadState=loaded\n")        # 没有 ActiveState:不完整
        self.assertIs(self._status()["stopped"], False)

    def test_cgroup_root_missing_is_unconfirmed(self) -> None:
        self.state.write_text(_state())
        out = self._run("status", CGROUP_ROOT=self.tmp / "nope")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIs(json.loads(out.stdout)["stopped"], False)

    def test_stop_waits_for_deactivating_and_keeps_jail_if_never_confirmed(self) -> None:
        self.state.write_text(_state("deactivating", "stop-sigterm"))
        self._events(1)
        out = self._run("stop")                       # stop 返回 0 但 unit 一直是 deactivating
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("not confirmed stopped", out.stderr)
        self.assertTrue(self.jail.is_dir())           # jail 目录没动

    def test_stop_succeeds_only_after_explicit_stopped(self) -> None:
        self.state.write_text(_state("active", "running", pid=77))
        self._events(1)
        after = self.tmp / "after"
        after.write_text(_state("inactive"))
        # stop 后 cgroup 仍 populated 1 → 不算停
        out = self._run("stop", FAKE_AFTER_STOP=after)
        self.assertNotEqual(out.returncode, 0)
        self.assertTrue(self.jail.is_dir())
        # cgroup 清空 → 明确已停,才删 jail
        self._events(0)
        self.state.write_text(_state("active", "running", pid=77))
        out = self._run("stop", FAKE_AFTER_STOP=after)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse(self.jail.exists())

    def test_stop_of_an_already_gone_unit_is_not_an_error(self) -> None:
        # 假 systemctl 的 stop 返回 5(unit 不存在),但随后读到的是明确已停 → 成功
        self.state.write_text(_state("inactive", "dead", load="not-found", cgroup=""))
        shutil.rmtree(self.cg / "sbx.slice" / "sbx-vmm-s1.service")
        out = self._run("stop", FAKE_STOP_RC=5)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse(self.jail.exists())

    def test_contract_and_stop_strict_do_not_depend_on_firecracker(self) -> None:
        # stop 能力与 launch 健康分开:Firecracker/jailer 缺失或过旧时 destroy 仍可停 VMM。
        missing = {"FC_BIN": str(self.tmp / "missing" / "firecracker"),   # jail 名取 FC_BIN 的 basename
                   "JAILER_BIN": str(self.tmp / "missing" / "jailer")}
        self.assertNotEqual(self._run("check", **missing).returncode, 0)
        out = self._run("contract", **missing)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(agent._host_helper_strict_stop(json.loads(out.stdout)))
        self.state.write_text(_state("active", "running", pid=77))
        self._events(0)
        after = self.tmp / "after"
        after.write_text(_state("inactive"))
        out = self._run("stop-strict", FAKE_AFTER_STOP=after, **missing)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse(self.jail.exists())

    def test_start_rejects_a_higher_requested_contract_before_any_change(self) -> None:
        out = subprocess.run(
            [str(HELPER), "start", "--id", "s1", "--contract", "4"],
            env=self.env, capture_output=True, text=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("does not satisfy requested contract 4", out.stderr)
        self.assertTrue(self.jail.is_dir())

    def test_stop_failure_keeps_jail(self) -> None:
        self.state.write_text(_state("active", "running", pid=77))
        out = self._run("stop", FAKE_STOP_RC=1)
        self.assertNotEqual(out.returncode, 0)
        self.assertTrue(self.jail.is_dir())


class ConfirmStopped(unittest.TestCase):
    def setUp(self) -> None:
        agent._VMS.clear()
        agent._TAP_RESERVATIONS.clear()
        agent._TAP_QUARANTINE.clear()
        self.addCleanup(agent._VMS.clear)
        self.addCleanup(agent._TAP_RESERVATIONS.clear)
        self.addCleanup(agent._TAP_QUARANTINE.clear)
        for p in (patch.object(agent, "VMM_LAUNCH_MODE", "host-systemd"),
                  patch.object(agent, "_legacy_vmm_pid", return_value=None)):
            p.start()
            self.addCleanup(p.stop)

    def _confirm(self, status, **kw) -> bool:
        with patch.object(agent, "_runtime_status", status):
            return agent._confirm_vmm_stopped("s1", timeout=0, **kw)

    def test_only_explicit_stopped_true_counts(self) -> None:
        self.assertTrue(self._confirm(lambda *a, **k: dict(STOPPED_PROOF)))
        for status in ({"stopped": False, "active": False},           # deactivating
                       {"active": False},                              # 旧 helper:无 stopped 字段
                       {"stopped": "true"},                            # 非布尔
                       {"stopped": True, "active": False},             # 只有 stopped:缺严格字段
                       {**FULL_STOP_PROOF, "active_state": "deactivating"},
                       {**FULL_STOP_PROOF, "pid": 77},
                       {**FULL_STOP_PROOF, "pid": False},              # bool 不是 0
                       {**FULL_STOP_PROOF, "cgroup_empty": False},
                       {k: v for k, v in FULL_STOP_PROOF.items() if k != "cgroup_empty"},
                       {k: v for k, v in FULL_STOP_PROOF.items() if k != "active_state"},
                       {k: v for k, v in FULL_STOP_PROOF.items() if k != "pid"},
                       {}):
            self.assertFalse(self._confirm(lambda *a, status=status, **k: status), status)

    def test_pr47_helper_stopped_true_without_cgroup_proof_is_unconfirmed(self) -> None:
        # #47 helper(de7e892)对 failed + MainPID=0 + 仍有后代的 unit 输出的就是这一行。
        pr47 = {"unit": "sbx-vmm-s1.service", "pid": 0, "active": False,
                "stopped": True, "socket": ""}
        self.assertFalse(self._confirm(lambda *a, **k: dict(pr47)))
        for key, bad in (("cgroup_empty", False), ("cgroup_empty", "true"),
                         ("active", True), ("active_state", "deactivating"),
                         ("active_state", "unknown"), ("pid", 77), ("pid", "0"),
                         ("pid", False), ("stopped", 1)):
            status = {**STOPPED_PROOF, key: bad}
            self.assertFalse(self._confirm(lambda *a, status=status, **k: status), status)
        for key in STOPPED_PROOF:
            status = {k: v for k, v in STOPPED_PROOF.items() if k != key}
            self.assertFalse(self._confirm(lambda *a, status=status, **k: status), status)
        self.assertTrue(self._confirm(
            lambda *a, **k: {**STOPPED_PROOF, "active_state": "failed"}))

    def test_unavailable_status_is_unconfirmed(self) -> None:
        def boom(*a, **k):
            raise RuntimeError("host control unavailable")
        self.assertFalse(self._confirm(boom))

    def test_legacy_child_makes_it_unconfirmed_even_if_systemd_says_stopped(self) -> None:
        stopped = lambda *a, **k: dict(STOPPED_PROOF)
        with patch.object(agent, "_legacy_vmm_pid", return_value=555):
            self.assertFalse(self._confirm(stopped))
        with patch.object(agent, "_pid_alive", return_value=True):
            self.assertFalse(self._confirm(stopped, pids=(4321,)))
        with patch.object(agent, "_pid_alive", return_value=False):
            self.assertTrue(self._confirm(stopped, pids=(4321,)))

    def test_zombie_child_does_not_count_as_alive(self) -> None:
        import subprocess as sp
        child = sp.Popen([sys.executable, "-c", "pass"])
        child.wait = lambda *a, **k: None           # 不回收:留下僵尸
        deadline = __import__("time").monotonic() + 5
        while __import__("time").monotonic() < deadline:
            try:
                with open(f"/proc/{child.pid}/stat", "rb") as f:
                    if f.read().rsplit(b")", 1)[1].split()[0] == b"Z":
                        break
            except OSError:
                break                              # 非 Linux:没有 /proc,跳过
            __import__("time").sleep(0.05)
        else:
            self.fail("child did not become a zombie")
        if os.path.exists(f"/proc/{child.pid}/stat"):
            self.assertFalse(agent._pid_alive(child.pid))
        sp.Popen.wait(child)

    def test_reused_pid_of_another_program_is_not_our_vmm(self) -> None:
        import builtins
        real_open = builtins.open

        def fake_open(path, *a, **k):
            if str(path) == "/proc/777/stat":
                import io
                return io.BytesIO(b"777 (python3) S 1 1 1")
            if str(path) == "/proc/777/cmdline":
                import io
                return io.BytesIO(b"python3\0app.py\0")
            return real_open(path, *a, **k)

        with patch.object(agent.os, "kill"), patch("builtins.open", fake_open):
            self.assertFalse(agent._pid_alive(777))

    def test_unscannable_proc_is_unconfirmed(self) -> None:
        with patch.object(agent, "_proc_scannable", return_value=False):
            self.assertFalse(self._confirm(lambda *a, **k: dict(STOPPED_PROOF)))

    def test_legacy_mode_scans_for_children(self) -> None:
        with patch.object(agent, "VMM_LAUNCH_MODE", "legacy"):
            with patch.object(agent, "_legacy_vmm_pid", return_value=9):
                self.assertFalse(agent._confirm_vmm_stopped("s1", timeout=0))
            with patch.object(agent, "_legacy_vmm_pid", return_value=None):
                self.assertTrue(agent._confirm_vmm_stopped("s1", timeout=0))


PR47_CHECK = {"ok": True, "firecracker_version": "1.16.1"}
CURRENT_CHECK = {"ok": True, "firecracker_version": "1.16.1",
                 "contract": 3, "capabilities": ["strict-stop", "strict-start"]}
# #53(1bff114)的 helper:有 strict-stop,但 start 仍会对 active 的 unit 回 already_running。
PR53_CHECK = {"ok": True, "firecracker_version": "1.16.1",
              "contract": 2, "capabilities": ["strict-stop"]}
PR47_STATUS = {"unit": "sbx-vmm-s1.service", "pid": 0, "active": False,
               "stopped": True, "socket": ""}


class Pr47Helper:
    """按 #47 helper(de7e892)的分派规则模拟它:只认 check/start/stop/status/run-jailer,
    start 遇到未知参数在改动前退出;它的 `stop` 只看 is-active 就删 jail(记为 mutation)。"""

    def __init__(self, stopped_proof: bool = False, max_contract: int | None = None) -> None:
        self.calls: list[list[str]] = []
        self.mutations: list[str] = []
        self.stopped_proof = stopped_proof        # status 给出完整证明(让 node-agent 走到 start)
        self.max_contract = max_contract          # None = #47(不认识 --contract);N = #53 式 helper

    def __call__(self, executable, args, *, timeout):
        args = list(args)
        self.calls.append(args)
        verb = args[0]
        if verb == "check":
            return dict(PR47_CHECK)
        if verb == "status":
            return dict(STOPPED_PROOF) if self.stopped_proof else dict(PR47_STATUS)
        if verb == "stop":
            self.mutations.append("jail_removed")
            return {"unit": "sbx-vmm-s1.service", "stopped": True}
        if verb == "start":
            known = {"--id", "--socket-name", "--memory-mib", "--uid", "--gid",
                     "--jailer", "--bind-dir", "--bind-alias"}
            if self.max_contract is not None:
                known |= {"--contract"}
            for flag in args[1::2]:
                if flag not in known:
                    raise RuntimeError(f"sbx-vmm-runtime: unknown start argument: {flag}")
            if self.max_contract is not None and int(args[args.index("--contract") + 1]) > self.max_contract:
                raise RuntimeError("sbx-vmm-runtime: helper contract "
                                   f"{self.max_contract} does not satisfy requested contract "
                                   f"{args[args.index('--contract') + 1]}")
            self.mutations.append("unit_started")
            return {"unit": "sbx-vmm-s1.service", "pid": 1, "socket": "/s"}
        raise RuntimeError("sbx-vmm-runtime: usage: {check|start|stop|status|run-jailer}")


class HelperContract(unittest.TestCase):
    """node-agent 必须能区分 #47 helper 和 strict-stop helper(combined review Medium 2)。"""

    def setUp(self) -> None:
        def reset() -> None:
            agent._HELPER_CAPS_CACHE["ok_until"] = 0.0
            agent._FC_COMPAT_CACHE["ok_until"] = 0.0
        reset()
        self.addCleanup(reset)
        p = patch.object(agent, "VMM_LAUNCH_MODE", "host-systemd")
        p.start()
        self.addCleanup(p.stop)

    def _host(self, check: dict):
        calls = []

        def fake(executable, args, *, timeout):
            calls.append(list(args))
            if args[0] == "check":
                return dict(check)
            if args[0] == "contract":
                return {k: check[k] for k in ("contract", "capabilities") if k in check}
            return {"unit": "sbx-vmm-s1.service", "stopped": True}
        return calls, patch.object(agent, "_host_control", side_effect=fake)

    def test_check_contract_parsing_is_strict(self) -> None:
        self.assertTrue(agent._host_helper_strict_stop(CURRENT_CHECK))
        self.assertTrue(agent._host_helper_strict_start(CURRENT_CHECK))
        self.assertTrue(agent._host_helper_strict_stop(PR53_CHECK))
        self.assertFalse(agent._host_helper_strict_start(PR53_CHECK))   # 缺 strict-start
        for bad in ({**CURRENT_CHECK, "contract": 2}, {**CURRENT_CHECK, "contract": "3"},
                    {**CURRENT_CHECK, "capabilities": ["strict-stop"]},
                    {**CURRENT_CHECK, "capabilities": ["strict-start"]}):
            self.assertFalse(agent._host_helper_strict_start(bad), bad)
        self.assertTrue(agent._host_helper_strict_stop(
            {**CURRENT_CHECK, "contract": 3, "capabilities": ["x", "strict-stop"]}))
        for bad in (PR47_CHECK, {**CURRENT_CHECK, "contract": 1},
                    {**CURRENT_CHECK, "contract": "2"}, {**CURRENT_CHECK, "contract": True},
                    {**CURRENT_CHECK, "capabilities": []},
                    {**CURRENT_CHECK, "capabilities": "strict-stop"},
                    {**CURRENT_CHECK, "capabilities": [["strict-stop"]]}):
            self.assertFalse(agent._host_helper_strict_stop(bad), bad)

    def test_pr47_helper_blocks_launch_and_marks_node_incompatible(self) -> None:
        calls, host = self._host(PR47_CHECK)
        with host:
            self.assertFalse(agent._firecracker_compatible())        # 心跳据此发布 draining
            with self.assertRaisesRegex(RuntimeError, "strict-stop"):
                agent._launch_vmm("s1", "api.sock", 256)
        self.assertNotIn("start", [c[0] for c in calls])
        calls, host = self._host(CURRENT_CHECK)
        with host:
            self.assertTrue(agent._firecracker_compatible())

    def test_pr53_helper_without_strict_start_blocks_launch_but_not_stop(self) -> None:
        calls, host = self._host(PR53_CHECK)
        with host:
            self.assertFalse(agent._firecracker_compatible())        # 不接新 VM
            with self.assertRaisesRegex(RuntimeError, "strict-start"):
                agent._launch_vmm("s1", "api.sock", 256)
            self.assertTrue(agent._host_strict_stop_available())     # stop / suspend 能力仍在
        self.assertNotIn("start", [c[0] for c in calls])
        now = __import__("time").monotonic()
        with host, \
             patch.object(agent, "_HEARTBEAT_LAST_SUCCESS", now), \
             patch.object(agent, "_HEARTBEAT_LAST_ITERATION", now), \
             patch.object(agent.os.path, "exists", return_value=True), \
             patch.object(agent.os.path, "isfile", return_value=True), \
             patch.object(agent.os.path, "isdir", return_value=True), \
             patch.object(agent.os, "access", return_value=True):
            code, body = agent.health_report(require_dependencies=True)
        self.assertEqual(code, 503, body)
        self.assertIs(body["checks"]["host_helper_strict_stop"], True)
        self.assertIs(body["checks"]["host_helper_strict_start"], False)

    def test_pr47_helper_is_not_ready(self) -> None:
        now = __import__("time").monotonic()
        for check, expected in ((PR47_CHECK, 503), (CURRENT_CHECK, 200)):
            _, host = self._host(check)
            with host, \
                 patch.object(agent, "_HEARTBEAT_LAST_SUCCESS", now), \
                 patch.object(agent, "_HEARTBEAT_LAST_ITERATION", now), \
                 patch.object(agent.os.path, "exists", return_value=True), \
                 patch.object(agent.os.path, "isfile", return_value=True), \
                 patch.object(agent.os.path, "isdir", return_value=True), \
                 patch.object(agent.os, "access", return_value=True):
                code, body = agent.health_report(require_dependencies=True)
            self.assertEqual(code, expected, body)
            self.assertIs(body["checks"]["host_helper_strict_stop"], expected == 200)

    def test_stop_uses_strict_verb_without_consulting_cached_check(self) -> None:
        calls, host = self._host(CURRENT_CHECK)
        with host:
            agent._stop_vmm("s1", {"runtime_unit": "sbx-vmm-s1.service"})
        self.assertEqual(calls, [["stop-strict", "--id", "s1"]])   # 没有先查(可能过期的)check

    def test_warm_cache_after_helper_rollback_never_mutates_through_old_helper(self) -> None:
        # 能力检查已缓存为通过,随后宿主 helper 被换回 #47 版本:stop 与 start 都必须被旧 helper
        # 在改动之前拒绝,而不是执行它只看 is-active 的 stop。
        future = __import__("time").monotonic() + 600
        agent._HELPER_CAPS_CACHE["ok_until"] = future
        agent._FC_COMPAT_CACHE["ok_until"] = future
        old = Pr47Helper(stopped_proof=True)
        with patch.object(agent, "_host_control", side_effect=old), \
             patch.object(agent, "VMM_USE_JAILER", True):
            with self.assertRaisesRegex(RuntimeError, "usage"):
                agent._stop_vmm("s1", {"runtime_unit": "sbx-vmm-s1.service"})
            with self.assertRaisesRegex(RuntimeError, "unknown start argument: --contract"):
                agent._launch_vmm("s1", "api.sock", 256)
        self.assertEqual(old.mutations, [])
        # start 确实被发出(不是被 node-agent 自己的预检挡掉),并由旧 helper 在改动前拒绝
        self.assertEqual([c[0] for c in old.calls if c[0] != "status"], ["stop-strict", "start"])

    def test_warm_cache_after_rollback_to_pr53_helper_cannot_start_without_strict_start(self) -> None:
        future = __import__("time").monotonic() + 600
        agent._HELPER_CAPS_CACHE["ok_until"] = future
        agent._FC_COMPAT_CACHE["ok_until"] = future
        old = Pr47Helper(stopped_proof=True, max_contract=2)
        with patch.object(agent, "_host_control", side_effect=old), \
             patch.object(agent, "VMM_USE_JAILER", True):
            with self.assertRaisesRegex(RuntimeError, "does not satisfy requested contract 3"):
                agent._launch_vmm("s1", "api.sock", 256)
        starts = [c for c in old.calls if c[0] == "start"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0][starts[0].index("--contract") + 1], "3")
        self.assertEqual(old.mutations, [])

    def test_strict_stop_probe_is_independent_of_firecracker_health(self) -> None:
        def broken_fc(executable, args, *, timeout):
            if args[0] == "check":
                raise RuntimeError("sbx-vmm-runtime: Firecracker binary is unavailable")
            return {"contract": 2, "capabilities": ["strict-stop"]}
        with patch.object(agent, "_host_control", side_effect=broken_fc):
            self.assertFalse(agent._firecracker_compatible())   # 不接新 VM
            self.assertTrue(agent._host_strict_stop_available())  # 但 stop 能力仍在
        with patch.object(agent, "_host_control", side_effect=Pr47Helper()):
            self.assertFalse(agent._host_strict_stop_available())   # 现查,不沿用上一次的通过

    def test_only_the_internal_reclaim_checkpoint_exempts_the_suspend_preflight(self) -> None:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        with patch.object(agent, "op_suspend", return_value={}) as suspend, \
             patch.object(agent, "_update_sandbox_recovery", return_value=(True, "")), \
             patch.object(agent, "_instance_id", return_value="i-1"), \
             patch.object(agent, "_state_volume_id", return_value="vol-1"), \
             patch.object(agent, "_availability_zone", return_value="az"):
            out = agent._checkpoint_one(
                "s1", session_id="x", signal={}, termination_deadline=now,
                checkpoint_deadline=now, expected_count=1,
                monotonic_deadline=__import__("time").monotonic() + 60)
        self.assertTrue(out["ok"], out)
        self.assertIs(suspend.call_args.kwargs.get("reclaim_checkpoint"), True)

    def test_heartbeat_after_helper_rollback_publishes_draining_despite_warm_cache(self) -> None:
        future = __import__("time").monotonic() + 600
        agent._HELPER_CAPS_CACHE["ok_until"] = future
        agent._FC_COMPAT_CACHE["ok_until"] = future
        captured = []

        def fake_run(args, **kwargs):
            captured.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        def published_draining(helper) -> dict:
            with patch.object(agent, "_host_control", side_effect=helper), \
                 patch.object(agent, "_node_recovery_identity", return_value=("spot", "g", True)), \
                 patch.object(agent, "_state_volume_id", return_value=""), \
                 patch.object(agent, "_advertise_ip", return_value="10.0.0.1"), \
                 patch.object(agent, "_free_mem_mib", return_value=1), \
                 patch.object(agent, "_detect_pool", return_value="spot"), \
                 patch.object(agent, "_instance_id", return_value="i-1"), \
                 patch.object(agent, "_availability_zone", return_value="az"), \
                 patch.object(agent.subprocess, "run", side_effect=fake_run):
                agent._heartbeat_once()
            argv = captured[-1]
            values = json.loads(argv[argv.index("--expression-attribute-values") + 1])
            return values[":draining"]

        _, current = self._host(CURRENT_CHECK)
        self.assertEqual(published_draining(current.kwargs["side_effect"]), {"BOOL": False})
        # 缓存仍是"通过",helper 随后被换回 #47:下一次心跳就必须发布 draining。
        self.assertTrue(agent._firecracker_compatible())          # 缓存视角(launch 准入另有 --contract)
        self.assertEqual(published_draining(Pr47Helper()), {"BOOL": True})


class DestroyKeepsStateWhenUnconfirmed(unittest.TestCase):
    def setUp(self) -> None:
        agent._VMS.clear()
        agent._TAP_RESERVATIONS.clear()
        agent._TAP_QUARANTINE.clear()
        self.sid = "s1"
        self.dir = pathlib.Path(agent.SBX_BASE, self.sid)
        (self.dir / "snap").mkdir(parents=True, exist_ok=True)
        (self.dir / "rootfs.ext4").write_bytes(b"data")
        agent._persist_runtime_metadata(self.sid, {
            "state": "running", "tap": "fctap41", "tap_idx": 41, "ip": "172.18.41.2",
            "runtime_unit": "sbx-vmm-s1.service", "owned_dirs": [str(self.dir)]})
        agent._TAP_RESERVATIONS[self.sid] = ("fctap41", agent._tap_block(41))
        for p in (patch.object(agent, "VMM_LAUNCH_MODE", "host-systemd"),
                  patch.object(agent, "_legacy_vmm_pid", return_value=None),
                  patch.object(agent, "_live_runtime_socket", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.addCleanup(agent._TAP_RESERVATIONS.clear)

    def _assert_untouched(self) -> None:
        self.assertTrue((self.dir / "rootfs.ext4").exists())
        self.assertIn(self.sid, agent._TAP_RESERVATIONS)

    def test_deactivating_after_stop_keeps_everything(self) -> None:
        status = {"active": False, "stopped": False, "active_state": "deactivating",
                  "unit": "sbx-vmm-s1.service", "pid": 99}
        with (
            patch.object(agent, "_runtime_status", return_value=status),
            patch.object(agent, "_host_control"),
            patch.object(agent, "_teardown_tap") as teardown,
        ):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_destroy({"id": self.sid})
        teardown.assert_not_called()
        self._assert_untouched()

    def test_unavailable_systemd_keeps_everything(self) -> None:
        with (
            patch.object(agent, "_runtime_status", side_effect=RuntimeError("no host ctl")),
            patch.object(agent, "_teardown_tap") as teardown,
        ):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_destroy({"id": self.sid})
        teardown.assert_not_called()
        self._assert_untouched()

    def test_tracked_vm_with_live_legacy_child_keeps_everything(self) -> None:
        agent._VMS[self.sid] = {"state": "running", "pid": 31337, "tap": "fctap41",
                                "tap_idx": 41, "ip": "172.18.41.2", "dir": str(self.dir),
                                "runtime_unit": ""}
        with (
            patch.object(agent, "_runtime_status", return_value=dict(STOPPED_PROOF)),
            patch.object(agent.os, "kill"),            # SIGTERM 发出了,但进程还在
            patch.object(agent, "_pid_alive", return_value=True),
            patch.object(agent, "_teardown_tap") as teardown,
        ):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_destroy({"id": self.sid})
        teardown.assert_not_called()
        self._assert_untouched()
        self.assertIn(self.sid, agent._VMS)

    def test_untracked_stop_that_never_completes_keeps_everything(self) -> None:
        status = {"active": False, "stopped": False, "unit": "sbx-vmm-s1.service", "pid": 0}
        with (
            patch.object(agent, "_runtime_status", return_value=status),
            patch.object(agent, "_host_control", side_effect=RuntimeError("stop timed out")),
            patch.object(agent, "_teardown_tap") as teardown,
        ):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_destroy({"id": self.sid})
        teardown.assert_not_called()
        self._assert_untouched()

    def test_pr47_helper_is_never_asked_to_stop_and_state_is_kept(self) -> None:
        # 半滚动宿主:#47 helper 报 stopped=true(没有 cgroup 证明)。node-agent 不跳过 stop、
        # 发出的 stop-strict 被旧 helper 在改动前拒绝(它自己的 stop 只看 is-active 就删 jail),
        # 结果是 409 并保留一切。
        old = Pr47Helper()
        with (
            patch.object(agent, "_host_control", side_effect=old),
            patch.object(agent, "_teardown_tap") as teardown,
        ):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_destroy({"id": self.sid})
        self.assertEqual(old.mutations, [])
        self.assertIn(["stop-strict", "--id", self.sid], old.calls)
        teardown.assert_not_called()
        self._assert_untouched()

    def test_explicit_stop_proceeds(self) -> None:
        first = {"stopped": False, "active": True, "unit": "sbx-vmm-s1.service", "pid": 7}
        calls = iter([first])
        with (
            patch.object(agent, "_runtime_status",
                         side_effect=lambda *a, **k: next(calls, dict(STOPPED_PROOF))),
            patch.object(agent, "_host_control") as host_control,
            patch.object(agent, "_teardown_tap") as teardown,
        ):
            self.assertEqual(agent.op_destroy({"id": self.sid}), {"deleted": True})
        host_control.assert_called_once_with(
            agent.HOST_VMM_CTL, ["stop-strict", "--id", self.sid], timeout=30)
        teardown.assert_called_once_with("fctap41")
        self.assertFalse(self.dir.exists())
        self.assertNotIn(self.sid, agent._TAP_RESERVATIONS)

    def test_http_destroy_returns_typed_409_without_leaking_detail(self) -> None:
        import hashlib, http.client, time, uuid
        import agent_auth
        key = b"k" * 48
        body = json.dumps({"id": self.sid}).encode()
        ts, nonce, sha = str(int(time.time())), uuid.uuid4().hex, hashlib.sha256(body).hexdigest()
        headers = {
            agent_auth.HEADER_TIMESTAMP: ts, agent_auth.HEADER_NONCE: nonce,
            agent_auth.HEADER_CONTENT_SHA256: sha,
            agent_auth.HEADER_SIGNATURE: agent_auth.sign(key, ts, nonce, "POST", "/vm/destroy", sha),
            "Content-Type": "application/json",
        }
        with (
            patch.object(agent, "_AUTH", agent_auth.Verifier(key)),
            patch.object(agent, "_check_caller_allowed", return_value=True),
            patch.object(agent, "_runtime_status",
                         return_value={"stopped": False, "unit": "sbx-vmm-s1.service"}),
            patch.object(agent, "_host_control"),
        ):
            srv = ThreadingHTTPServer(("127.0.0.1", 0), agent.Handler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            conn.request("POST", "/vm/destroy", body=body, headers=headers)
            resp = conn.getresponse()
            data = json.loads(resp.read())
        self.assertEqual((resp.status, data["reason"]), (409, "vmm_stop_unconfirmed"))
        self._assert_untouched()


class TeardownRequiresPositiveStop(unittest.TestCase):
    """每条会删 TAP 的失败 / 回滚路径,都必须先过唯一的严格停止检查;未确认 → 不删、保留预留。"""

    IDX = 300

    def setUp(self) -> None:
        agent._VMS.clear()
        agent._TAP_RESERVATIONS.clear()
        agent._TAP_QUARANTINE.clear()
        agent._TAP_QUARANTINE_DIRS.clear()
        agent._LAUNCHED_PIDS.clear()
        patches = [
            patch.object(agent, "_confirm_vmm_stopped", return_value=False),
            patch.object(agent, "_teardown_tap"),
            patch.object(agent, "_stop_vmm"),
            patch.object(agent, "_kernel_tap_addrs", return_value=[]),
            patch.object(agent, "_setup_tap_locked",
                         side_effect=lambda i, _uid: (f"fctap{i}", *agent._tap_addresses(i))),
            patch.object(agent, "_persist_runtime_metadata"),
            # 预留之前的预检单独测(ResumeAndStartRequireStoppedProof);这里测预留之后的失败路径。
            patch.object(agent, "_preflight_runtimes_stopped"),
        ]
        self.confirm, self.teardown, self.stop = [p.start() for p in patches[:3]]
        for p in patches[3:]:
            p.start()
        self.addCleanup(patch.stopall)
        for name in os.listdir(agent.SBX_BASE):
            shutil.rmtree(f"{agent.SBX_BASE}/{name}", ignore_errors=True)
        self.addCleanup(lambda: [shutil.rmtree(f"{agent.SBX_BASE}/{n}", ignore_errors=True)
                                 for n in os.listdir(agent.SBX_BASE)])

    def _assert_kept(self, sid: str) -> None:
        self.teardown.assert_not_called()
        self.assertIn(sid, agent._TAP_RESERVATIONS)
        self.assertIn(sid, agent._TAP_QUARANTINE)

    # ---- :2129 / :2154 create ----
    def _create(self, sid: str):
        with patch.object(agent, "_cached_rootfs_template", return_value="/dev/null"), \
                patch.object(agent, "_rootfs_template_path", return_value="/dev/null"), \
                patch.object(agent.subprocess, "run"), patch.object(agent.os, "chmod"):
            return agent._create_reserved(sid, {}, self.IDX, 1, 128, "vmlinux", {})

    def test_create_start_failure_does_not_remove_tap(self) -> None:
        with patch.object(agent, "_start_fc", side_effect=RuntimeError("fc failed")):
            with self.assertRaises(RuntimeError):
                self._create("c1")
        self._assert_kept("c1")

    def test_create_persist_failure_does_not_remove_tap_and_keeps_pid(self) -> None:
        with patch.object(agent, "_start_fc", return_value=(4242, "/s", "unit")), \
                patch.object(agent, "_persist_runtime_metadata", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self._create("c2")
        self._assert_kept("c2")
        self.assertIn(4242, [c.kwargs.get("pids") or (c.args[2] if len(c.args) > 2 else ())
                             for c in self.confirm.call_args_list][0])

    # ---- :2665 / :2674 template ----
    def _template(self, sid: str, **patches):
        tdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tdir, True)
        for name in ("vm.mem", "vm.snapshot", "rootfs.ext4"):
            pathlib.Path(tdir, name).write_bytes(b"x")
        meta = {"source_id": "tplsrc", "sha256": "0" * 64, "vcpus": 1}
        stack = [patch.object(agent.subprocess, "run",
                              side_effect=lambda argv, *a, **k: shutil.copyfile(argv[-2], argv[-1])
                              if argv[:1] == ["cp"] else None)]
        stack += [patch.object(agent, k, **v) for k, v in patches.items()]
        for p in stack:
            p.start()
        return agent._create_from_template_reserved(sid, tdir, self.IDX, meta, "tplsrc")

    def test_template_launch_failure_does_not_remove_tap(self) -> None:
        with self.assertRaises(RuntimeError):
            self._template("t1", _launch_vmm={"side_effect": RuntimeError("boom")})
        self._assert_kept("t1")

    def test_template_persist_failure_does_not_remove_tap(self) -> None:
        with self.assertRaises(OSError):
            self._template(
                "t2",
                _launch_vmm={"return_value": (4343, "/s", "unit")},
                _wait_sock={"return_value": True}, _prepin_vmm={},
                _fc={"return_value": {}}, _pin_vcpu_threads={"return_value": []},
                _persist_runtime_metadata={"side_effect": OSError("disk")})
        self._assert_kept("t2")

    # ---- :3194 / :3251 resume ----
    def _resume(self, sid: str, **patches):
        d = pathlib.Path(agent.SBX_BASE, sid)
        (d / "snap").mkdir(parents=True)
        (d / "snap" / "vm.snapshot").write_bytes(b"s")
        (d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        (d / "rootfs.ext4").write_bytes(b"r")
        base = {
            "_record_snapshot_verification": {},
            "_launch_vmm": {"return_value": (4444, "/s", "unit")},
            "_wait_sock": {"return_value": True}, "_prepin_vmm": {},
            "_pin_vcpu_threads": {"return_value": []},
        }
        base.update(patches)
        for k, v in base.items():
            patch.object(agent, k, **v).start()
        return agent._op_resume_impl({
            "id": sid, "snapshot_local_path": str(d / "snap"),
            "rootfs_path": str(d / "rootfs.ext4"), "tap_idx": self.IDX})

    def test_resume_load_failure_does_not_remove_tap(self) -> None:
        with self.assertRaises(RuntimeError):
            self._resume("r1", _fc={"side_effect": RuntimeError("load failed")})
        self._assert_kept("r1")

    def test_resume_register_failure_does_not_remove_tap(self) -> None:
        with self.assertRaises(RuntimeError):
            self._resume("r2", _fc={"return_value": {}},
                         _register_resumed_vm={"side_effect": RuntimeError("register failed")})
        self._assert_kept("r2")

    def test_resume_failure_with_confirmed_stop_does_remove_tap(self) -> None:
        self.confirm.return_value = True
        with self.assertRaises(RuntimeError):
            self._resume("r3", _fc={"side_effect": RuntimeError("load failed")})
        self.teardown.assert_called_once()
        self.assertNotIn("r3", agent._TAP_RESERVATIONS)

    # ---- suspend ----
    def test_suspend_with_unconfirmed_stop_keeps_tap_and_raises(self) -> None:
        d = pathlib.Path(agent.SBX_BASE, "su1")
        (d / "snap").mkdir(parents=True)
        (d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        agent._reserve_tap("su1", self.IDX)
        agent._VMS["su1"] = {"state": "running", "pid": 5151, "sock": "/s", "tap": f"fctap{self.IDX}",
                             "tap_idx": self.IDX, "ip": agent._tap_addresses(self.IDX)[1],
                             "dir": str(d), "runtime_unit": "u"}
        with patch.object(agent, "_vmm_writable_dir"), patch.object(agent, "_fc"), \
                patch.object(agent, "_write_snapshot_manifest"), \
                patch.object(agent, "_record_snapshot_verification"), \
                patch.object(agent.subprocess, "run"), patch.object(agent.time, "sleep"):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_suspend({"id": "su1", "snapshot_local_path": str(d / "snap")})
        self._assert_kept("su1")
        self.assertEqual(agent._VMS["su1"]["state"], "suspending")  # 没标成 suspended;也不是 running

    def test_suspend_preflights_strict_stop_before_pausing_the_guest(self) -> None:
        d = pathlib.Path(agent.SBX_BASE, "su6")
        (d / "snap").mkdir(parents=True)
        agent._reserve_tap("su6", self.IDX)
        agent._VMS["su6"] = {"state": "running", "pid": 5656, "sock": "/s", "tap": f"fctap{self.IDX}",
                             "tap_idx": self.IDX, "ip": agent._tap_addresses(self.IDX)[1],
                             "dir": str(d), "runtime_unit": "u"}
        old = Pr47Helper()
        with patch.object(agent, "VMM_LAUNCH_MODE", "host-systemd"), \
                patch.object(agent, "_host_control", side_effect=old), \
                patch.object(agent, "_vmm_writable_dir") as writable, \
                patch.object(agent, "_fc") as fc:
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_suspend({"id": "su6", "snapshot_local_path": str(d / "snap")})
            # 普通 /vm/suspend 在检测到回收信号(dry-run / rebalance)后也照样预检
            with patch.dict(agent._RECLAIM_STATE, {"detected": True}):
                with self.assertRaises(agent.VmmStopUnconfirmed):
                    agent.op_suspend({"id": "su6", "snapshot_local_path": str(d / "snap")})
        writable.assert_not_called()                             # 预检先于建目录 / chown
        fc.assert_not_called()                                   # 没有 pause / 打快照
        self.assertEqual(old.mutations, [])
        self.assertEqual(agent._VMS["su6"]["state"], "running")
        self.assertNotIn("suspend_pending_stop", agent._VMS["su6"])
        self.stop.assert_not_called()

    def test_suspend_preflight_is_fresh_after_a_helper_rollback(self) -> None:
        d = pathlib.Path(agent.SBX_BASE, "su8")
        (d / "snap").mkdir(parents=True)
        agent._reserve_tap("su8", self.IDX)
        agent._VMS["su8"] = {"state": "running", "pid": 5858, "sock": "/s", "tap": f"fctap{self.IDX}",
                             "tap_idx": self.IDX, "ip": agent._tap_addresses(self.IDX)[1],
                             "dir": str(d), "runtime_unit": "u"}

        def current(executable, args, *, timeout):
            return {"contract": 2, "capabilities": ["strict-stop"]}
        with patch.object(agent, "VMM_LAUNCH_MODE", "host-systemd"):
            with patch.object(agent, "_host_control", side_effect=current):
                self.assertTrue(agent._host_strict_stop_available())   # 先有一次成功的探测
            old = Pr47Helper()                                        # 然后 helper 回滚
            with patch.object(agent, "_host_control", side_effect=old), \
                    patch.object(agent, "_vmm_writable_dir"), patch.object(agent, "_fc") as fc:
                with self.assertRaises(agent.VmmStopUnconfirmed):
                    agent.op_suspend({"id": "su8", "snapshot_local_path": str(d / "snap")})
        fc.assert_not_called()
        self.assertEqual(old.calls, [["contract"]])
        self.assertEqual(agent._VMS["su8"]["state"], "running")
        self.assertNotIn("suspend_pending_stop", agent._VMS["su8"])

    def test_suspend_during_spot_reclaim_skips_preflight_and_still_writes_snapshot(self) -> None:
        d = pathlib.Path(agent.SBX_BASE, "su7")
        (d / "snap").mkdir(parents=True)
        (d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        agent._reserve_tap("su7", self.IDX)
        agent._VMS["su7"] = {"state": "running", "pid": 5757, "sock": "/s", "tap": f"fctap{self.IDX}",
                             "tap_idx": self.IDX, "ip": agent._tap_addresses(self.IDX)[1],
                             "dir": str(d), "runtime_unit": "u"}
        old = Pr47Helper()
        with patch.object(agent, "VMM_LAUNCH_MODE", "host-systemd"), \
                patch.object(agent, "_host_control", side_effect=old), \
                patch.object(agent, "_vmm_writable_dir"), patch.object(agent, "_fc") as fc, \
                patch.object(agent, "_write_snapshot_manifest") as manifest, \
                patch.object(agent, "_record_snapshot_verification"), \
                patch.object(agent.subprocess, "run"), patch.object(agent.time, "sleep"):
            with self.assertRaises(agent.VmmStopUnconfirmed):     # 停止仍未确认(confirm=False)
                # 只有内部回收 checkpoint 以关键字豁免预检(HTTP 请求体设不了)
                agent.op_suspend({"id": "su7", "snapshot_local_path": str(d / "snap")},
                                 reclaim_checkpoint=True)
        self.assertGreater(fc.call_count, 0)                     # 照常 pause + 打快照
        manifest.assert_called_once()                            # 持久快照已定稿
        self.assertNotIn(["contract"], old.calls)                # 没有预检
        self.assertEqual(old.mutations, [])
        self.assertEqual(agent._VMS["su7"]["state"], "suspending")
        self.assertEqual(agent._VMS["su7"]["suspend_pending_stop"], str(d / "snap"))
        self.stop.assert_called_once()                           # 最终门槛仍走 stop(-strict)
        self._assert_kept("su7")

    def test_suspend_retry_after_unconfirmed_stop_skips_snapshot_and_unblocks_resume(self) -> None:
        d = pathlib.Path(agent.SBX_BASE, "su2")
        (d / "snap").mkdir(parents=True)
        (d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        agent._reserve_tap("su2", self.IDX)
        agent._VMS["su2"] = {"state": "running", "pid": 5252, "sock": "/s", "tap": f"fctap{self.IDX}",
                             "tap_idx": self.IDX, "ip": agent._tap_addresses(self.IDX)[1],
                             "dir": str(d), "runtime_unit": "u"}
        body = {"id": "su2", "snapshot_local_path": str(d / "snap")}
        with patch.object(agent, "_vmm_writable_dir"), patch.object(agent, "_fc") as fc, \
                patch.object(agent, "_write_snapshot_manifest"), \
                patch.object(agent, "_record_snapshot_verification"), \
                patch.object(agent.subprocess, "run"), patch.object(agent.time, "sleep"):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_suspend(body)
            first_calls = fc.call_count
            self.assertGreater(first_calls, 0)
            self._assert_kept("su2")
            # 之后 VMM 确认已停:重试只做停止 / 确认 / 删 tap,不再 pause / 打快照
            self.confirm.return_value = True
            out = agent.op_suspend(body)
            self.assertEqual(fc.call_count, first_calls)
        self.teardown.assert_called_once_with(f"fctap{self.IDX}")
        self.assertEqual(agent._VMS["su2"]["state"], "suspended")
        self.assertNotIn("suspend_pending_stop", agent._VMS["su2"])
        self.assertIn("snapshot_type", out)
        # 隔离已解除:同一个沙盒之后可以 resume 回自己的地址(预留仍在)
        self.assertNotIn("su2", agent._TAP_QUARANTINE)
        self.assertFalse(os.path.exists(d / agent._TAP_QUARANTINE_FILE))
        agent._reserve_tap("su2", self.IDX)

    def test_pending_suspend_fences_checkpoint_and_other_resumers(self) -> None:
        """快照定稿、等停止确认期间沙盒是 "suspending":checkpoint 等要求 running 的操作一律拒绝,
        没有人能在重试前恢复 guest、改动 base / rootfs。"""
        d = pathlib.Path(agent.SBX_BASE, "su3")
        (d / "snap").mkdir(parents=True)
        (d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        (d / "snap" / "vm.mem.base").write_bytes(b"b")
        (d / "snap" / "vm.snapshot.base").write_bytes(b"b")
        agent._reserve_tap("su3", self.IDX)
        agent._VMS["su3"] = {"state": "running", "pid": 5353, "sock": "/s", "tap": f"fctap{self.IDX}",
                             "tap_idx": self.IDX, "ip": agent._tap_addresses(self.IDX)[1],
                             "dir": str(d), "runtime_unit": "u"}
        with patch.object(agent, "_vmm_writable_dir"), patch.object(agent, "_fc") as fc, \
                patch.object(agent, "_write_snapshot_manifest"), \
                patch.object(agent, "_record_snapshot_verification"), \
                patch.object(agent.subprocess, "run"), patch.object(agent.time, "sleep"):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_suspend({"id": "su3", "snapshot_local_path": str(d / "snap")})
            calls = fc.call_count
            with self.assertRaises(RuntimeError):          # checkpoint 要求 running
                agent.op_checkpoint({"id": "su3"})
            self.assertEqual(fc.call_count, calls)         # 没有对 VMM 发过 Resumed / 快照
        self.assertEqual(agent._VMS["su3"]["state"], "suspending")

    def test_pending_suspend_survives_node_agent_restart(self) -> None:
        d = pathlib.Path(agent.SBX_BASE, "su4")
        (d / "snap").mkdir(parents=True)
        (d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        (d / "api.sock").write_bytes(b"")
        agent._reserve_tap("su4", self.IDX)
        patch.stopall()
        vm = {"state": "suspending", "pid": 5454, "sock": str(d / "api.sock"),
              "tap": f"fctap{self.IDX}", "tap_idx": self.IDX,
              "ip": agent._tap_addresses(self.IDX)[1], "dir": str(d), "runtime_unit": "",
              "suspend_pending_stop": str(d / "snap"), "suspend_pending_meta": ("diff", 1.5)}
        agent._persist_runtime_metadata("su4", vm)
        meta = agent._load_runtime_metadata("su4")
        self.assertEqual(meta["suspend_pending_stop"], str(d / "snap"))
        agent._VMS.clear()                                       # node-agent 重启
        with patch.object(agent, "_wait_sock", return_value=True), \
                patch.object(agent, "_fc", return_value={"state": "Paused"}), \
                patch.object(agent, "_adopt_pinning"), patch.object(agent, "_link_runtime_socket"):
            agent._recover_vms()
        got = agent._VMS["su4"]
        self.assertEqual(got["state"], "suspending")
        self.assertEqual(got["suspend_pending_stop"], str(d / "snap"))
        self.assertEqual(got["suspend_pending_meta"], ("diff", 1.5))
        self.assertIn("su4", agent._local_running_vms())         # 疏散会把它收尾

    def test_pending_suspend_is_rebuilt_even_when_the_vmm_socket_is_gone(self) -> None:
        d = pathlib.Path(agent.SBX_BASE, "su5")
        (d / "snap").mkdir(parents=True)
        (d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        agent._reserve_tap("su5", self.IDX)
        patch.stopall()
        agent._persist_runtime_metadata("su5", {
            "state": "suspending", "tap": f"fctap{self.IDX}", "tap_idx": self.IDX,
            "ip": agent._tap_addresses(self.IDX)[1], "runtime_unit": "u",
            "suspend_pending_stop": str(d / "snap"), "suspend_pending_meta": ("full", 2.0)})
        agent._VMS.clear()
        with patch.object(agent, "_runtime_status", return_value=dict(STOPPED_PROOF)):
            agent._recover_vms()
        self.assertEqual(agent._VMS["su5"]["state"], "suspending")
        # 重试 suspend:VMM 已退出 → 只做停止 / 确认 / 删 tap,不碰已死的 socket
        with patch.object(agent, "_vmm_writable_dir"), patch.object(agent, "_fc") as fc, \
                patch.object(agent, "_stop_vmm"), patch.object(agent, "_confirm_vmm_stopped", return_value=True), \
                patch.object(agent, "_teardown_tap"), patch.object(agent.time, "sleep"), \
                patch.object(agent.subprocess, "run"):
            out = agent.op_suspend({"id": "su5", "snapshot_local_path": str(d / "snap")})
        fc.assert_not_called()
        self.assertEqual(out["snapshot_type"], "full")
        self.assertEqual(agent._VMS["su5"]["state"], "suspended")

    # ---- host stop failures ----
    def test_host_stop_failure_in_suspend_is_typed_not_a_generic_error(self) -> None:
        d = pathlib.Path(agent.SBX_BASE, "hs1")
        (d / "snap").mkdir(parents=True)
        (d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        agent._reserve_tap("hs1", self.IDX)
        for tap in (f"fctap{self.IDX}", ""):                     # 有 / 没有 tap 名都一样
            agent._VMS["hs1"] = {"state": "running", "pid": 5555, "sock": "/s", "tap": tap,
                                 "tap_idx": 0 if not tap else self.IDX, "ip": "172.19.0.9",
                                 "dir": str(d), "runtime_unit": "u"}
            self.stop.side_effect = RuntimeError("sbx-vmm-runtime: failed to stop systemd unit")
            with patch.object(agent, "_vmm_writable_dir"), patch.object(agent, "_fc"), \
                    patch.object(agent, "_write_snapshot_manifest"), \
                    patch.object(agent, "_record_snapshot_verification"), \
                    patch.object(agent.subprocess, "run"), patch.object(agent.time, "sleep"):
                with self.assertRaises(agent.VmmStopUnconfirmed):
                    agent.op_suspend({"id": "hs1", "snapshot_local_path": str(d / "snap")})
            self.assertNotEqual(agent._VMS["hs1"]["state"], "suspended")
            agent._VMS["hs1"].pop("suspend_pending_stop", None)
        self.teardown.assert_not_called()

    def test_host_stop_failure_does_not_mask_the_original_error_or_skip_quarantine(self) -> None:
        self.stop.side_effect = RuntimeError("host control exploded")
        with patch.object(agent, "_start_fc", return_value=(4242, "/s", "unit")), \
                patch.object(agent, "_persist_runtime_metadata", side_effect=OSError("disk")):
            with self.assertRaises(OSError):                      # 原始错误,不是 stop 的 RuntimeError
                self._create("hs2")
        self._assert_kept("hs2")

    def test_host_stop_failure_over_http_is_409_not_500(self) -> None:
        import hashlib, http.client, time as _t, uuid
        import agent_auth
        d = pathlib.Path(agent.SBX_BASE, "hs3")
        (d / "snap").mkdir(parents=True)
        (d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        agent._reserve_tap("hs3", self.IDX)
        agent._VMS["hs3"] = {"state": "running", "pid": 5656, "sock": "/s",
                             "tap": f"fctap{self.IDX}", "tap_idx": self.IDX,
                             "ip": agent._tap_addresses(self.IDX)[1], "dir": str(d),
                             "runtime_unit": "u"}
        self.stop.side_effect = RuntimeError("stop failed")
        body = json.dumps({"id": "hs3", "snapshot_local_path": str(d / "snap")}).encode()
        key = b"k" * 48
        ts, nonce, sha = str(int(_t.time())), uuid.uuid4().hex, hashlib.sha256(body).hexdigest()
        headers = {agent_auth.HEADER_TIMESTAMP: ts, agent_auth.HEADER_NONCE: nonce,
                   agent_auth.HEADER_CONTENT_SHA256: sha,
                   agent_auth.HEADER_SIGNATURE: agent_auth.sign(key, ts, nonce, "POST", "/vm/suspend", sha),
                   "Content-Type": "application/json"}
        with patch.object(agent, "_AUTH", agent_auth.Verifier(key)), \
                patch.object(agent, "_check_caller_allowed", return_value=True), \
                patch.object(agent, "_vmm_writable_dir"), patch.object(agent, "_fc"), \
                patch.object(agent, "_write_snapshot_manifest"), \
                patch.object(agent, "_record_snapshot_verification"), \
                patch.object(agent.subprocess, "run"), patch.object(agent.time, "sleep"):
            srv = ThreadingHTTPServer(("127.0.0.1", 0), agent.Handler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            conn.request("POST", "/vm/suspend", body=body, headers=headers)
            resp = conn.getresponse()
            data = json.loads(resp.read())
        self.assertEqual((resp.status, data["reason"]), (409, "vmm_stop_unconfirmed"))

    # ---- quarantine conflict is its own typed reason ----
    def test_own_quarantine_conflict_is_tap_quarantined_not_plain_conflict(self) -> None:
        agent._reserve_tap("q9", self.IDX)
        agent._TAP_QUARANTINE.add("q9")
        with self.assertRaises(agent.TapQuarantined) as ctx:
            agent._reserve_tap("q9", self.IDX)
        self.assertIsInstance(ctx.exception, agent.TapAddressConflict)
        with self.assertRaises(agent.TapAddressConflict) as other:
            agent._reserve_tap("someone-else", self.IDX + agent._TAP_EXT_BLOCKS)
        self.assertNotIsInstance(other.exception, agent.TapQuarantined)

    # ---- :1568 /proc enumeration ----
    def test_proc_enumeration_failure_is_unconfirmed_not_no_process(self) -> None:
        patch.stopall()                                           # 用真实的 _confirm_vmm_stopped
        with patch.object(agent, "VMM_LAUNCH_MODE", "legacy"), \
                patch.object(agent.sys, "platform", "linux"), \
                patch.object(agent.os, "scandir", side_effect=PermissionError("hidepid")):
            with self.assertRaises(OSError):
                agent._legacy_vmm_pid("/x/api.sock", strict=True)
            self.assertIsNone(agent._legacy_vmm_pid("/x/api.sock"))  # 宽松模式(恢复路径)不变
            self.assertFalse(agent._confirm_vmm_stopped("e1", timeout=0))

    def test_unreadable_process_cmdline_is_unconfirmed(self) -> None:
        patch.stopall()

        class Entry:
            name = "123"

        class Scan:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def __iter__(self): return iter([Entry()])

        with patch.object(agent, "VMM_LAUNCH_MODE", "legacy"), \
                patch.object(agent.sys, "platform", "linux"), \
                patch.object(agent.os, "scandir", return_value=Scan()), \
                patch.object(agent.os, "access", return_value=True):
            with patch.object(agent, "_read_proc_cmdline", side_effect=PermissionError("denied")):
                self.assertFalse(agent._confirm_vmm_stopped("e2", timeout=0))
            with patch.object(agent, "_read_proc_cmdline", side_effect=FileNotFoundError()):
                self.assertTrue(agent._confirm_vmm_stopped("e2", timeout=0))  # 进程已退出:正常

    def test_launched_pid_is_kept_for_every_confirmation(self) -> None:
        patch.stopall()
        with patch.object(agent, "VMM_LAUNCH_MODE", "subprocess"), \
                patch.object(agent, "_legacy_vmm_pid", return_value=None), \
                patch.object(agent, "_pid_alive", return_value=True) as alive:
            agent._LAUNCHED_PIDS["e3"] = 6161
            self.assertFalse(agent._confirm_vmm_stopped("e3", timeout=0))
            alive.assert_called_with(6161)
        agent._LAUNCHED_PIDS.pop("e3", None)


FAKE_VERSION_BIN = """#!/usr/bin/env bash
echo "Firecracker v1.16.1"
"""

FAKE_SYSTEMD_RUN = """#!/usr/bin/env bash
echo "$@" >"$FAKE_RUN_LOG"
printf 'LoadState=loaded\\nActiveState=active\\nSubState=running\\nMainPID=4242\\nControlGroup=/sbx.slice/sbx-vmm-s1.service\\n' >"$FAKE_STATE"
"""


_BASH_TOO_OLD = subprocess.run(
    ["bash", "-c", "(( BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1] < 404 ))"]).returncode == 0


class ScriptStartRequiresStoppedProof(_HelperEnv):
    """宿主 start:unit 不是"明确已停"就拒绝,且不删 API socket / jail、不接管旧进程。"""

    def setUp(self) -> None:
        super().setUp()
        bin_dir = self.tmp / "bin"
        for name, body in (("firecracker", FAKE_VERSION_BIN), ("jailer", FAKE_VERSION_BIN),
                           ("systemd-run", FAKE_SYSTEMD_RUN)):
            path = bin_dir / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        self.sbx = self.tmp / "sbx" / "s1"
        self.sbx.mkdir(parents=True)
        self.sock = self.sbx / "api-resume.sock"
        self.sock.write_text("")
        self.marker = self.jail / "root" / "LIVE_MARKER"
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text("live")
        self.run_log = self.tmp / "run.log"
        self.env.update({"FC_BIN": str(bin_dir / "firecracker"),
                         "JAILER_BIN": str(bin_dir / "jailer"),
                         "FAKE_RUN_LOG": str(self.run_log)})

    def _start(self, **extra):
        env = {**self.env, **{k: str(v) for k, v in extra.items()}}
        return subprocess.run(
            [str(HELPER), "start", "--id", "s1", "--socket-name", "api-resume.sock",
             "--memory-mib", "1280", "--uid", "1000", "--gid", "1000", "--jailer", "1",
             "--bind-dir", str(self.sbx)],
            env=env, capture_output=True, text=True)

    def _assert_refused_untouched(self, out) -> None:
        self.assertEqual(out.returncode, 75, out.stderr)     # 启动前拒绝:node-agent 不隔离
        self.assertIn("not confirmed stopped", out.stderr)
        self.assertNotIn("already_running", out.stdout)
        self.assertTrue(self.marker.exists())         # jail 没删
        self.assertTrue(self.sock.exists())           # API socket 没删
        self.assertFalse(self.run_log.exists())       # 没起新 unit

    def test_active_unit_is_refused_not_adopted(self) -> None:
        self.state.write_text(_state("active", "running", pid=77))
        self._events(1)
        self._assert_refused_untouched(self._start())

    def test_deactivating_unit_is_refused(self) -> None:
        # 实机复现:中断的 stop(SIGTERM 被忽略)+ node-agent 重启后 resume
        self.state.write_text(_state("deactivating", "stop-sigterm", pid=167823))
        self._events(1)
        self._assert_refused_untouched(self._start())

    def test_unknown_or_unproven_state_is_refused(self) -> None:
        self.state.write_text(_state("inactive"))
        self._events(0)
        self._assert_refused_untouched(self._start(FAKE_SHOW_FAIL="1"))   # 状态读不到
        self._events(1)
        self._assert_refused_untouched(self._start())                     # cgroup 仍有进程
        self._events(0)
        self.state.write_text(_state("failed", "failed", pid=99))
        self._assert_refused_untouched(self._start())                     # MainPID 非 0

    def test_live_bind_dir_runtime_is_refused(self) -> None:
        # 本沙盒已停,但要 bind 进 jail(会被 chown)的暖池来源 unit 还在 deactivating → 拒绝
        self.state.write_text(_state("inactive", "dead", load="not-found", cgroup=""))
        shutil.rmtree(self.cg / "sbx.slice" / "sbx-vmm-s1.service")
        warm = self.tmp / "sbx" / "warm-1"
        warm.mkdir()
        states = self.tmp / "states"
        states.mkdir()
        (states / "sbx-vmm-warm-1.service").write_text(
            _state("deactivating", "stop-sigterm", pid=88, cgroup="/sbx.slice/sbx-vmm-warm-1.service"))
        env = {**self.env, "FAKE_STATE_DIR": str(states)}
        out = subprocess.run(
            [str(HELPER), "start", "--id", "s1", "--socket-name", "api-resume.sock",
             "--memory-mib", "1280", "--uid", "1000", "--gid", "1000", "--jailer", "1",
             "--bind-dir", str(self.sbx), "--bind-dir", str(warm)],
            env=env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 75, out.stderr)
        self.assertIn("bind dir runtime is not confirmed stopped", out.stderr)
        self.assertTrue(self.marker.exists())
        self.assertTrue(self.sock.exists())
        self.assertFalse(self.run_log.exists())

    def _start_with_alias(self, alias_src, states=None):
        env = dict(self.env)
        if states is not None:
            env["FAKE_STATE_DIR"] = str(states)
        self.state.write_text(_state("inactive", "dead", load="not-found", cgroup=""))
        shutil.rmtree(self.cg / "sbx.slice" / "sbx-vmm-s1.service", ignore_errors=True)
        return subprocess.run(
            [str(HELPER), "start", "--id", "s1", "--socket-name", "api-resume.sock",
             "--memory-mib", "1280", "--uid", "1000", "--gid", "1000", "--jailer", "1",
             "--bind-dir", str(self.sbx), "--bind-alias", f"{alias_src}:tplsrc",
             "--contract", "3"],
            env=env, capture_output=True, text=True)

    def test_live_alias_source_runtime_is_refused(self) -> None:
        # alias 源不在 --bind-dir / --bind-owner 里,但同样会被 mount 进 jail:它的 unit 也要明确已停
        warm = self.tmp / "sbx" / "warm-a"
        warm.mkdir()
        states = self.tmp / "states"
        states.mkdir()
        (states / "sbx-vmm-warm-a.service").write_text(
            _state("deactivating", "stop-sigterm", pid=90, cgroup="/sbx.slice/sbx-vmm-warm-a.service"))
        out = self._start_with_alias(warm, states)
        self.assertEqual(out.returncode, 75, out.stderr)
        self.assertIn("sbx-vmm-warm-a.service", out.stderr)
        self.assertTrue(self.marker.exists())
        self.assertTrue(self.sock.exists())
        self.assertFalse(self.run_log.exists())

    def test_alias_source_must_be_a_managed_sandbox_dir(self) -> None:
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        out = self._start_with_alias(outside)
        self.assertEqual(out.returncode, 1)
        self.assertIn("outside", out.stderr)
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.run_log.exists())

    def test_symlinked_bind_sources_are_rejected_before_any_change(self) -> None:
        # basename 是已证明停止的沙盒,但 symlink 实际指向别的沙盒的目录
        victim = self.tmp / "sbx" / "victim"
        victim.mkdir()
        link = self.tmp / "sbx" / "harmless"
        os.symlink(victim, link)
        for kwargs in ({"alias": link}, {"direct": link}):
            self.state.write_text(_state("inactive", "dead", load="not-found", cgroup=""))
            shutil.rmtree(self.cg / "sbx.slice" / "sbx-vmm-s1.service", ignore_errors=True)
            argv = [str(HELPER), "start", "--id", "s1", "--socket-name", "api-resume.sock",
                    "--memory-mib", "1280", "--uid", "1000", "--gid", "1000", "--jailer", "1",
                    "--bind-dir", str(self.sbx), "--contract", "3"]
            if "alias" in kwargs:
                argv += ["--bind-alias", f"{link}:tplsrc"]
            else:
                argv += ["--bind-dir", str(link)]
            out = subprocess.run(argv, env=self.env, capture_output=True, text=True)
            self.assertEqual(out.returncode, 1, (kwargs, out.stderr))
            self.assertIn("must not be a symlink", out.stderr)
            self.assertTrue(self.marker.exists())
            self.assertTrue(self.sock.exists())
            self.assertFalse(self.run_log.exists())

    def test_helper_declares_strict_start_and_gates_bind_owner_on_it(self) -> None:
        out = self._run("contract")
        info = json.loads(out.stdout)
        self.assertEqual(info["contract"], 3)
        self.assertIn("strict-start", info["capabilities"])
        self.assertTrue(agent._host_helper_strict_start(info))
        # --bind-owner 没带 --contract 3 → 在任何改动之前拒绝(退出码 1,不是 75)
        out = subprocess.run(
            [str(HELPER), "start", "--id", "s1", "--socket-name", "api-resume.sock",
             "--memory-mib", "1280", "--uid", "1000", "--gid", "1000", "--jailer", "1",
             "--bind-dir", str(self.sbx), "--bind-owner", "claimer", "--contract", "2"],
            env=self.env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 1)
        self.assertIn("--bind-owner requires --contract 3", out.stderr)
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.run_log.exists())

    def test_status_is_one_coherent_sample(self) -> None:
        # stopped 由同一次 systemd 采样推出:采样是 deactivating 就不可能同时报 stopped=true
        self.state.write_text(_state("deactivating", "stop-sigterm", pid=0))
        self._events(0)
        st = self._status()
        self.assertIs(st["stopped"], False)
        self.assertEqual(st["active_state"], "deactivating")

    def test_live_bind_owner_is_refused(self) -> None:
        # 被转移暖池目录的实际属主(--bind-owner)还在 deactivating → 拒绝,什么都不动
        self.state.write_text(_state("inactive", "dead", load="not-found", cgroup=""))
        shutil.rmtree(self.cg / "sbx.slice" / "sbx-vmm-s1.service")
        states = self.tmp / "states"
        states.mkdir()
        (states / "sbx-vmm-claimer.service").write_text(
            _state("deactivating", "stop-sigterm", pid=89, cgroup="/sbx.slice/sbx-vmm-claimer.service"))
        out = subprocess.run(
            [str(HELPER), "start", "--id", "s1", "--socket-name", "api-resume.sock",
             "--memory-mib", "1280", "--uid", "1000", "--gid", "1000", "--jailer", "1",
             "--bind-dir", str(self.sbx), "--bind-owner", "claimer", "--contract", "3"],
            env={**self.env, "FAKE_STATE_DIR": str(states)}, capture_output=True, text=True)
        self.assertEqual(out.returncode, 75, out.stderr)
        self.assertIn("sbx-vmm-claimer.service", out.stderr)
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.run_log.exists())

    @unittest.skipIf(_BASH_TOO_OLD, "helper targets bash >= 4.4 (empty arrays under set -u)")
    def test_explicitly_stopped_unit_is_cleaned_and_started(self) -> None:
        self.state.write_text(_state("inactive", "dead", load="not-found", cgroup=""))
        shutil.rmtree(self.cg / "sbx.slice" / "sbx-vmm-s1.service")
        out = self._start()
        self.assertEqual(out.returncode, 0, out.stderr)
        result = json.loads(out.stdout)
        self.assertIs(result["already_running"], False)
        self.assertEqual(result["pid"], 4242)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.sock.exists())
        self.assertTrue(self.run_log.exists())


class ResumeAndStartRequireStoppedProof(unittest.TestCase):
    """node-agent resume / launch:node-agent 重启后旧 VMM 还活着(active / deactivating / 状态不明)
    时,不得删 v.sock、socket、jail 或写恢复文件,也不得把快照 load 进旧进程 → 409。"""

    IDX = 310

    def setUp(self) -> None:
        agent._VMS.clear()
        agent._TAP_RESERVATIONS.clear()
        agent._TAP_QUARANTINE.clear()
        agent._TAP_QUARANTINE_DIRS.clear()
        agent._LAUNCHED_PIDS.clear()
        self.addCleanup(patch.stopall)
        for p in (patch.object(agent, "VMM_LAUNCH_MODE", "host-systemd"),
                  patch.object(agent, "_legacy_vmm_pid", return_value=None),
                  patch.object(agent, "_kernel_tap_addrs", return_value=[]),
                  patch.object(agent, "_require_compatible_firecracker"),
                  patch.object(agent, "_persist_runtime_metadata"),
                  patch.object(agent, "_teardown_tap")):
            p.start()
        self.sid = "rs1"
        self.d = pathlib.Path(agent.SBX_BASE, self.sid)
        (self.d / "snap").mkdir(parents=True)
        (self.d / "snap" / "vm.snapshot").write_bytes(b"s")
        (self.d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        (self.d / "snap" / "vm.mem.base").write_bytes(b"b" * 1024)
        (self.d / "rootfs.ext4").write_bytes(b"r")
        (self.d / "v.sock").write_bytes(b"")
        (self.d / "api-resume.sock").write_bytes(b"")
        self.addCleanup(shutil.rmtree, self.d, True)

    def _restart_node_agent(self, status) -> None:
        """模拟 node-agent 重启:旧 VMM 的 API socket 不响应 → 不被接管,_VMS 里没有它。"""
        def lenient(*a, strict=False, **k):           # 同 _runtime_status:非 strict 吞掉异常
            try:
                return status(*a, **k)
            except Exception:
                if strict:
                    raise
                return {}
        agent._VMS.clear()
        with patch.object(agent, "_runtime_status", lenient), \
                patch.object(agent, "_wait_sock", return_value=False):
            agent._recover_vms()
        self.assertNotIn(self.sid, agent._VMS)

    def _resume(self, status):
        with patch.object(agent, "_runtime_status", status), \
                patch.object(agent, "_record_snapshot_verification"), \
                patch.object(agent, "_host_control") as host, \
                patch.object(agent, "_fc") as fc, \
                patch.object(agent.time, "sleep"):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent._op_resume_impl({
                    "id": self.sid, "snapshot_local_path": str(self.d / "snap"),
                    "rootfs_path": str(self.d / "rootfs.ext4"), "tap_idx": self.IDX})
        return host, fc

    def _assert_untouched(self, host, fc) -> None:
        host.assert_not_called()                                   # 没调 helper start
        fc.assert_not_called()                                     # 没往任何进程 load 快照
        self.assertTrue((self.d / "v.sock").exists())
        self.assertTrue((self.d / "api-resume.sock").exists())
        self.assertFalse((self.d / "snap" / "vm.mem.merged").exists())   # 没写恢复文件
        # 预留之前就拒绝:恢复出来的预留原样保留,不变成持久隔离(停稳后可重试)
        self.assertEqual(agent._TAP_RESERVATIONS.get(self.sid)[1], agent._tap_block(self.IDX))
        self.assertNotIn(self.sid, agent._TAP_QUARANTINE)
        self.assertFalse((self.d / agent._TAP_QUARANTINE_FILE).exists())

    def test_unconfirmed_states_across_restart_touch_nothing(self) -> None:
        def raise_unknown(*a, **k):
            raise RuntimeError("host helper unavailable")
        cases = {
            "active": lambda *a, **k: {"active": True, "stopped": False, "pid": 77,
                                       "active_state": "active", "unit": "sbx-vmm-rs1.service"},
            "deactivating": lambda *a, **k: {"active": False, "stopped": False, "pid": 167823,
                                             "active_state": "deactivating",
                                             "sub_state": "stop-sigterm"},
            "unknown": raise_unknown,
            "missing_stopped_field": lambda *a, **k: {"active": False, "pid": 0},
        }
        for name, status in cases.items():
            with self.subTest(name):
                agent._TAP_RESERVATIONS.clear()
                agent._TAP_QUARANTINE.clear()
                self._restart_node_agent(status)
                agent._reserve_tap(self.sid, self.IDX)     # 重启后从 runtime.json 恢复的预留
                self._assert_untouched(*self._resume(status))

    def test_helper_already_running_is_rejected_not_adopted(self) -> None:
        # 旧版 helper 对 active unit 回 already_running:true:不接管、不 load、不当成新 VMM。
        stopped = lambda *a, **k: {"stopped": True, "active": False, "active_state": "inactive", "pid": 0, "cgroup_empty": True}  # noqa: E731
        reply = {"unit": "sbx-vmm-rs1.service", "pid": 77,
                 "socket": str(self.d / "api-resume.sock"), "already_running": True}
        with patch.object(agent, "_runtime_status", stopped), \
                patch.object(agent, "_host_control", return_value=reply), \
                patch.object(agent, "_link_runtime_socket") as link:
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent._launch_vmm(self.sid, "api-resume.sock", 128, bind_dirs=[str(self.d)])
        link.assert_not_called()
        self.assertNotIn(self.sid, agent._LAUNCHED_PIDS)

    def test_launch_without_stop_proof_never_calls_helper(self) -> None:
        deactivating = lambda *a, **k: {"stopped": False, "active_state": "deactivating"}  # noqa: E731
        with patch.object(agent, "_runtime_status", deactivating), \
                patch.object(agent, "_host_control") as host:
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent._launch_vmm(self.sid, "api.sock", 128, bind_dirs=[str(self.d)])
        host.assert_not_called()

    def test_vsock_reappearing_after_launch_is_not_removed(self) -> None:
        # 启动前已确认停止并删掉 v.sock;新 VMM load 前它又出现 = 有别的进程在用 → 失败关闭。
        def launch(*a, **k):
            (self.d / "v.sock").write_bytes(b"")
            return 4545, str(self.d / "api-resume.sock"), "unit"
        stopped = lambda *a, **k: {"stopped": True, "active": False, "active_state": "inactive", "pid": 0, "cgroup_empty": True}  # noqa: E731
        with patch.object(agent, "_runtime_status", stopped), \
                patch.object(agent, "_record_snapshot_verification"), \
                patch.object(agent, "_merge_diff_into_base",
                             side_effect=lambda b, d, m: shutil.copyfile(b, m)), \
                patch.object(agent, "_launch_vmm", side_effect=launch), \
                patch.object(agent, "_wait_sock", return_value=True), \
                patch.object(agent, "_prepin_vmm"), \
                patch.object(agent, "_stop_vmm") as stop, \
                patch.object(agent, "_confirm_vmm_stopped", side_effect=[True, False]), \
                patch.object(agent, "_fc") as fc:
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent._op_resume_impl({
                    "id": self.sid, "snapshot_local_path": str(self.d / "snap"),
                    "rootfs_path": str(self.d / "rootfs.ext4"), "tap_idx": self.IDX})
        fc.assert_not_called()
        stop.assert_called_once()                     # 停掉的是本次新起的 VMM
        self.assertTrue((self.d / "v.sock").exists())

    def test_explicitly_stopped_resume_clears_stale_vsock_and_launches(self) -> None:
        stopped = lambda *a, **k: {"stopped": True, "active": False, "active_state": "inactive", "pid": 0, "cgroup_empty": True}  # noqa: E731
        with patch.object(agent, "_runtime_status", stopped), \
                patch.object(agent, "_record_snapshot_verification"), \
                patch.object(agent, "_merge_diff_into_base",
                             side_effect=lambda b, d, m: shutil.copyfile(b, m)), \
                patch.object(agent, "_launch_vmm",
                             side_effect=RuntimeError("stop after launch")) as launch:
            with self.assertRaises(RuntimeError):
                agent._op_resume_impl({
                    "id": self.sid, "snapshot_local_path": str(self.d / "snap"),
                    "rootfs_path": str(self.d / "rootfs.ext4"), "tap_idx": self.IDX})
        launch.assert_called_once()
        self.assertFalse((self.d / "v.sock").exists())


def _status_by_id(states: dict):
    """_runtime_status 替身:按沙盒 id 给状态,未列出的 id = 完整的明确已停。"""
    def status(sandbox_id, *, strict=False):
        value = states.get(sandbox_id, FULL_STOP_PROOF)
        if isinstance(value, Exception):
            if strict:
                raise value
            return {}
        return dict(value)
    return status


DEACTIVATING = {"active": False, "stopped": False, "pid": 167823, "cgroup_empty": False,
                "active_state": "deactivating", "sub_state": "stop-sigterm"}


class PreflightBeforeWritesAndRetry(unittest.TestCase):
    """评审第 1 轮:预检在任何写入 / TAP 预留之前;暂时的拒绝不变成持久隔离;
    来源目录也要证明;恢复不替换活的兼容端点;整个操作持有本 ID 的锁。"""

    IDX = 320

    def setUp(self) -> None:
        for reg in (agent._VMS, agent._TAP_RESERVATIONS, agent._TAP_QUARANTINE,
                    agent._TAP_QUARANTINE_DIRS, agent._LAUNCHED_PIDS):
            reg.clear()
        self.addCleanup(patch.stopall)
        for p in (patch.object(agent, "VMM_LAUNCH_MODE", "host-systemd"),
                  patch.object(agent, "_legacy_vmm_pid", return_value=None),
                  patch.object(agent, "_kernel_tap_addrs", return_value=[]),
                  patch.object(agent, "_require_compatible_firecracker"),
                  patch.object(agent, "_persist_runtime_metadata"),
                  patch.object(agent, "_teardown_tap"),
                  patch.object(agent.time, "sleep")):
            p.start()
        self.addCleanup(lambda: [shutil.rmtree(f"{agent.SBX_BASE}/{n}", ignore_errors=True)
                                 for n in os.listdir(agent.SBX_BASE)])

    def _snapshot(self, owner: str) -> pathlib.Path:
        d = pathlib.Path(agent.SBX_BASE, owner)
        (d / "snap").mkdir(parents=True)
        (d / "snap" / "vm.snapshot").write_bytes(b"s")
        (d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        (d / "rootfs.ext4").write_bytes(b"r")
        (d / "v.sock").write_bytes(b"")
        return d

    def _resume_body(self, sid: str, owner: str) -> dict:
        d = pathlib.Path(agent.SBX_BASE, owner)
        return {"id": sid, "snapshot_local_path": str(d / "snap"),
                "rootfs_path": str(d / "rootfs.ext4"), "tap_idx": self.IDX}

    def test_transient_refusal_then_same_id_retry_succeeds(self) -> None:
        d = self._snapshot("rt1")
        agent._reserve_tap("rt1", self.IDX)                    # 重启后恢复的预留
        launched = []

        def launch(sid, *a, **k):
            launched.append(sid)
            return 4646, str(d / "api-resume.sock"), "sbx-vmm-rt1.service"
        common = [patch.object(agent, "_record_snapshot_verification"),
                  patch.object(agent, "_launch_vmm", side_effect=launch),
                  patch.object(agent, "_wait_sock", return_value=True),
                  patch.object(agent, "_prepin_vmm"),
                  patch.object(agent, "_setup_tap_locked",
                               side_effect=lambda i, _uid: (f"fctap{i}", *agent._tap_addresses(i))),
                  patch.object(agent, "_pin_vcpu_threads", return_value=[]),
                  patch.object(agent, "_vsock_exec", side_effect=RuntimeError("no guest"))]
        for c in common:
            c.start()
        with patch.object(agent, "_runtime_status", _status_by_id({"rt1": DEACTIVATING})), \
                patch.object(agent, "_fc") as fc:
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_resume(self._resume_body("rt1", "rt1"))
        fc.assert_not_called()
        self.assertEqual(launched, [])
        self.assertNotIn("rt1", agent._TAP_QUARANTINE)
        self.assertFalse((d / agent._TAP_QUARANTINE_FILE).exists())
        self.assertTrue((d / "snap" / "vm.snapshot").exists())
        self.assertTrue((d / "v.sock").exists())
        # 旧运行时真正停稳后,同 ID 重试成功,快照没被毁
        with patch.object(agent, "_runtime_status", _status_by_id({})), \
                patch.object(agent, "_fc", return_value={}) as fc:
            agent.op_resume(self._resume_body("rt1", "rt1"))
        self.assertEqual(launched, ["rt1"])
        self.assertEqual(fc.call_args_list[0].args[2], "/snapshot/load")
        self.assertEqual(agent._VMS["rt1"]["state"], "running")
        self.assertTrue((d / "snap" / "vm.snapshot").exists())

    def test_live_warm_source_blocks_claim_before_any_transfer(self) -> None:
        self._snapshot("warm-s")
        agent._reserve_tap("warm-s", self.IDX)
        with patch.object(agent, "_runtime_status", _status_by_id({"warm-s": DEACTIVATING})), \
                patch.object(agent, "_record_snapshot_verification") as verify, \
                patch.object(agent, "_launch_vmm") as launch:
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_resume(self._resume_body("real-s", "warm-s"))
        verify.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(list(agent._TAP_RESERVATIONS), ["warm-s"])   # TAP 没转移
        self.assertEqual(agent._TAP_QUARANTINE, set())
        self.assertFalse(os.path.exists(f"{agent.SBX_BASE}/real-s"))

    def test_create_refuses_before_overwriting_rootfs(self) -> None:
        d = pathlib.Path(agent.SBX_BASE, "cr1")
        d.mkdir()
        (d / "rootfs.ext4").write_bytes(b"still mapped")
        with patch.object(agent, "_runtime_status", _status_by_id({"cr1": RuntimeError("helper")})), \
                patch.object(agent.subprocess, "run") as run, \
                patch.object(agent, "_setup_tap_locked") as tap:
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_create({"id": "cr1", "tap_idx": self.IDX, "cpu": 1, "mem_mib": 128})
        run.assert_not_called()
        tap.assert_not_called()
        self.assertEqual((d / "rootfs.ext4").read_bytes(), b"still mapped")
        self.assertNotIn("cr1", agent._TAP_RESERVATIONS)
        self.assertNotIn("cr1", agent._TAP_QUARANTINE)

    def test_template_refuses_before_writing_files(self) -> None:
        tdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tdir, True)
        for name in ("vm.mem", "vm.snapshot", "rootfs.ext4"):
            pathlib.Path(tdir, name).write_bytes(b"x")
        meta = {"source_id": "tplsrc", "sha256": "0" * 64, "vcpus": 1}
        with patch.object(agent, "_runtime_status", _status_by_id({"tp1": DEACTIVATING})):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent._create_from_template_reserved("tp1", tdir, self.IDX, meta, "tplsrc")
        self.assertFalse(os.path.exists(f"{agent.SBX_BASE}/tp1/snap"))
        self.assertNotIn("tp1", agent._TAP_RESERVATIONS)
        self.assertNotIn("tp1", agent._TAP_QUARANTINE)

    def test_compatibility_link_never_replaces_a_real_endpoint(self) -> None:
        d = pathlib.Path(agent.SBX_BASE, "ln1")
        d.mkdir()
        real = d / "api.sock"
        real.write_bytes(b"live endpoint")
        agent._link_runtime_socket("ln1", "api.sock", "/srv/jailer/x/api.sock")
        self.assertFalse(real.is_symlink())
        self.assertEqual(real.read_bytes(), b"live endpoint")
        link = d / "api-resume.sock"
        os.symlink("/srv/jailer/old/api-resume.sock", link)
        agent._link_runtime_socket("ln1", "api-resume.sock", "/srv/jailer/new/api-resume.sock",
                                   replace=False)                   # 恢复:不动已存在的
        self.assertEqual(os.readlink(link), "/srv/jailer/old/api-resume.sock")
        agent._link_runtime_socket("ln1", "api-resume.sock", "/srv/jailer/new/api-resume.sock")
        self.assertEqual(os.readlink(link), "/srv/jailer/new/api-resume.sock")

    def test_recovery_does_not_replace_existing_compatibility_endpoint(self) -> None:
        d = pathlib.Path(agent.SBX_BASE, "rc1")
        d.mkdir()
        (d / "api.sock").write_bytes(b"live endpoint")
        jail_sock = "/srv/jailer/firecracker/rc1/root/run/api.sock"
        status = {"unit": "sbx-vmm-rc1.service", "pid": 9, "active": True, "stopped": False,
                  "socket": jail_sock}
        with patch.object(agent, "_runtime_status", return_value=status), \
                patch.object(agent.os.path, "exists",
                             side_effect=lambda p, _e=os.path.exists: p == jail_sock or _e(p)), \
                patch.object(agent, "_wait_sock", side_effect=lambda p, **k: p == jail_sock), \
                patch.object(agent, "_fc", return_value={"state": "Running"}), \
                patch.object(agent, "_adopt_pinning"):
            agent._recover_vms()
        self.assertFalse((d / "api.sock").is_symlink())
        self.assertEqual((d / "api.sock").read_bytes(), b"live endpoint")

    def test_lifecycle_ops_hold_the_per_id_lock_throughout(self) -> None:
        seen = {}

        def probe(name, sid):
            def inner(*a, **k):
                result = {}

                def other_caller():
                    with agent._try_vm_operation_lock(sid) as free:
                        result["free"] = free
                t = threading.Thread(target=other_caller)
                t.start()
                t.join(5)
                seen[name] = result["free"]
                raise RuntimeError("stop here")
            return inner
        for name, op, inner, body in (
                ("create", agent.op_create, "_op_create_locked",
                 {"id": "lk1", "tap_idx": self.IDX}),
                ("resume", agent.op_resume, "_op_resume_impl", {"id": "lk2"}),
                ("template", agent.op_create_from_template, "_op_create_from_template_locked",
                 {"id": "lk3"})):
            with patch.object(agent, inner, side_effect=probe(name, body["id"])):
                with self.assertRaises(RuntimeError):
                    op(body)
        self.assertEqual(seen, {"create": False, "resume": False, "template": False})


class _ResumeHarness(unittest.TestCase):
    """评审第 2 轮:恢复条目需核对、幂等返回与预检只读、按实际属主加锁 / 证明、
    启动前拒绝不隔离(不 mock 掉 _launch_vmm)。"""

    IDX = 330

    def setUp(self) -> None:
        for reg in (agent._VMS, agent._TAP_RESERVATIONS, agent._TAP_QUARANTINE,
                    agent._TAP_QUARANTINE_DIRS, agent._LAUNCHED_PIDS):
            reg.clear()
        self.addCleanup(patch.stopall)
        for p in (patch.object(agent, "VMM_LAUNCH_MODE", "host-systemd"),
                  patch.object(agent, "_legacy_vmm_pid", return_value=None),
                  patch.object(agent, "_kernel_tap_addrs", return_value=[]),
                  patch.object(agent, "_require_compatible_firecracker"),
                  patch.object(agent, "_teardown_tap"),
                  patch.object(agent, "_record_snapshot_verification"),
                  patch.object(agent, "_prepin_vmm"),
                  patch.object(agent, "_pin_vcpu_threads", return_value=[]),
                  patch.object(agent, "_vsock_exec", side_effect=RuntimeError("no guest")),
                  patch.object(agent, "_setup_tap_locked",
                               side_effect=lambda i, _uid: (f"fctap{i}", *agent._tap_addresses(i))),
                  patch.object(agent.time, "sleep")):
            p.start()
        self.addCleanup(lambda: [shutil.rmtree(f"{agent.SBX_BASE}/{n}", ignore_errors=True)
                                 for n in os.listdir(agent.SBX_BASE)])

    def _snapshot(self, owner: str) -> pathlib.Path:
        d = pathlib.Path(agent.SBX_BASE, owner)
        (d / "snap").mkdir(parents=True)
        (d / "snap" / "vm.snapshot").write_bytes(b"s")
        (d / "snap" / "vm.mem").write_bytes(b"m" * 1024)
        (d / "rootfs.ext4").write_bytes(b"r")
        return d

    def _body(self, sid: str, owner: str) -> dict:
        d = pathlib.Path(agent.SBX_BASE, owner)
        return {"id": sid, "snapshot_local_path": str(d / "snap"),
                "rootfs_path": str(d / "rootfs.ext4"), "tap_idx": self.IDX}

    def _host(self, statuses: dict, start_reply=None, start_error=None):
        """_host_control 替身:status 按 id 取(可为列表 = 依次返回 / 异常),start 记录参数。"""
        self.starts = []

        def host(executable, args, *, timeout):
            if args[0] == "status":
                value = statuses.get(args[2], FULL_STOP_PROOF)
                if isinstance(value, list):
                    value = value.pop(0) if len(value) > 1 else value[0]
                if isinstance(value, Exception):
                    raise value
                return dict(value)
            if args[0] == "start":
                self.starts.append(list(args))
                if start_error:
                    raise start_error
                return start_reply or {"unit": f"sbx-vmm-{args[2]}.service", "pid": 5151,
                                       "socket": f"{agent.SBX_BASE}/{args[2]}/api-resume.sock",
                                       "already_running": False}
            return {}
        return patch.object(agent, "_host_control", side_effect=host)

    def _recover_live_but_deactivating(self, sid: str) -> pathlib.Path:
        d = self._snapshot(sid)
        (d / "api-resume.sock").write_bytes(b"")
        os.symlink("/elsewhere/v.sock", d / "v.sock")
        with self._host({sid: DEACTIVATING}), \
                patch.object(agent, "_wait_sock", return_value=True), \
                patch.object(agent, "_fc", return_value={"state": "Running"}), \
                patch.object(agent, "_adopt_pinning"):
            agent._recover_vms()
        self.assertTrue(agent._VMS[sid].get("recovered_unverified"))
        self.assertTrue((d / "v.sock").is_symlink())            # 恢复不删 legacy v.sock
        return d


class ReviewRound2(_ResumeHarness):
    """评审第 2 轮:恢复条目需核对、幂等返回与预检只读、按实际属主加锁 / 证明、
    启动前拒绝不隔离(不 mock 掉 _launch_vmm)。"""

    # ---- 1) 恢复条目需核对 ----
    def test_recovered_deactivating_entry_is_not_stale_success(self) -> None:
        self._recover_live_but_deactivating("rv1")
        with self._host({"rv1": DEACTIVATING}), \
                patch.object(agent, "_wait_sock", return_value=True):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_resume(self._body("rv1", "rv1"))
        self.assertEqual(self.starts, [])

    def test_recovered_entry_is_dropped_once_really_stopped_and_resume_proceeds(self) -> None:
        d = self._recover_live_but_deactivating("rv2")
        agent._reserve_tap("rv2", self.IDX)
        with self._host({}), patch.object(agent, "_wait_sock", return_value=True), \
                patch.object(agent, "_fc", return_value={}) as fc:
            out = agent.op_resume(self._body("rv2", "rv2"))
        self.assertNotIn("already_exists", out)
        self.assertEqual(len(self.starts), 1)
        self.assertEqual(fc.call_args_list[0].args[2], "/snapshot/load")
        self.assertFalse((d / "v.sock").is_symlink())           # 证明之后才清理

    def test_recovered_entry_confirmed_active_returns_idempotent_result(self) -> None:
        self._recover_live_but_deactivating("rv3")
        active = {"active": True, "active_state": "active", "pid": 77, "stopped": False}
        with self._host({"rv3": active}), patch.object(agent, "_wait_sock", return_value=True):
            out = agent.op_resume(self._body("rv3", "rv3"))
        self.assertTrue(out["already_exists"])
        self.assertNotIn("recovered_unverified", agent._VMS["rv3"])

    # ---- 2) 只读 ----
    def test_idempotent_return_and_preflight_are_read_only(self) -> None:
        self._snapshot("warm-r")
        agent._VMS["warm-r"] = {"state": "suspended"}
        agent._VMS["ro1"] = {"state": "running", "ip": "1.2.3.4",
                             "owned_dirs": [f"{agent.SBX_BASE}/ro1"]}
        with patch.object(agent, "_persist_runtime_metadata") as persist, \
                patch.object(agent, "_write_ownership") as write:
            with self.assertRaises(RuntimeError):                 # 来源不是本条目记录的
                agent.op_resume(self._body("ro1", "warm-r"))
            self.assertIn("warm-r", agent._VMS)                   # 没弹出来源
            self.assertEqual(agent._VMS["ro1"]["owned_dirs"], [f"{agent.SBX_BASE}/ro1"])
            agent._VMS["ro1"]["owned_dirs"].append(f"{agent.SBX_BASE}/warm-r")
            self.assertTrue(agent.op_resume(self._body("ro1", "warm-r"))["already_exists"])
            # 旧版沙盒(没有账本)被预检拒绝:不做账本迁移写入
            agent._VMS.clear()
            self._snapshot("ro2")
            with self._host({"ro2": DEACTIVATING}):
                with self.assertRaises(agent.VmmStopUnconfirmed):
                    agent.op_resume(self._body("ro2", "ro2"))
        persist.assert_not_called()
        write.assert_not_called()

    # ---- 3) 实际属主 ----
    def _claimed_warm_dir(self):
        """claimer 之前认领过 warm-t(账本里记着),现在另一个沙盒要从 warm-t 的快照恢复。"""
        self._snapshot("warm-t")
        pathlib.Path(agent.SBX_BASE, "claimer").mkdir()
        agent._write_ownership("claimer", [f"{agent.SBX_BASE}/claimer", f"{agent.SBX_BASE}/warm-t"])

    def test_transferred_warm_dir_owner_must_be_stopped(self) -> None:
        self._claimed_warm_dir()
        with self._host({"claimer": DEACTIVATING}):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_resume(self._body("other", "warm-t"))
        self.assertEqual(self.starts, [])
        self.assertNotIn("other", agent._TAP_RESERVATIONS)

    def test_transferred_warm_dir_owner_is_locked_and_passed_to_helper(self) -> None:
        self._claimed_warm_dir()
        held, release = threading.Event(), threading.Event()

        def hold():
            with agent._vm_operation_lock("claimer"):
                held.set()
                release.wait(5)
        t = threading.Thread(target=hold)
        t.start()
        held.wait(5)
        try:
            with self._host({}):
                with self.assertRaises(agent.SandboxBusy):
                    agent.op_resume(self._body("other", "warm-t"))
        finally:
            release.set()
            t.join(5)
        self.assertEqual(self.starts, [])
        with self._host({}), patch.object(agent, "_wait_sock", return_value=True), \
                patch.object(agent, "_persist_runtime_metadata"), \
                patch.object(agent, "_fc", return_value={}):
            agent.op_resume(self._body("other", "warm-t"))
        args = self.starts[0]
        self.assertEqual(args[args.index("--bind-owner") + 1], "claimer")

    # ---- 4) 启动前拒绝 vs 启动结果不明 ----
    def _assert_released_cleanly(self, sid: str) -> None:
        self.assertNotIn(sid, agent._TAP_QUARANTINE)
        self.assertFalse(pathlib.Path(agent.SBX_BASE, sid, agent._TAP_QUARANTINE_FILE).exists())
        self.assertEqual(agent._TAP_RESERVATIONS[sid][1], agent._tap_block(self.IDX))  # 还原为原预留

    def test_transient_second_proof_failure_does_not_quarantine_and_retry_succeeds(self) -> None:
        self._snapshot("sp1")
        agent._reserve_tap("sp1", self.IDX)
        # 预检通过,紧接着 _launch_vmm 的复核读状态失败(瞬时)
        with self._host({"sp1": [FULL_STOP_PROOF, RuntimeError("helper hiccup"), FULL_STOP_PROOF]}), \
                patch.object(agent, "_fc") as fc:
            with self.assertRaises(agent.VmmStartRefused):
                agent.op_resume(self._body("sp1", "sp1"))
        fc.assert_not_called()
        self.assertEqual(self.starts, [])
        self._assert_released_cleanly("sp1")
        with self._host({}), patch.object(agent, "_wait_sock", return_value=True), \
                patch.object(agent, "_persist_runtime_metadata"), \
                patch.object(agent, "_fc", return_value={}):
            agent.op_resume(self._body("sp1", "sp1"))
        self.assertEqual(agent._VMS["sp1"]["state"], "running")

    def test_helper_pre_start_refusal_rc75_does_not_quarantine(self) -> None:
        self._snapshot("sp2")
        agent._reserve_tap("sp2", self.IDX)
        refused = subprocess.CalledProcessError(agent.HOST_START_REFUSED_RC, ["sbx-vmm-runtime"])
        with self._host({}, start_error=refused):
            with self.assertRaises(agent.VmmStartRefused):
                agent.op_resume(self._body("sp2", "sp2"))
        self.assertEqual(len(self.starts), 1)
        self._assert_released_cleanly("sp2")

    def test_ambiguous_start_is_still_quarantined(self) -> None:
        self._snapshot("sp3")
        agent._reserve_tap("sp3", self.IDX)
        reply = {"unit": "sbx-vmm-sp3.service", "pid": 77, "socket": "/s", "already_running": True}
        with self._host({"sp3": [FULL_STOP_PROOF, FULL_STOP_PROOF, DEACTIVATING]},
                        start_reply=reply):
            with self.assertRaises(agent.VmmStopUnconfirmed) as ctx:
                agent.op_resume(self._body("sp3", "sp3"))
        self.assertNotIsInstance(ctx.exception, agent.VmmStartRefused)
        self.assertIn("sp3", agent._TAP_QUARANTINE)

    def test_create_second_proof_failure_releases_cleanly(self) -> None:
        with self._host({"cp1": [FULL_STOP_PROOF, RuntimeError("hiccup"), FULL_STOP_PROOF]}), \
                patch.object(agent, "_cached_rootfs_template", return_value="/dev/null"), \
                patch.object(agent, "_rootfs_template_path", return_value="/dev/null"), \
                patch.object(agent.subprocess, "run"), patch.object(agent.os, "chmod"):
            with self.assertRaises(agent.VmmStartRefused):
                agent.op_create({"id": "cp1", "tap_idx": self.IDX, "cpu": 1, "mem_mib": 128})
        agent._teardown_tap.assert_called_once_with(f"fctap{self.IDX}")
        self.assertNotIn("cp1", agent._TAP_RESERVATIONS)
        self.assertNotIn("cp1", agent._TAP_QUARANTINE)


class ReviewRound3(_ResumeHarness):
    """评审第 3 轮:先锁目录身份再重扫属主并原样使用证明过的 bind 集合;create / template /
    destroy 共用属主围栏(持久化的反向归属);warm 来源也要核对,待定 suspend 不被丢弃。"""

    IDX = 340

    def _started_ok(self):
        return (patch.object(agent, "_wait_sock", return_value=True),
                patch.object(agent, "_persist_runtime_metadata"),
                patch.object(agent, "_fc", return_value={}))

    def _claim(self, claimer: str, warm: str) -> None:
        """账本里记着:claimer 认领过 warm 目录(claimer 现在是重启后不在 _VMS 的 suspended)。"""
        pathlib.Path(agent.SBX_BASE, claimer).mkdir(exist_ok=True)
        agent._write_ownership(claimer, [f"{agent.SBX_BASE}/{claimer}", f"{agent.SBX_BASE}/{warm}"])

    # ---- 1) 先锁身份、再重扫属主、精确使用证明过的集合 ----
    def test_claimant_that_appears_after_identity_locks_is_locked_and_proved(self) -> None:
        self._snapshot("warm-n")
        real_scan = agent._claims_on
        calls = {"n": 0}

        def scan(sid, targets):
            calls["n"] += 1
            if calls["n"] == 1:              # 第一次扫描时转移还没完成
                return {}
            return {"late": set(targets)}    # 持目录身份锁之后,认领者出现了
        with self._host({"late": DEACTIVATING}), patch.object(agent, "_claims_on", scan):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_resume(self._body("other", "warm-n"))
        self.assertGreaterEqual(calls["n"], 2)                  # 重扫发生了
        self.assertEqual(self.starts, [])                        # 没起 VMM
        self.assertNotIn("other", agent._TAP_RESERVATIONS)

    def test_claimant_found_on_rescan_is_busy_fenced(self) -> None:
        self._snapshot("warm-o")
        calls = {"n": 0}

        def scan(sid, targets):
            calls["n"] += 1
            return {} if calls["n"] == 1 else {"late2": set(targets)}
        held, release = threading.Event(), threading.Event()

        def hold():
            with agent._vm_operation_lock("late2"):
                held.set()
                release.wait(5)
        t = threading.Thread(target=hold)
        t.start()
        held.wait(5)
        try:
            with self._host({}), patch.object(agent, "_claims_on", scan):
                with self.assertRaises(agent.SandboxBusy):
                    agent.op_resume(self._body("other2", "warm-o"))
        finally:
            release.set()
            t.join(5)
        self.assertEqual(self.starts, [])

    def test_bind_set_that_changes_before_launch_is_refused_cleanly(self) -> None:
        d = self._snapshot("bs1")
        agent._reserve_tap("bs1", self.IDX)
        real = agent._resume_bind_set
        calls = {"n": 0}

        def changing(sid, snap_dir):
            calls["n"] += 1
            result = real(sid, snap_dir)
            return result if calls["n"] <= 2 else [*result, f"{agent.SBX_BASE}/intruder"]
        with self._host({}), patch.object(agent, "_resume_bind_set", changing):
            with self.assertRaises(agent.VmmStartRefused):
                agent.op_resume(self._body("bs1", "bs1"))
        self.assertEqual(self.starts, [])
        self.assertNotIn("bs1", agent._TAP_QUARANTINE)
        self.assertTrue((d / "snap" / "vm.snapshot").exists())

    def test_helper_receives_exactly_the_proven_bind_set(self) -> None:
        self._snapshot("warm-p")
        self._claim("claimer-p", "warm-p")
        pathlib.Path(agent.SBX_BASE, "other3").mkdir()
        agent._write_ownership("other3", [f"{agent.SBX_BASE}/other3"])
        a, b, c = self._started_ok()
        with self._host({}), a, b, c:
            agent.op_resume(self._body("other3", "warm-p"))
        args = self.starts[0]
        dirs = [args[i + 1] for i, v in enumerate(args) if v == "--bind-dir"]
        self.assertEqual(dirs, [f"{agent.SBX_BASE}/other3", f"{agent.SBX_BASE}/warm-p"])
        self.assertEqual(args[args.index("--bind-owner") + 1], "claimer-p")
        self.assertEqual(args[args.index("--contract") + 1], "3")

    # ---- 2) create / template / destroy 共用围栏 ----
    def test_create_refuses_to_overwrite_a_directory_adopted_after_restart(self) -> None:
        d = self._snapshot("warm-c")
        self._claim("claimer-c", "warm-c")
        with self._host({}), patch.object(agent.subprocess, "run") as run, \
                patch.object(agent, "_cached_rootfs_template", return_value="/dev/null"), \
                patch.object(agent, "_rootfs_template_path", return_value="/dev/null"):
            with self.assertRaises(agent.DirectoryAdopted):
                agent.op_create({"id": "warm-c", "tap_idx": self.IDX, "cpu": 1, "mem_mib": 128})
        run.assert_not_called()
        self.assertEqual((d / "rootfs.ext4").read_bytes(), b"r")
        self.assertNotIn("warm-c", agent._TAP_RESERVATIONS)

    def test_template_create_refuses_an_adopted_directory(self) -> None:
        self._snapshot("warm-t2")
        self._claim("claimer-t2", "warm-t2")
        tdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tdir, True)
        for name in ("vm.mem", "vm.snapshot", "rootfs.ext4"):
            pathlib.Path(tdir, name).write_bytes(b"x")
        meta = {"source_id": "tplsrc", "sha256": "0" * 64, "vcpus": 1}
        with self._host({}):
            with self.assertRaises(agent.DirectoryAdopted):
                agent._create_from_template_reserved("warm-t2", tdir, self.IDX, meta, "tplsrc")
        self.assertFalse(os.path.exists(f"{agent.SBX_BASE}/warm-t2/{agent._TEMPLATE_SOURCE_FILE}"))

    def test_destroy_keeps_a_directory_adopted_by_a_persisted_claimant(self) -> None:
        d = self._snapshot("warm-d")
        self._claim("claimer-d", "warm-d")
        with self._host({}), patch.object(agent, "_live_runtime_socket", return_value=None):
            agent.op_destroy({"id": "warm-d"})
        self.assertTrue((d / "rootfs.ext4").exists())              # 认领者的状态没被删
        self.assertTrue((d / "snap" / "vm.snapshot").exists())

    def test_destroy_is_busy_while_the_claimant_has_an_operation_in_flight(self) -> None:
        d = self._snapshot("warm-e")
        self._claim("claimer-e", "warm-e")
        held, release = threading.Event(), threading.Event()

        def hold():
            with agent._vm_operation_lock("claimer-e"):
                held.set()
                release.wait(5)
        t = threading.Thread(target=hold)
        t.start()
        held.wait(5)
        try:
            with self._host({}), patch.object(agent, "_live_runtime_socket", return_value=None):
                with self.assertRaises(agent.SandboxBusy):
                    agent.op_destroy({"id": "warm-e"})
        finally:
            release.set()
            t.join(5)
        self.assertTrue((d / "rootfs.ext4").exists())

    def test_destroy_without_claimants_still_deletes(self) -> None:
        d = self._snapshot("plain-d")
        with self._host({}), patch.object(agent, "_live_runtime_socket", return_value=None):
            agent.op_destroy({"id": "plain-d"})
        self.assertFalse(d.exists())

    # ---- 隔离中的认领者(warm resume 停止未确认后记在隔离里) ----
    def _quarantined_claim(self, claimer: str, warm: str) -> None:
        agent._reserve_tap(claimer, self.IDX + 1)
        agent._quarantine_tap(claimer, (f"{agent.SBX_BASE}/{warm}",))
        self.assertNotIn(claimer, agent._VMS)                    # 条目 / 账本里都没有它

    def test_quarantined_claimant_is_fenced_and_proved_for_resume_and_create(self) -> None:
        d = self._snapshot("warm-q")
        self._quarantined_claim("claimer-q", "warm-q")
        with self._host({"claimer-q": DEACTIVATING}):
            with self.assertRaises(agent.VmmStopUnconfirmed):    # 认领者的 VMM 可能还在用 warm 源
                agent.op_resume(self._body("other-q", "warm-q"))
            with patch.object(agent.subprocess, "run") as run:
                with self.assertRaises(agent.DirectoryAdopted):  # 目录仍属认领者:不能覆盖
                    agent.op_create({"id": "warm-q", "tap_idx": self.IDX, "cpu": 1, "mem_mib": 128})
        run.assert_not_called()
        self.assertEqual(self.starts, [])
        self.assertEqual((d / "rootfs.ext4").read_bytes(), b"r")

    def test_quarantined_claimant_lock_is_taken(self) -> None:
        self._snapshot("warm-q2")
        self._quarantined_claim("claimer-q2", "warm-q2")
        held, release = threading.Event(), threading.Event()

        def hold():
            with agent._vm_operation_lock("claimer-q2"):
                held.set()
                release.wait(5)
        t = threading.Thread(target=hold)
        t.start()
        held.wait(5)
        try:
            with self._host({}):
                with self.assertRaises(agent.SandboxBusy):
                    agent.op_resume(self._body("other-q2", "warm-q2"))
        finally:
            release.set()
            t.join(5)
        self.assertEqual(self.starts, [])

    # ---- 3) warm 来源核对;待定 suspend 不丢弃 ----
    def test_recovered_unverified_warm_source_that_really_stopped_does_not_block_claim(self) -> None:
        d = self._recover_live_but_deactivating("warm-r3")
        agent._reserve_tap("warm-r3", self.IDX)
        a, b, c = self._started_ok()
        # 来源现在明确已停:陈旧的 running 条目必须被丢掉,否则 _reserve_tap 永远拒绝接管
        with self._host({}), a, b, c:
            out = agent.op_resume(self._body("real-r3", "warm-r3"))
        self.assertNotIn("already_exists", out)
        self.assertNotIn("warm-r3", agent._VMS)
        self.assertEqual(agent._VMS["real-r3"]["state"], "running")
        self.assertEqual(len(self.starts), 1)

    def test_recovered_unverified_warm_source_still_deactivating_blocks_claim(self) -> None:
        self._recover_live_but_deactivating("warm-r4")
        agent._reserve_tap("warm-r4", self.IDX)
        with self._host({"warm-r4": DEACTIVATING}), patch.object(agent, "_wait_sock", return_value=True):
            with self.assertRaises(agent.VmmStopUnconfirmed):
                agent.op_resume(self._body("real-r4", "warm-r4"))
        self.assertEqual(self.starts, [])
        self.assertIn("warm-r4", agent._VMS)

    def test_recovered_pending_suspend_is_kept_and_suspend_retry_completes(self) -> None:
        sid = "ps1"
        d = self._snapshot(sid)
        (d / "api.sock").write_bytes(b"")
        agent._reserve_tap(sid, self.IDX)
        with patch.object(agent, "_persist_runtime_metadata", wraps=None):
            pass
        patch.stopall()
        for p in (patch.object(agent, "VMM_LAUNCH_MODE", "host-systemd"),
                  patch.object(agent, "_legacy_vmm_pid", return_value=None),
                  patch.object(agent, "_kernel_tap_addrs", return_value=[]),
                  patch.object(agent, "_teardown_tap"),
                  patch.object(agent.time, "sleep")):
            p.start()
        agent._persist_runtime_metadata(sid, {
            "state": "suspending", "tap": f"fctap{self.IDX}", "tap_idx": self.IDX,
            "ip": agent._tap_addresses(self.IDX)[1], "runtime_unit": "sbx-vmm-ps1.service",
            "suspend_pending_stop": str(d / "snap"), "suspend_pending_meta": ("diff", 1.0)})
        agent._VMS.clear()
        with self._host({sid: DEACTIVATING}), \
                patch.object(agent, "_wait_sock", return_value=True), \
                patch.object(agent, "_fc", return_value={"state": "Paused"}), \
                patch.object(agent, "_adopt_pinning"):
            agent._recover_vms()
        entry = agent._VMS[sid]
        self.assertEqual(entry["state"], "suspending")
        agent._quarantine_tap(sid)                              # 之前未确认停止留下的隔离
        # 重启后 resume 进来:不能把待定 suspend 条目当陈旧条目丢掉
        with self._host({sid: DEACTIVATING}), patch.object(agent, "_wait_sock", return_value=True):
            with self.assertRaises(RuntimeError):
                agent.op_resume(self._body(sid, sid))
        self.assertIs(agent._VMS.get(sid), entry)
        self.assertIn("suspend_pending_stop", entry)
        self.assertIn(sid, agent._TAP_QUARANTINE)
        # suspend 重试:只做停止 / 确认 / 删 tap / 解除隔离,而不是 KeyError
        with patch.object(agent, "_confirm_vmm_stopped", return_value=True), \
                patch.object(agent, "_stop_vmm"), patch.object(agent, "_fc") as fc:
            out = agent.op_suspend({"id": sid, "snapshot_local_path": str(d / "snap")})
        fc.assert_not_called()
        self.assertEqual(agent._VMS[sid]["state"], "suspended")
        self.assertNotIn(sid, agent._TAP_QUARANTINE)
        self.assertIn("snapshot_type", out)


if __name__ == "__main__":
    unittest.main()
