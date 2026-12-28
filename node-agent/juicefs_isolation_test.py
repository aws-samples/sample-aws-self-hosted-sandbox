#!/usr/bin/env python3
"""JuiceFS 隔离(Continuum #2 / CWE-653):共享元数据 URL/桶/口令绝不进入 guest cmdline,
且 JUICEFS_ENABLED=true 时 node-agent fail-closed。"""
from __future__ import annotations

import importlib.util
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
_TMP = tempfile.TemporaryDirectory()
_SHARED = "redis://:sharedpw@shared-jfs.example.internal:6379/1"
_BUCKET = "shared-jfs-bucket"

# 只在导入期间设置环境(含旧的共享变量),避免其他测试模块继承。
with patch.dict(os.environ, {
    "SBX_BASE": _TMP.name,
    "JUICEFS_ENABLED": "false",
    "JUICEFS_REDIS_ADDR": _SHARED,
    "JUICEFS_BUCKET": _BUCKET,
}):
    _SPEC = importlib.util.spec_from_file_location(
        "node_agent_main_jfs", _HERE / "main.py")
    assert _SPEC and _SPEC.loader
    agent = importlib.util.module_from_spec(_SPEC)
    _SPEC.loader.exec_module(agent)


def _capture_boot_args(enabled: bool) -> dict:
    captured: dict = {}

    def fake_fc(sock, method, path, body=None, **kw):
        if path == "/boot-source":
            captured["boot_args"] = body["boot_args"]
            raise RuntimeError("stop after boot-source")
        return {}

    with patch.object(agent, "JUICEFS_ENABLED", enabled), \
         patch.object(agent, "_launch_vmm", return_value=(1, "/s", "u")) as launch, \
         patch.object(agent, "_wait_sock", return_value=True), \
         patch.object(agent, "_prepin_vmm"), \
         patch.object(agent, "_stop_vmm"), \
         patch.object(agent, "_fc", side_effect=fake_fc):
        captured["launched"] = False
        try:
            agent._start_fc("sbx-jfs-a", "/r", "tap0", 1, 256, "/k", {},
                            guest_ip="172.18.0.2", host_ip="172.18.0.1")
        except RuntimeError as exc:
            captured["error"] = str(exc)
        captured["launched"] = launch.called
    return captured


class TestJuiceFsIsolation(unittest.TestCase):
    def test_legacy_shared_vars_are_not_read(self) -> None:
        for name in ("JUICEFS_REDIS_ADDR", "JUICEFS_BUCKET", "JUICEFS_FS_NAME"):
            self.assertFalse(hasattr(agent, name), name)

    def test_boot_args_never_contain_shared_or_credentials(self) -> None:
        got = _capture_boot_args(enabled=False)
        args = got["boot_args"]
        for needle in (_SHARED, "sharedpw", "shared-jfs", _BUCKET, "JFS_", "AWS_", "redis"):
            self.assertNotIn(needle, args)
        self.assertIn("SBX_IP=172.18.0.2", args)

    def test_enabled_refuses_to_boot_guest(self) -> None:
        got = _capture_boot_args(enabled=True)
        self.assertEqual(got.get("error"), agent.JUICEFS_UNSUPPORTED_MSG)
        self.assertFalse(got["launched"])
        self.assertNotIn("boot_args", got)

    def test_enabled_fails_startup_checks(self) -> None:
        with patch.object(agent, "JUICEFS_ENABLED", True), \
             patch.object(agent, "_AUTH", type("A", (), {"configured": True})()), \
             patch.object(agent, "ALLOWED_CALLER_CIDR", "10.0.0.0/8"), \
             patch.object(agent, "_listen_host", return_value="10.0.0.5"), \
             redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as ctx:
                agent._startup_security_checks()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("JUICEFS_ENABLED", err.getvalue())
        # 日志只含固定提示,不回显任何共享地址/口令。
        self.assertNotIn("sharedpw", err.getvalue())
        self.assertNotIn(_BUCKET, err.getvalue())

    def test_repo_guest_inits_do_not_receive_shared_creds(self) -> None:
        root = _HERE.parent
        for rel in ("scripts/setup-host.sh", "scripts/userdata-juicefs-test.sh"):
            text = (root / rel).read_text()
            for needle in ("JFS_REDIS", "JFS_BUCKET", "JFS_META", "AWS_AK", 'juicefs mount "'):
                self.assertNotIn(needle, text, f"{rel}: {needle}")
        overlay = (root / "scripts/build-overlay-rootfs.sh").read_text()
        self.assertIn("SBX_ALLOW_UNSAFE_OVERLAY", overlay)

    def test_terraform_hardening(self) -> None:
        tf = (_HERE.parent / "terraform/stage2-control-plane/juicefs.tf").read_text()
        self.assertIn('auth_token_update_strategy = "SET"', tf)
        self.assertIn("auth_token", tf)
        self.assertNotIn("data.aws_vpc.cluster.cidr_block", tf)
        self.assertNotIn("JUICEFS_REDIS_ADDR", tf.replace("JUICEFS_REDIS_ADDR/", ""))
        self.assertNotIn('kubernetes_config_map" "juicefs', tf)


if __name__ == "__main__":
    unittest.main()
