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

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
case "$1" in
  show)
    [[ -z "${FAKE_SHOW_FAIL:-}" ]] || exit 1
    cat "$FAKE_STATE" ;;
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


class ScriptStatusAndStop(unittest.TestCase):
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
            [str(HELPER), "start", "--id", "s1", "--contract", "3"],
            env=self.env, capture_output=True, text=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("does not satisfy requested contract 3", out.stderr)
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
                 "contract": 2, "capabilities": ["strict-stop"]}
PR47_STATUS = {"unit": "sbx-vmm-s1.service", "pid": 0, "active": False,
               "stopped": True, "socket": ""}


class Pr47Helper:
    """按 #47 helper(de7e892)的分派规则模拟它:只认 check/start/stop/status/run-jailer,
    start 遇到未知参数在改动前退出;它的 `stop` 只看 is-active 就删 jail(记为 mutation)。"""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.mutations: list[str] = []

    def __call__(self, executable, args, *, timeout):
        args = list(args)
        self.calls.append(args)
        verb = args[0]
        if verb == "check":
            return dict(PR47_CHECK)
        if verb == "status":
            return dict(PR47_STATUS)
        if verb == "stop":
            self.mutations.append("jail_removed")
            return {"unit": "sbx-vmm-s1.service", "stopped": True}
        if verb == "start":
            known = {"--id", "--socket-name", "--memory-mib", "--uid", "--gid",
                     "--jailer", "--bind-dir", "--bind-alias"}
            for flag in args[1::2]:
                if flag not in known:
                    raise RuntimeError(f"sbx-vmm-runtime: unknown start argument: {flag}")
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
        old = Pr47Helper()
        with patch.object(agent, "_host_control", side_effect=old), \
             patch.object(agent, "VMM_USE_JAILER", True):
            with self.assertRaisesRegex(RuntimeError, "usage"):
                agent._stop_vmm("s1", {"runtime_unit": "sbx-vmm-s1.service"})
            with self.assertRaisesRegex(RuntimeError, "unknown start argument: --contract"):
                agent._launch_vmm("s1", "api.sock", 256)
        self.assertEqual(old.mutations, [])
        self.assertEqual([c[0] for c in old.calls], ["stop-strict", "start"])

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


if __name__ == "__main__":
    unittest.main()
