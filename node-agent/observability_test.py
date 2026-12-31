from __future__ import annotations

import importlib.util
import hashlib
import hmac
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

HERE = pathlib.Path(__file__).resolve().parent
# helper status 的完整停止证明(Continuum combined review Medium 2):只有 stopped=true 不够。
STOPPED_PROOF = {"active": False, "stopped": True, "cgroup_empty": True,
                 "active_state": "inactive", "pid": 0}
sys.path.insert(0, str(HERE))


class TestNodeAgentObservability(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["SBX_BASE"] = cls.tmp.name
        os.environ["NODE_AGENT_AUTH_KEY"] = "k" * 48
        os.environ["FC_BIN"] = os.path.join(cls.tmp.name, "firecracker")
        pathlib.Path(os.environ["FC_BIN"]).touch(mode=0o755)

        spec = importlib.util.spec_from_file_location(
            "node_agent_main", HERE / "main.py"
        )
        cls.main = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(cls.main)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_livez_and_readyz(self):
        code, body = self.main.health_report(require_dependencies=False)
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "ok")

        self.main._HEARTBEAT_LAST_SUCCESS = time.monotonic()
        with patch.object(self.main.os.path, "exists", return_value=True), \
             patch.object(self.main.os.path, "isfile", return_value=True), \
             patch.object(self.main.os, "access", return_value=True), \
             patch.object(self.main, "_local_firecracker_version",
                          return_value="1.16.1"):
            code, body = self.main.health_report(require_dependencies=True)
        self.assertEqual(code, 200)
        self.assertTrue(body["checks"]["heartbeat"])

        self.main._HEARTBEAT_LAST_ITERATION = (
            time.monotonic() - self.main.HEARTBEAT_EVERY_S * 4
        )
        code, body = self.main.health_report(require_dependencies=False)
        self.assertEqual(code, 503)
        self.assertFalse(body["checks"]["heartbeat_loop"])
        self.main._HEARTBEAT_LAST_ITERATION = time.monotonic()

    def test_node_agent_hmac_auth_rejects_replay_and_tampering(self):
        agent_auth = self.main.agent_auth
        key = b"a" * 48
        verifier = agent_auth.Verifier(key)
        body = b'{"id":"sbx-1"}'
        timestamp = str(int(time.time()))
        nonce = "nonce-0123456789abcdef"
        content_hash = hashlib.sha256(body).hexdigest()
        headers = {
            agent_auth.HEADER_TIMESTAMP: timestamp,
            agent_auth.HEADER_NONCE: nonce,
            agent_auth.HEADER_CONTENT_SHA256: content_hash,
            agent_auth.HEADER_SIGNATURE: agent_auth.sign(
                key, timestamp, nonce, "POST", "/vm/destroy", content_hash),
        }
        self.assertEqual(
            verifier.verify_headers(headers, "POST", "/vm/destroy"), content_hash)
        self.assertTrue(agent_auth.body_matches(body, content_hash))
        with self.assertRaises(agent_auth.AuthError):  # nonce 重放
            verifier.verify_headers(headers, "POST", "/vm/destroy")
        tampered = dict(headers, **{agent_auth.HEADER_NONCE: "nonce-fedcba9876543210"})
        with self.assertRaises(agent_auth.AuthError):  # 签名与 nonce 不匹配
            verifier.verify_headers(tampered, "POST", "/vm/destroy")
        self.assertFalse(agent_auth.body_matches(b'{"id":"sbx-2"}', content_hash))

    def test_host_systemd_runtime_is_independent_from_agent_process(self):
        sandbox_id = "sbx-host-runtime"
        sandbox_dir = pathlib.Path(self.tmp.name, sandbox_id)
        sandbox_dir.mkdir()
        calls = []

        def fake_host_control(executable, args, *, timeout):
            if args[0] == "status":   # 启动前的严格停止检查
                return {"stopped": True, "active": False, "active_state": "inactive", "pid": 0, "cgroup_empty": True}
            calls.append((executable, list(args), timeout))
            return {
                "unit": f"sbx-vmm-{sandbox_id}.service",
                "pid": 4321,
                "socket": f"/srv/jailer/firecracker/{sandbox_id}/root/run/api.sock",
                "already_running": False,
            }

        with (
            patch.object(
                self.main, "VMM_LAUNCH_MODE", "host-systemd"
            ),
            patch.object(self.main, "VMM_USE_JAILER", True),
            patch.object(
                self.main, "_host_control", side_effect=fake_host_control
            ),
            patch.object(self.main, "_firecracker_compatible",
                         return_value=True),
        ):
            pid, socket_path, unit = self.main._launch_vmm(
                sandbox_id,
                "api.sock",
                2048,
            )

        self.assertEqual(pid, 4321)
        self.assertEqual(
            unit, f"sbx-vmm-{sandbox_id}.service"
        )
        self.assertIn("/srv/jailer/", socket_path)
        self.assertIn("--memory-mib", calls[0][1])
        self.assertIn("3072", calls[0][1])
        self.assertIn("--jailer", calls[0][1])
        self.assertIn("1", calls[0][1])

    def test_host_runtime_rollout_still_stops_legacy_child_pid(self):
        with (
            patch.object(
                self.main, "VMM_LAUNCH_MODE", "host-systemd"
            ),
            patch.object(self.main.os, "kill") as kill,
            patch.object(self.main, "_host_control") as host_control,
        ):
            self.main._stop_vmm(
                "legacy-child",
                {"pid": 1234, "runtime_unit": ""},
            )
        kill.assert_called_once_with(1234, self.main.signal.SIGTERM)
        host_control.assert_not_called()

    def test_host_runtime_stop_failure_preserves_jail_directory(self):
        fake_bin = pathlib.Path(self.tmp.name, "fake-bin")
        fake_bin.mkdir(exist_ok=True)
        fake_systemctl = fake_bin / "systemctl"
        fake_systemctl.write_text(
            "#!/usr/bin/env bash\n"
            "if [[ \"$1\" == \"is-active\" ]]; then exit 0; fi\n"
            "if [[ \"$1\" == \"stop\" ]]; then exit 1; fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_systemctl.chmod(0o755)
        jailer_base = pathlib.Path(self.tmp.name, "jailer")
        jail_dir = jailer_base / "firecracker" / "stop-failure"
        jail_dir.mkdir(parents=True)
        helper = HERE.parent / "scripts" / "sbx-vmm-runtime"
        env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "JAILER_BASE": str(jailer_base),
            "FC_BIN": "/usr/local/bin/firecracker",
        }

        completed = subprocess.run(
            [str(helper), "stop", "--id", "stop-failure"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("failed to stop systemd unit", completed.stderr)
        self.assertTrue(jail_dir.is_dir())

    def _run_host_runtime_check(self, name: str, version: str):
        fake_bin = pathlib.Path(self.tmp.name, name)
        fake_bin.mkdir(exist_ok=True)
        for command in ("systemd-run", "systemctl", "mount"):
            executable = fake_bin / command
            executable.write_text(
                "#!/usr/bin/env bash\nexit 0\n",
                encoding="utf-8",
            )
            executable.chmod(0o755)
        firecracker = fake_bin / "firecracker"
        firecracker.write_text(
            f"#!/usr/bin/env bash\necho 'Firecracker v{version}'\n",
            encoding="utf-8",
        )
        firecracker.chmod(0o755)
        jailer = fake_bin / "jailer"
        jailer.write_text(
            f"#!/usr/bin/env bash\necho 'Jailer v{version}'\n",
            encoding="utf-8",
        )
        jailer.chmod(0o755)
        helper = HERE.parent / "scripts" / "sbx-vmm-runtime"
        return subprocess.run(
            [str(helper), "check"],
            env={
                **os.environ,
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                "FC_BIN": str(firecracker),
                "JAILER_BIN": str(jailer),
            },
            capture_output=True,
            text=True,
            check=False,
        )

    def test_host_runtime_rejects_unpatched_jailer_version(self):
        completed = self._run_host_runtime_check("old-runtime-bin", "1.13.1")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("below required v1.16.0", completed.stderr)

    def test_host_runtime_rejects_firecracker_without_vsock_override(self):
        # 1.14.x/1.15.x reject /snapshot/load with vsock_override.
        completed = self._run_host_runtime_check("fc115-runtime-bin", "1.15.1")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("below required v1.16.0", completed.stderr)

    def test_host_runtime_check_reports_firecracker_version(self):
        completed = self._run_host_runtime_check("fc116-runtime-bin", "1.16.1")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(
            json.loads(completed.stdout),
            {"ok": True, "firecracker_version": "1.16.1",
             "contract": 3, "capabilities": ["strict-stop", "strict-start"]},
        )
        self.assertTrue(self.main._host_helper_strict_stop(json.loads(completed.stdout)))
        self.assertTrue(self.main._host_helper_strict_start(json.loads(completed.stdout)))

    def test_readiness_requires_firecracker_with_vsock_override(self):
        self.main._HEARTBEAT_LAST_SUCCESS = time.monotonic()
        self.main._HEARTBEAT_LAST_ITERATION = time.monotonic()
        for version, expected in (("1.15.1", 503), ("", 503), ("1.16.0", 200)):
            with patch.object(self.main.os.path, "exists", return_value=True), \
                 patch.object(self.main.os.path, "isfile", return_value=True), \
                 patch.object(self.main.os, "access", return_value=True), \
                 patch.object(self.main, "_local_firecracker_version",
                              return_value=version):
                code, body = self.main.health_report(require_dependencies=True)
            self.assertEqual(code, expected, (version, body))

    def test_restart_recovers_host_runtime_socket_without_old_symlink(self):
        sandbox_id = "sbx-host-recover"
        sandbox_dir = pathlib.Path(self.tmp.name, sandbox_id)
        sandbox_dir.mkdir()
        runtime_socket = pathlib.Path(
            self.tmp.name,
            "jailer",
            sandbox_id,
            "root",
            "run",
            "api.sock",
        )
        runtime_socket.parent.mkdir(parents=True)
        runtime_socket.touch()
        unit = f"sbx-vmm-{sandbox_id}.service"
        self.main._persist_runtime_metadata(sandbox_id, {
            "state": "running",
            "tap": "fctap23",
            "tap_idx": 23,
            "ip": "172.18.23.2",
            "runtime_unit": unit,
            "owned_dirs": [str(sandbox_dir)],
        })

        try:
            with (
                patch.object(
                    self.main,
                    "_runtime_status",
                    return_value={
                        "active": True,
                        "pid": 4321,
                        "unit": unit,
                        "socket": str(runtime_socket),
                    },
                ),
                patch.object(self.main, "_wait_sock", return_value=True),
                patch.object(
                    self.main,
                    "_fc",
                    return_value={"state": "Running"},
                ),
                patch.object(
                    self.main.os,
                    "listdir",
                    return_value=[sandbox_id],
                ),
            ):
                recovered = self.main._recover_vms()

            self.assertEqual(recovered, 1)
            self.assertEqual(
                self.main._VMS[sandbox_id]["runtime_unit"],
                unit,
            )
            self.assertEqual(
                self.main._VMS[sandbox_id]["sock"],
                str(runtime_socket),
            )
            self.assertEqual(
                self.main._VMS[sandbox_id]["tap"],
                "fctap23",
            )
            self.assertEqual(
                self.main._VMS[sandbox_id]["tap_idx"],
                23,
            )
            self.assertEqual(
                self.main._VMS[sandbox_id]["ip"],
                "172.18.23.2",
            )
            self.assertTrue((sandbox_dir / "api.sock").is_symlink())
        finally:
            self.main._VMS.pop(sandbox_id, None)

    def test_metrics_and_routes_do_not_expose_sandbox_ids(self):
        self.main._VMS["private-id"] = {"state": "running"}
        self.main._refresh_metrics()
        payload, _ = self.main.metrics_payload()
        metrics = payload.decode()
        self.assertIn("fcnode_scratch_free_bytes", metrics)
        self.assertIn('fcnode_scratch_bytes{kind="total"', metrics)
        self.assertNotIn("private-id", metrics)

        from observability import normalize_route
        self.assertEqual(normalize_route("/vm/private-id"), "/vm/{id}")
        self.assertEqual(
            normalize_route("/proxy/private-id/8080/private/path?token=secret"),
            "/proxy/{id}/{port}/{path}",
        )

    def test_snapshot_integrity_manifest_detects_corruption(self):
        snap_dir = pathlib.Path(self.tmp.name) / "snapshot-test"
        snap_dir.mkdir()
        (snap_dir / "vm.snapshot").write_bytes(b"snapshot-metadata")
        (snap_dir / "vm.mem").write_bytes(b"memory-state")

        manifest = self.main._write_snapshot_manifest(str(snap_dir))
        self.assertEqual(manifest["algorithm"], "sha256")
        self.main._record_snapshot_verification(str(snap_dir))

        (snap_dir / "vm.mem").write_bytes(b"memory-broken")
        with self.assertRaises(self.main.SnapshotIntegrityError):
            self.main._record_snapshot_verification(str(snap_dir))

        payload, _ = self.main.metrics_payload()
        metrics = payload.decode()
        self.assertIn('fc_snapshot_verify_total{result="success"}', metrics)
        self.assertIn('fc_snapshot_verify_total{result="error"}', metrics)
        self.assertIn('fc_snapshot_errors_total{phase="verify"}', metrics)

    def test_snapshot_alert_series_have_zero_baselines(self):
        payload, _ = self.main.metrics_payload()
        metrics = payload.decode()

        self.assertIn('fc_snapshot_verify_total{result="error"} 0.0', metrics)
        self.assertIn('fc_snapshot_errors_total{phase="upload"} 0.0', metrics)
        self.assertIn('fc_snapshot_errors_total{phase="download"} 0.0', metrics)
        self.assertIn('fc_snapshot_errors_total{phase="verify"} 0.0', metrics)
        self.assertIn(
            'fc_snapshot_legacy_migrations_total{result="error"} 0.0', metrics
        )

    def test_legacy_snapshot_gets_manifest_before_restore(self):
        snap_dir = pathlib.Path(self.tmp.name) / "legacy-snapshot"
        snap_dir.mkdir()
        (snap_dir / "vm.snapshot").write_bytes(b"snapshot-metadata")
        (snap_dir / "vm.mem").write_bytes(b"memory-state")

        manifest = self.main._record_snapshot_verification(str(snap_dir))

        self.assertTrue((snap_dir / "integrity.json").is_file())
        self.assertIn("vm.snapshot", manifest["files"])
        metrics, _ = self.main.metrics_payload()
        self.assertIn(
            'fc_snapshot_legacy_migrations_total{result="success"}',
            metrics.decode(),
        )

    def test_base_snapshot_hash_is_cached_and_invalidated(self):
        snap_dir = pathlib.Path(self.tmp.name) / "cached-snapshot"
        snap_dir.mkdir()
        (snap_dir / "vm.snapshot").write_bytes(b"snapshot-metadata")
        (snap_dir / "vm.mem").write_bytes(b"memory-state")
        base = snap_dir / "vm.mem.base"
        base.write_bytes(b"base-memory")

        with patch.object(
            self.main, "_sha256_file", wraps=self.main._sha256_file
        ) as sha256:
            self.main._write_snapshot_manifest(str(snap_dir))
            self.main._write_snapshot_manifest(str(snap_dir))
            base_calls = [
                call for call in sha256.call_args_list
                if call.args[0] == str(base)
            ]
            self.assertEqual(len(base_calls), 1)

            base.write_bytes(b"changed-base-memory")
            self.main._write_snapshot_manifest(str(snap_dir))
            base_calls = [
                call for call in sha256.call_args_list
                if call.args[0] == str(base)
            ]
            self.assertEqual(len(base_calls), 2)

    def test_destroy_clears_base_snapshot_hash_cache(self):
        sandbox_dir = pathlib.Path(self.tmp.name) / "destroy-cache"
        base = sandbox_dir / "snap" / "vm.mem.base"
        self.main._BASE_HASH_CACHE[str(base)] = (
            (1, 2, 3, 4, 5), "cached-digest"
        )

        self.main._clear_base_hash_cache(str(sandbox_dir))

        self.assertNotIn(str(base), self.main._BASE_HASH_CACHE)

    def test_create_is_idempotent_for_existing_running_vm(self):
        self.main._VMS["already-running"] = {
            "state": "running",
            "ip": "172.18.9.2",
        }
        try:
            with patch.object(self.main.subprocess, "run") as run:
                result = self.main.op_create({
                    "id": "already-running",
                    "tap_idx": 9,
                    "cpu": 2,
                    "mem_mib": 512,
                })
            self.assertTrue(result["already_exists"])
            self.assertEqual(result["ip"], "172.18.9.2")
            run.assert_not_called()
        finally:
            self.main._VMS.pop("already-running", None)

    def test_resume_is_idempotent_for_existing_running_vm(self):
        self.main._VMS["already-resumed"] = {
            "state": "running",
            "ip": "172.18.10.2",
        }
        try:
            with patch.object(
                self.main, "_record_snapshot_verification"
            ) as verify:
                result = self.main.op_resume({
                    "id": "already-resumed",
                    # 路径须通过服务端校验({SBX_BASE}/{id}/...),但目录并不存在:
                    # 幂等返回时不得读取它们
                    "snapshot_local_path": os.path.join(
                        self.main.SBX_BASE, "already-resumed", "snap"),
                    "rootfs_path": os.path.join(
                        self.main.SBX_BASE, "already-resumed", "rootfs.ext4"),
                    "tap_idx": 10,
                })
            verify.assert_not_called()
            self.assertTrue(result["already_exists"])
            self.assertEqual(result["ip"], "172.18.10.2")
            self.assertEqual(result["restore_mode"], "existing")
        finally:
            self.main._VMS.pop("already-resumed", None)

    def test_resume_accepts_existing_suspended_vm(self):
        self.main._VMS["normally-suspended"] = {
            "state": "suspended",
            "pid": None,
            "ip": "172.18.11.2",
        }
        try:
            self.assertIsNone(
                self.main._existing_resume_result("normally-suspended")
            )
        finally:
            self.main._VMS.pop("normally-suspended", None)

    def test_resume_rejects_other_existing_states(self):
        self.main._VMS["still-paused"] = {
            "state": "paused",
            "pid": 123,
        }
        try:
            with self.assertRaisesRegex(
                RuntimeError, "already exists in state paused"
            ):
                self.main._existing_resume_result("still-paused")
        finally:
            self.main._VMS.pop("still-paused", None)

    def test_warm_resume_transfers_source_ownership_and_destroy_cleans_it(self):
        source_dir = pathlib.Path(self.tmp.name) / "warm-source"
        real_dir = pathlib.Path(self.tmp.name) / "real-sandbox"
        (source_dir / "snap").mkdir(parents=True)
        real_dir.mkdir()
        self.main._VMS["warm-source"] = {
            "state": "suspended",
            "pid": None,
            "dir": str(source_dir),
        }

        self.main._register_resumed_vm(
            "real-sandbox",
            {
                "state": "running",
                "pid": None,
                "tap": "",
                "dir": str(real_dir),
            },
            str(source_dir / "snap"),
        )

        self.assertNotIn("warm-source", self.main._VMS)
        self.assertEqual(
            set(self.main._VMS["real-sandbox"]["owned_dirs"]),
            {str(source_dir), str(real_dir)},
        )

        # A subsequent normal suspend/resume uses real-sandbox/snap. It must
        # preserve ownership of the original warm source for final cleanup.
        (real_dir / "snap").mkdir()
        self.main._VMS["real-sandbox"]["state"] = "suspended"
        self.main._register_resumed_vm(
            "real-sandbox",
            {
                "state": "running",
                "pid": None,
                "tap": "",
                "dir": str(real_dir),
            },
            str(real_dir / "snap"),
        )
        self.assertEqual(
            set(self.main._VMS["real-sandbox"]["owned_dirs"]),
            {str(source_dir), str(real_dir)},
        )

        with patch.object(self.main, "_teardown_tap"):
            self.main.op_destroy({"id": "real-sandbox"})
        self.assertFalse(source_dir.exists())
        self.assertFalse(real_dir.exists())

    def test_resume_ignores_vsock_paths_embedded_in_snapshot(self):
        # Continuum #3 (CWE-73): a hostile snapshot that embeds another
        # sandbox's {SBX_BASE}/<id>/v.sock must not make resume unlink,
        # bind-mount or symlink that sandbox's directory.
        base = pathlib.Path(self.tmp.name)
        victim_dir = base / "aaaa0001"
        attacker_dir = base / "bbbb0002"
        (attacker_dir / "snap").mkdir(parents=True)
        victim_dir.mkdir()
        victim_sock = victim_dir / "v.sock"
        victim_sock.write_text("victim")
        (attacker_dir / "rootfs.ext4").write_text("")
        (attacker_dir / "snap" / "vm.snapshot").write_bytes(
            b"\x00junk" + f"{victim_sock}".encode() + b"\x00"
        )
        (attacker_dir / "snap" / "vm.mem").write_bytes(b"\x00" * 16)
        stale_link = attacker_dir / "v.sock"
        os.symlink(str(victim_sock), str(stale_link))
        launch_calls: list[dict] = []
        fc_calls: list[tuple] = []

        def fake_launch(sid, sock_name, mem_mib, **kwargs):
            launch_calls.append(kwargs)
            return 1234, str(attacker_dir / sock_name), ""

        def fake_fc(sock, method, path, body=None, **kwargs):
            fc_calls.append((method, path, body))
            return {}

        try:
            with patch.object(self.main, "_record_snapshot_verification"), \
                 patch.object(self.main, "_kernel_tap_addrs", return_value=[]), \
                 patch.object(self.main, "_reserve_vcpus"), \
                 patch.object(self.main, "_launch_vmm", side_effect=fake_launch), \
                 patch.object(self.main, "_wait_sock", return_value=True), \
                 patch.object(self.main, "_prepin_vmm"), \
                 patch.object(self.main, "_setup_tap",
                              return_value=("fctap77", "h", "172.18.77.2")), \
                 patch.object(self.main, "_fc", side_effect=fake_fc), \
                 patch.object(self.main, "_pin_vcpu_threads", return_value=[]):
                self.main.op_resume({
                    "id": "bbbb0002",
                    "snapshot_local_path": str(attacker_dir / "snap"),
                    "rootfs_path": str(attacker_dir / "rootfs.ext4"),
                    "tap_idx": 77,
                    "cpu": 1,
                })

            self.assertEqual(victim_sock.read_text(), "victim")
            self.assertFalse(stale_link.is_symlink())
            bind_dirs = launch_calls[0]["bind_dirs"]
            self.assertNotIn(str(victim_dir), bind_dirs)
            loads = [b for m, p, b in fc_calls if p == "/snapshot/load"]
            self.assertEqual(
                loads[0]["vsock_override"],
                {"uds_path": f"{attacker_dir}/v.sock"},
            )
            self.assertEqual(
                self.main._VMS["bbbb0002"]["owned_dirs"], [str(attacker_dir)]
            )
        finally:
            self.main._VMS.pop("bbbb0002", None)

    def test_recovered_owned_dirs_ignores_vsock_symlink(self):
        base = pathlib.Path(self.tmp.name)
        victim_dir = base / "cccc0003"
        sandbox_dir = base / "dddd0004"
        warm_dir = base / "warm-dddd"
        for path in (victim_dir, sandbox_dir, warm_dir):
            path.mkdir()
        os.symlink(str(victim_dir / "v.sock"), str(sandbox_dir / "v.sock"))
        # Legacy v1 extras are unprovable: quarantined, never trusted.
        (sandbox_dir / "runtime.json").write_text(
            '{"version": 1, "owned_dirs": ["%s", "%s", "%s"]}'
            % (sandbox_dir, warm_dir, victim_dir)
        )
        try:
            self.assertEqual(
                self.main._recovered_owned_dirs(str(sandbox_dir)),
                [str(sandbox_dir)],
            )
        finally:
            self.main._remove_ownership("dddd0004")

    def test_resume_after_restart_keeps_ledger_ownership(self):
        # Suspended warm-claimed sandbox, node-agent restarted (_VMS empty):
        # the next resume keeps the warm source recorded in the ledger.
        base = pathlib.Path(self.tmp.name)
        sandbox_dir = base / "eeee0005"
        warm_dir = base / "warm-eeee"
        (sandbox_dir / "snap").mkdir(parents=True)
        warm_dir.mkdir()
        self.main._write_ownership("eeee0005", [str(sandbox_dir), str(warm_dir)])
        try:
            self.main._register_resumed_vm(
                "eeee0005",
                {"state": "running", "pid": None, "tap": "",
                 "dir": str(sandbox_dir)},
                str(sandbox_dir / "snap"),
            )
            self.assertEqual(
                self.main._read_ownership("eeee0005")["owned_dirs"],
                sorted([str(sandbox_dir), str(warm_dir)]),
            )
        finally:
            self.main._VMS.pop("eeee0005", None)
            self.main._remove_ownership("eeee0005")

    def _legacy_runtime_json(self, sandbox_dir, owned_dirs):
        (sandbox_dir / "runtime.json").write_text(json.dumps(
            {"version": 1, "owned_dirs": [str(p) for p in owned_dirs]}))

    def test_contaminated_v1_ownership_is_quarantined(self):
        # Pre-fix releases could persist a victim directory (taken from the
        # snapshot-derived v.sock symlink) into a v1 runtime.json. Even a
        # plausible, idle warm-* entry is unprovable after restart, so every
        # legacy extra is quarantined (leak rather than trust).
        base = pathlib.Path(self.tmp.name)
        attacker = base / "f0000001"
        victim = base / "f0000002"
        warm = base / "warm-f0000003"
        for path in (attacker, victim, warm):
            path.mkdir()
        (victim / "data").write_text("victim")
        (warm / "data").write_text("pool slot")
        self._legacy_runtime_json(attacker, [attacker, victim, warm])
        try:
            self.assertEqual(self.main._node_owned_dirs("f0000001"),
                             [str(attacker)])
            # Pinned in the root-owned ledger; later runtime.json edits
            # (VMM-writable directory) are ignored.
            self._legacy_runtime_json(attacker, [attacker, victim, warm])
            self.assertEqual(self.main._node_owned_dirs("f0000001"),
                             [str(attacker)])
            with patch.object(self.main, "_live_runtime_socket",
                              return_value=None):
                self.main.op_destroy({"id": "f0000001"})
            self.assertEqual((victim / "data").read_text(), "victim")
            self.assertEqual((warm / "data").read_text(), "pool slot")
            self.assertFalse(attacker.exists())
        finally:
            self.main._remove_ownership("f0000001")

    def test_tampered_ownership_ledger_is_rejected(self):
        base = pathlib.Path(self.tmp.name)
        sandbox = base / "f2000001"
        victim = base / "f2000002"
        sandbox.mkdir()
        victim.mkdir()
        self.main._write_ownership("f2000001", [str(sandbox)])
        path = pathlib.Path(self.main._ownership_path("f2000001"))
        try:
            self.assertEqual(self.main._read_ownership("f2000001")["owned_dirs"],
                             [str(sandbox)])
            path.write_text(json.dumps({"version": 2,
                                        "owned_dirs": [str(victim)]}))
            self.assertIsNone(self.main._read_ownership("f2000001"))
            path.write_text(json.dumps({"version": 2, "extra": 1,
                                        "owned_dirs": [str(sandbox)]}))
            self.assertIsNone(self.main._read_ownership("f2000001"))
            self.main._write_ownership("f2000001", [str(sandbox)])
            path.chmod(0o666)
            self.assertIsNone(self.main._read_ownership("f2000001"))
        finally:
            self.main._remove_ownership("f2000001")

    def test_exec_refuses_any_legacy_vsock_link(self):
        base = pathlib.Path(self.tmp.name)
        sandbox = base / "f3000001"
        warm = base / "warm-f3000003"
        for path in (sandbox, warm):
            path.mkdir()
        (warm / "v.sock").write_text("")
        link = sandbox / "v.sock"
        # Even a link into a ledger-owned warm source is refused: no trusted
        # record proves the link target, and new resumes never create links.
        os.symlink(str(warm / "v.sock"), str(link))
        self.main._write_ownership("f3000001", [str(sandbox), str(warm)])
        self.main._VMS["f3000001"] = {"state": "running", "dir": str(sandbox),
                                      "ip": ""}
        try:
            with patch.object(self.main, "_vsock_exec") as vsock_exec:
                with self.assertRaisesRegex(RuntimeError, "exec failed"):
                    self.main.op_exec({"id": "f3000001", "cmd": "id"})
            vsock_exec.assert_not_called()
        finally:
            self.main._VMS.pop("f3000001", None)
            self.main._remove_ownership("f3000001")

    def test_recovery_entry_point_quarantines_legacy_state_without_deadlock(self):
        # Live, unledgered VM with an extra v1 path and a legacy v.sock link:
        # _recover_vms must finish (no re-entrant _LOCK) and quarantine the
        # extra directory. The link is left in place (recovery has no stop
        # proof; exec refuses symlinks, resume clears it after the proof).
        base = pathlib.Path(self.tmp.name)
        sandbox = base / "f5000001"
        victim = base / "f5000002"
        sandbox.mkdir()
        victim.mkdir()
        (sandbox / "api.sock").write_text("")
        os.symlink(str(victim / "v.sock"), str(sandbox / "v.sock"))
        self._legacy_runtime_json(sandbox, [sandbox, victim])
        result: dict = {}

        def fake_wait(sock, timeout=0):
            return str(sock).startswith(str(sandbox))

        def run():
            with patch.object(self.main, "_wait_sock", side_effect=fake_wait), \
                 patch.object(self.main, "_runtime_status", return_value={}), \
                 patch.object(self.main, "_adopt_pinning"), \
                 patch.object(self.main, "_legacy_vmm_pid", return_value=0):
                result["n"] = self.main._recover_vms()

        try:
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            worker.join(10)
            self.assertFalse(worker.is_alive(), "_recover_vms deadlocked")
            self.assertGreaterEqual(result.get("n", 0), 1)
            self.assertTrue(os.path.islink(sandbox / "v.sock"))
            self.assertIsNone(self.main._exec_vsock_path("f5000001", str(sandbox)))
            self.assertEqual(self.main._VMS["f5000001"]["owned_dirs"],
                             [str(sandbox)])
        finally:
            self.main._VMS.pop("f5000001", None)
            self.main._remove_ownership("f5000001")

    def _fake_resume(self, sid, snap_owner_dir, fc_calls):
        def fake_launch(launch_sid, sock_name, mem_mib, **kwargs):
            return 4321, str(snap_owner_dir / sock_name), ""

        def fake_fc(sock, method, path, body=None, **kwargs):
            fc_calls.append((method, path, body))
            return {}

        with patch.object(self.main, "_record_snapshot_verification"), \
             patch.object(self.main, "_kernel_tap_addrs", return_value=[]), \
             patch.object(self.main, "_reserve_vcpus"), \
             patch.object(self.main, "_launch_vmm", side_effect=fake_launch), \
             patch.object(self.main, "_wait_sock", return_value=True), \
             patch.object(self.main, "_prepin_vmm"), \
             patch.object(self.main, "_setup_tap",
                          return_value=("fctap78", "h", "172.18.78.2")), \
             patch.object(self.main, "_fc", side_effect=fake_fc), \
             patch.object(self.main, "_pin_vcpu_threads", return_value=[]):
            self.main.op_resume({
                "id": sid,
                "snapshot_local_path": str(snap_owner_dir / "snap"),
                "rootfs_path": str(snap_owner_dir / "rootfs.ext4"),
                "tap_idx": 78,
                "cpu": 1,
            })
        return [b for m, p, b in fc_calls if p == "/snapshot/load"][0]

    def test_resume_always_sends_vsock_override(self):
        base = pathlib.Path(self.tmp.name)
        warm = base / "warm-f4000001"
        real = base / "f4000002"
        (warm / "snap").mkdir(parents=True)
        real.mkdir()
        (warm / "rootfs.ext4").write_text("")
        (warm / "snap" / "vm.snapshot").write_bytes(b"\x00")
        (warm / "snap" / "vm.mem").write_bytes(b"\x00" * 16)
        self.main._write_ownership("warm-f4000001")
        self.main._VMS["warm-f4000001"] = {"state": "suspended", "pid": None}
        try:
            load = self._fake_resume("f4000002", warm, [])
            self.assertEqual(load["vsock_override"],
                             {"uds_path": f"{real}/v.sock"})
            self.assertIsNone(self.main._read_ownership("warm-f4000001"))
            self.assertEqual(self.main._read_ownership("f4000002")["owned_dirs"],
                             sorted([str(real), str(warm)]))
        finally:
            self.main._VMS.pop("f4000002", None)
            self.main._VMS.pop("warm-f4000001", None)
            self.main._remove_ownership("f4000002")

    def test_cold_create_fails_when_vsock_cannot_be_configured(self):
        sandbox = pathlib.Path(self.tmp.name) / "f6000001"
        sandbox.mkdir()
        stopped = []

        def fake_fc(sock, method, path, body=None, **kwargs):
            if path == "/vsock":
                raise RuntimeError("vsock unavailable")
            return {}

        with patch.object(self.main, "_launch_vmm",
                          return_value=(99, str(sandbox / "api.sock"), "")), \
             patch.object(self.main, "_wait_sock", return_value=True), \
             patch.object(self.main, "_prepin_vmm"), \
             patch.object(self.main, "_clear_stale_vsock_socket"), \
             patch.object(self.main, "_fc", side_effect=fake_fc), \
             patch.object(self.main, "_stop_vmm",
                          side_effect=lambda sid, vm: stopped.append(sid)):
            with self.assertRaisesRegex(RuntimeError, "vsock unavailable"):
                self.main._start_fc("f6000001", str(sandbox / "rootfs.ext4"),
                                    "fctap79", 1, 256, "", {})
        self.assertEqual(stopped, ["f6000001"])

    def test_same_id_create_retry_clears_stale_vsock_socket(self):
        # First attempt: VMM bound v.sock then died / create failed after
        # PUT /vsock. The retry must clear the leftover before PUT /vsock.
        sandbox = pathlib.Path(self.tmp.name) / "f8000001"
        sandbox.mkdir()
        stale = sandbox / "v.sock"
        stale.write_text("stale-socket")
        seen = []

        def fake_fc(sock, method, path, body=None, **kwargs):
            if path == "/vsock":
                seen.append(stale.exists())
                if stale.exists():
                    raise RuntimeError("EADDRINUSE")
                stale.write_text("bound")
            return {}

        with patch.object(self.main, "VMM_LAUNCH_MODE", "host-systemd"), \
             patch.object(self.main, "_runtime_status",
                          return_value=dict(STOPPED_PROOF)), \
             patch.object(self.main, "_launch_vmm",
                          return_value=(99, str(sandbox / "api.sock"), "u")), \
             patch.object(self.main, "_wait_sock", return_value=True), \
             patch.object(self.main, "_prepin_vmm"), \
             patch.object(self.main, "_pin_vcpu_threads"), \
             patch.object(self.main, "_fc", side_effect=fake_fc):
            self.main._start_fc("f8000001", str(sandbox / "rootfs.ext4"),
                                "fctap80", 1, 256, "", {})
        self.assertEqual(seen, [False])

    def test_stale_vsock_clear_requires_confirmed_stopped_runtime(self):
        sandbox = pathlib.Path(self.tmp.name) / "f8000002"
        sandbox.mkdir()
        stale = sandbox / "v.sock"
        stale.write_text("live")
        other = sandbox / "api.sock"
        other.write_text("keep")
        with patch.object(self.main, "VMM_LAUNCH_MODE", "host-systemd"):
            # active runtime, unavailable status, missing key: all refuse.
            for status in ({"active": True, "stopped": False},
                       {"active": False, "stopped": False}, {}):
                with patch.object(self.main, "_runtime_status",
                                  return_value=status):
                    with self.assertRaisesRegex(RuntimeError, "not confirmed"):
                        self.main._clear_stale_vsock_socket("f8000002")
                self.assertTrue(stale.exists())
            with patch.object(self.main, "_runtime_status",
                              side_effect=RuntimeError("host unavailable")):
                with self.assertRaises(RuntimeError):
                    self.main._clear_stale_vsock_socket("f8000002")
            self.assertTrue(stale.exists())
            # tracked VM: refuse.
            self.main._VMS["f8000002"] = {"state": "running"}
            try:
                with patch.object(self.main, "_runtime_status",
                                  return_value=dict(STOPPED_PROOF)):
                    with self.assertRaisesRegex(RuntimeError, "tracked"):
                        self.main._clear_stale_vsock_socket("f8000002")
            finally:
                self.main._VMS.pop("f8000002", None)
            self.assertTrue(stale.exists())
            # explicit stopped: only v.sock is removed.
            with patch.object(self.main, "_runtime_status",
                              return_value=dict(STOPPED_PROOF)):
                self.main._clear_stale_vsock_socket("f8000002")
        self.assertFalse(stale.exists())
        self.assertTrue(other.exists())

    def _helper_status(self, name: str, systemctl_body: str) -> dict:
        fake_bin = pathlib.Path(self.tmp.name, name)
        fake_bin.mkdir(exist_ok=True)
        systemctl = fake_bin / "systemctl"
        systemctl.write_text("#!/usr/bin/env bash\n" + systemctl_body,
                             encoding="utf-8")
        systemctl.chmod(0o755)
        completed = subprocess.run(
            [str(HERE.parent / "scripts" / "sbx-vmm-runtime"),
             "status", "--id", "f9000001"],
            env={**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                 "SBX_BASE": self.tmp.name,
                 # cgroup v2 根(helper 的 stopped 还要求 unit 的 cgroup 为空;这里 cgroup 目录不存在 = 空)
                 "CGROUP_ROOT": self._fake_cgroup_root()},
            capture_output=True, text=True, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def _fake_cgroup_root(self) -> str:
        root = pathlib.Path(self.tmp.name, "cgroup-root")
        root.mkdir(exist_ok=True)
        (root / "cgroup.controllers").write_text("cpu memory pids\n")
        return str(root)

    def test_helper_stopped_field_contract(self):
        def show(active_state, pid):
            return (
                'case "$1" in\n'
                '  is-active) exit 3;;\n'
                '  show) if [[ "$*" == *--value* ]]; then echo %s; '
                'else printf "ActiveState=%s\\nMainPID=%s\\n"; fi;;\n'
                'esac\n' % (pid, active_state, pid))
        cases = {
            "inactive-ok": (show("inactive", 0), True),
            "failed-ok": (show("failed", 0), True),
            # deactivating: is-active fails (active=false) but MainPID is live.
            "deactivating": (show("deactivating", 4242), False),
            "inactive-with-pid": (show("inactive", 4242), False),
            # systemd bus failure: every systemctl call errors.
            "query-error": ("exit 1\n", False),
        }
        for name, (body, expected) in cases.items():
            with self.subTest(name):
                status = self._helper_status(f"helper-{name}", body)
                self.assertIs(status["active"], False)
                self.assertIs(status["stopped"], expected)

    def test_stale_vsock_clear_with_real_helper_status(self):
        # Feed the real helper's JSON (via simulated systemctl) into the guard.
        sandbox = pathlib.Path(self.tmp.name) / "f9000001"
        sandbox.mkdir(exist_ok=True)
        stale = sandbox / "v.sock"
        for name, body, removed in (
            ("deact", 'case "$1" in is-active) exit 3;; show) if [[ "$*" == *--value* ]]; '
             'then echo 4242; else printf "ActiveState=deactivating\\nMainPID=4242\\n"; fi;; esac\n', False),
            ("bus-error", "exit 1\n", False),
            ("stopped", 'case "$1" in is-active) exit 3;; show) if [[ "$*" == *--value* ]]; '
             'then echo 0; else printf "ActiveState=inactive\\nMainPID=0\\n"; fi;; esac\n', True),
        ):
            stale.write_text("x")
            status = self._helper_status(f"guard-{name}", body)
            with patch.object(self.main, "VMM_LAUNCH_MODE", "host-systemd"), \
                 patch.object(self.main, "_runtime_status", return_value=status):
                try:
                    self.main._clear_stale_vsock_socket("f9000001")
                except RuntimeError:
                    pass
            self.assertEqual(not stale.exists(), removed, name)
            stale.unlink(missing_ok=True)

    def test_subprocess_mode_checks_both_sockets_and_unreadable_proc(self):
        sandbox = pathlib.Path(self.tmp.name) / "f9000002"
        sandbox.mkdir()
        stale = sandbox / "v.sock"
        stale.write_text("x")
        resume_sock = f"{sandbox}/api-resume.sock"

        class Entry:
            name = "777"

        class Entries:
            def __enter__(self):
                return self

            def __iter__(self):
                return iter([Entry()])

            def __exit__(self, *args):
                return False

        cmdline = f"firecracker\0--api-sock\0{resume_sock}\0".encode()
        # 严格模式只在 Linux 上把"进程表不可读"当作未确认;本机测试(macOS)模拟成 Linux。
        with patch.object(self.main, "VMM_LAUNCH_MODE", "subprocess"), \
             patch.object(self.main.sys, "platform", "linux"), \
             patch.object(self.main.os, "access", return_value=True):
            with patch.object(self.main.os, "scandir", return_value=Entries()), \
                 patch.object(self.main, "_read_proc_cmdline",
                              return_value=cmdline):
                with self.assertRaisesRegex(RuntimeError, "not confirmed stopped"):
                    self.main._clear_stale_vsock_socket("f9000002")
            self.assertTrue(stale.exists())
            with patch.object(self.main.os, "scandir",
                              side_effect=PermissionError("no /proc")):
                with self.assertRaisesRegex(RuntimeError, "not confirmed stopped"):
                    self.main._clear_stale_vsock_socket("f9000002")
            self.assertTrue(stale.exists())
            # One PID whose cmdline cannot be read: liveness unknown, keep v.sock.
            with patch.object(self.main.os, "scandir", return_value=Entries()), \
                 patch.object(self.main, "_read_proc_cmdline",
                              side_effect=PermissionError("denied")):
                with self.assertRaisesRegex(RuntimeError, "not confirmed stopped"):
                    self.main._clear_stale_vsock_socket("f9000002")
            self.assertTrue(stale.exists())
            # A PID that vanished mid-scan is skipped.
            with patch.object(self.main.os, "scandir", return_value=Entries()), \
                 patch.object(self.main, "_read_proc_cmdline",
                              side_effect=FileNotFoundError()):
                self.main._clear_stale_vsock_socket("f9000002")
            self.assertFalse(stale.exists())
            stale.write_text("x")
            with patch.object(self.main.os, "scandir", return_value=Entries()), \
                 patch.object(self.main, "_read_proc_cmdline",
                              return_value=b"other\0"):
                self.main._clear_stale_vsock_socket("f9000002")
        self.assertFalse(stale.exists())

    def test_stale_vsock_clear_serializes_with_id_lifecycle(self):
        sandbox = pathlib.Path(self.tmp.name) / "f8000003"
        sandbox.mkdir()
        (sandbox / "v.sock").write_text("x")
        entered = threading.Event()
        finished = threading.Event()

        def worker():
            entered.set()
            with patch.object(self.main, "_runtime_status",
                              return_value=dict(STOPPED_PROOF)):
                self.main._clear_stale_vsock_socket("f8000003")
            finished.set()

        with patch.object(self.main, "VMM_LAUNCH_MODE", "host-systemd"):
            with self.main._vm_operation_lock("f8000003"), \
                 self.main._vm_lifecycle("f8000003"):
                thread = threading.Thread(target=worker, daemon=True)
                thread.start()
                entered.wait(5)
                time.sleep(0.3)
                self.assertFalse(finished.is_set())
                self.assertTrue((sandbox / "v.sock").exists())
            thread.join(5)
        self.assertTrue(finished.is_set())
        self.assertFalse((sandbox / "v.sock").exists())

    def test_incompatible_firecracker_blocks_launch(self):
        self.main._FC_COMPAT_CACHE["ok_until"] = 0.0
        try:
            with patch.object(self.main, "_firecracker_version",
                              return_value="1.15.1"):
                with self.assertRaisesRegex(RuntimeError, "older than v1.16.0"):
                    self.main._launch_vmm("f7000001", "api.sock", 256)
                self.assertFalse(self.main._firecracker_compatible())
            with patch.object(self.main, "_firecracker_version",
                              return_value="1.16.1"):
                self.assertTrue(self.main._firecracker_compatible())
        finally:
            self.main._FC_COMPAT_CACHE["ok_until"] = 0.0

    def test_destroy_still_works_on_incompatible_host(self):
        sandbox = pathlib.Path(self.tmp.name) / "f7000002"
        sandbox.mkdir()
        self.main._FC_COMPAT_CACHE["ok_until"] = 0.0
        with patch.object(self.main, "_firecracker_version",
                          return_value="1.15.1"), \
             patch.object(self.main, "_live_runtime_socket", return_value=None):
            self.assertTrue(self.main.op_destroy({"id": "f7000002"})["deleted"])
        self.assertFalse(sandbox.exists())

    def test_heartbeat_publishes_incompatible_node_as_draining(self):
        captured = []

        def fake_run(args, **kwargs):
            captured.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        self.main._FC_COMPAT_CACHE["ok_until"] = 0.0
        with patch.object(self.main, "_firecracker_version",
                          return_value=""), \
             patch.object(self.main, "_node_recovery_identity",
                          return_value=("spot", "g", True)), \
             patch.object(self.main, "_state_volume_id", return_value=""), \
             patch.object(self.main, "_advertise_ip", return_value="10.0.0.1"), \
             patch.object(self.main, "_free_mem_mib", return_value=1), \
             patch.object(self.main, "_detect_pool", return_value="spot"), \
             patch.object(self.main, "_instance_id", return_value="i-1"), \
             patch.object(self.main, "_availability_zone", return_value="az"), \
             patch.object(self.main.subprocess, "run", side_effect=fake_run):
            self.main._heartbeat_once()
        argv = captured[-1]
        values = json.loads(argv[argv.index("--expression-attribute-values") + 1])
        self.assertEqual(values[":draining"], {"BOOL": True})

    def test_warm_resume_rejects_active_snapshot_source(self):
        source_dir = pathlib.Path(self.tmp.name) / "warm-active"
        (source_dir / "snap").mkdir(parents=True)
        self.main._VMS["warm-active"] = {
            "state": "running",
            "pid": 123,
        }
        try:
            with self.assertRaisesRegex(
                RuntimeError, "snapshot source warm-active is still running"
            ):
                self.main._reserve_tap("real-active", 7, "warm-active")
        finally:
            self.main._VMS.pop("warm-active", None)

    def test_destroy_removes_untracked_inactive_directory(self):
        sandbox_dir = pathlib.Path(self.tmp.name) / "untracked-stale"
        sandbox_dir.mkdir()
        (sandbox_dir / "stale-file").write_text("old")

        with patch.object(
            self.main, "_live_runtime_socket", return_value=None
        ):
            result = self.main.op_destroy({"id": "untracked-stale"})

        self.assertTrue(result["deleted"])
        self.assertFalse(sandbox_dir.exists())

    def test_concurrent_direct_destroy_is_serialized(self):
        sandbox_id = "concurrent-destroy"
        first_stop_started = threading.Event()
        release_first_stop = threading.Event()
        results = []
        self.main._VMS[sandbox_id] = {
            "state": "running",
            "pid": 123,
            "tap": "fctap42",
        }

        def slow_stop(_sid, _vm):
            first_stop_started.set()
            self.assertTrue(release_first_stop.wait(timeout=2))

        def destroy():
            results.append(self.main.op_destroy({"id": sandbox_id}))

        first = threading.Thread(target=destroy)
        second = threading.Thread(target=destroy)
        try:
            with (
                patch.object(
                    self.main, "_stop_vmm", side_effect=slow_stop
                ) as stop_vmm,
                patch.object(
                    self.main, "_teardown_tap"
                ) as teardown_tap,
                patch.object(
                    self.main, "_live_runtime_socket", return_value=None
                ),
            ):
                first.start()
                self.assertTrue(first_stop_started.wait(timeout=2))
                second.start()
                time.sleep(0.05)
                self.assertTrue(second.is_alive())
                release_first_stop.set()
                first.join(timeout=2)
                second.join(timeout=2)

            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertEqual(
                results,
                [{"deleted": True}, {"deleted": True}],
            )
            stop_vmm.assert_called_once()
            teardown_tap.assert_called_once_with("fctap42")
            self.assertNotIn(sandbox_id, self.main._VM_OP_LOCKS)
            self.assertNotIn(sandbox_id, self.main._VM_OP_LOCK_USERS)
        finally:
            release_first_stop.set()
            first.join(timeout=2)
            second.join(timeout=2)
            self.main._VMS.pop(sandbox_id, None)
            self.main._VM_OP_LOCKS.pop(sandbox_id, None)
            self.main._VM_OP_LOCK_USERS.pop(sandbox_id, None)

    def test_destroy_stops_untracked_host_runtime_before_cleanup(self):
        sandbox_id = "untracked-host"
        sandbox_dir = pathlib.Path(self.tmp.name) / sandbox_id
        sandbox_dir.mkdir()
        self.main._persist_runtime_metadata(sandbox_id, {
            "state": "running",
            "tap": "fctap41",
            "tap_idx": 41,
            "ip": "172.18.41.2",
            "runtime_unit": f"sbx-vmm-{sandbox_id}.service",
            "owned_dirs": [str(sandbox_dir)],
        })

        with (
            patch.object(
                self.main, "VMM_LAUNCH_MODE", "host-systemd"
            ),
            patch.object(
                self.main,
                "_runtime_status",
                side_effect=[{
                    "active": True,
                    "stopped": False,
                    "pid": 4321,
                    "unit": f"sbx-vmm-{sandbox_id}.service",
                    "socket": (
                        "/srv/jailer/firecracker/untracked-host/"
                        "root/run/api.sock"
                    ),
                }, dict(STOPPED_PROOF),
                   dict(STOPPED_PROOF)],  # 第二次:destroy 确认;第三次:删 tap 前复核
            ) as runtime_status,
            patch.object(self.main, "_host_helper_compatible", return_value=True),
            patch.object(self.main, "_host_control") as host_control,
            patch.object(self.main, "_teardown_tap") as teardown_tap,
        ):
            result = self.main.op_destroy({"id": sandbox_id})

        self.assertEqual(result, {"deleted": True})
        self.assertEqual(
            runtime_status.call_args_list,
            [unittest.mock.call(sandbox_id, strict=True)] * 3,
        )
        host_control.assert_called_once_with(
            self.main.HOST_VMM_CTL,
            ["stop-strict", "--id", sandbox_id],
            timeout=30,
        )
        teardown_tap.assert_called_once_with("fctap41")
        self.assertFalse(sandbox_dir.exists())

    def test_http_observability_endpoints(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.main.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/livez",
                headers={"X-Request-ID": "node-test-request"},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(
                    response.headers["X-Request-ID"], "node-test-request"
                )

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/metrics", timeout=5
            ) as response:
                metrics = response.read().decode()
            self.assertIn("fc_vms", metrics)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
