#!/usr/bin/env python3
"""JuiceFS 隔离(Continuum #2 / CWE-653):共享元数据 URL/桶绝不进入 guest 内核 cmdline。"""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
_TMP = tempfile.TemporaryDirectory()
_SHARED = "redis://shared-jfs.example.internal:6379/1"
os.environ.update({
    "SBX_BASE": _TMP.name,
    "JUICEFS_ENABLED": "true",
    "JUICEFS_REDIS_ADDR": _SHARED,
    "JUICEFS_BUCKET": "shared-jfs-bucket",
})

_SPEC = importlib.util.spec_from_file_location("node_agent_main_jfs", _HERE / "main.py")
assert _SPEC and _SPEC.loader
agent = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(agent)

_GOOD = "rediss://tenant-a:s3cretpw@jfs-tenant-a.example.internal:6379/0"


class TestJuiceFsIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.vol = tempfile.TemporaryDirectory()
        self.addCleanup(self.vol.cleanup)
        for p in (patch.object(agent, "JUICEFS_VOLUME_DIR", self.vol.name),
                  patch.object(agent, "JUICEFS_ENABLED", True)):
            p.start()
            self.addCleanup(p.stop)
        self.sid = "sbx-jfs-a"
        os.makedirs(f"{agent.SBX_BASE}/{self.sid}", exist_ok=True)
        self.marker = f"{agent.SBX_BASE}/{self.sid}/{agent._JUICEFS_MARKER}"
        if os.path.exists(self.marker):
            os.unlink(self.marker)

    def _write(self, sid: str, url: str, mode: int = 0o600) -> None:
        path = agent._juicefs_volume_path(sid)
        with open(path, "w") as stream:
            stream.write(url + "\n")
        os.chmod(path, mode)

    def test_shared_config_never_reaches_guest(self) -> None:
        # 只有旧的共享 JUICEFS_REDIS_ADDR/JUICEFS_BUCKET,没有按沙盒卷 → 什么都不注入。
        args = agent._juicefs_boot_args(self.sid)
        self.assertEqual(args, "")
        self.assertFalse(os.path.exists(self.marker))
        for name in ("JUICEFS_REDIS_ADDR", "JUICEFS_BUCKET", "JUICEFS_FS_NAME"):
            self.assertFalse(hasattr(agent, name), name)

    def test_disabled_injects_nothing(self) -> None:
        self._write(self.sid, _GOOD)
        with patch.object(agent, "JUICEFS_ENABLED", False):
            self.assertEqual(agent._juicefs_boot_args(self.sid), "")

    def test_per_sandbox_volume_only(self) -> None:
        self._write(self.sid, _GOOD)
        self._write("sbx-jfs-b", "rediss://tenant-b:otherpw@jfs-tenant-b.example.internal:6379/0")
        args = agent._juicefs_boot_args(self.sid)
        self.assertEqual(args, f"JFS_META={_GOOD} ")
        self.assertNotIn("tenant-b", args)
        self.assertNotIn(_SHARED, args)
        self.assertNotIn("shared-jfs-bucket", args)
        self.assertNotIn("JFS_BUCKET", args)
        self.assertTrue(os.path.exists(self.marker))

    def test_rejects_unsafe_urls(self) -> None:
        bad = [
            "redis://tenant-a:pw@host:6379/0",                  # 无 TLS
            "rediss://host:6379/0",                             # 无 AUTH
            "rediss://tenant-a@host:6379/0",                    # 无口令
            "rediss://:pw@host:6379/0 init=/bin/sh",            # cmdline 注入
            "rediss://:pw@host:6379/0\tJFS_META=x",
        ]
        for url in bad:
            with self.subTest(url=url):
                self._write(self.sid, url)
                with self.assertRaises(RuntimeError):
                    agent._juicefs_boot_args(self.sid)

    def test_rejects_shared_legacy_url(self) -> None:
        with patch.object(agent, "_JUICEFS_LEGACY_SHARED", (_GOOD,)):
            self._write(self.sid, _GOOD)
            with self.assertRaises(RuntimeError):
                agent._juicefs_boot_args(self.sid)

    def test_rejects_world_readable_or_symlink(self) -> None:
        self._write(self.sid, _GOOD, mode=0o644)
        with self.assertRaises(RuntimeError):
            agent._juicefs_boot_args(self.sid)
        path = agent._juicefs_volume_path(self.sid)
        os.unlink(path)
        target = os.path.join(self.vol.name, "other.url")
        with open(target, "w") as stream:
            stream.write(_GOOD)
        os.chmod(target, 0o600)
        os.symlink(target, path)
        with self.assertRaises(RuntimeError):
            agent._juicefs_boot_args(self.sid)

    def test_stale_marker_cleared(self) -> None:
        with open(self.marker, "w") as stream:
            stream.write("1\n")
        self.assertEqual(agent._juicefs_boot_args(self.sid), "")
        self.assertFalse(os.path.exists(self.marker))

    def test_template_publish_refused_for_volume_vm(self) -> None:
        self._write(self.sid, _GOOD)
        agent._juicefs_boot_args(self.sid)
        agent._VMS[self.sid] = {"state": "running", "sock": "/nonexistent"}
        self.addCleanup(agent._VMS.pop, self.sid, None)
        with patch.object(agent, "_fc") as fc:
            with self.assertRaises(agent.RequestValidationError) as ctx:
                agent.op_template_publish({"id": self.sid, "template": "tpl-jfs"})
        self.assertEqual(ctx.exception.reason, "juicefs_volume_attached")
        fc.assert_not_called()

    def test_start_fc_boot_args_exclude_shared(self) -> None:
        captured: dict = {}

        def fake_fc(sock, method, path, body=None, **kw):
            if path == "/boot-source":
                captured["boot_args"] = body["boot_args"]
                raise RuntimeError("stop after boot-source")
            return {}

        with patch.object(agent, "_launch_vmm", return_value=(1, "/s", "u")), \
             patch.object(agent, "_wait_sock", return_value=True), \
             patch.object(agent, "_prepin_vmm"), \
             patch.object(agent, "_stop_vmm"), \
             patch.object(agent, "_fc", side_effect=fake_fc):
            with self.assertRaises(RuntimeError):
                agent._start_fc(self.sid, "/r", "tap0", 1, 256, "/k", {},
                                guest_ip="172.18.0.2", host_ip="172.18.0.1")
        self.assertNotIn(_SHARED, captured["boot_args"])
        self.assertNotIn("shared-jfs-bucket", captured["boot_args"])
        self.assertNotIn("JFS_", captured["boot_args"])


if __name__ == "__main__":
    unittest.main()
