#!/usr/bin/env python3
"""exec 回包有界读取测试(Continuum finding #6, CWE-770):字节上限 + 墙钟 deadline。"""
from __future__ import annotations

import importlib.util
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
_TMP = tempfile.TemporaryDirectory()
os.environ.update({"SBX_BASE": _TMP.name})

_SPEC = importlib.util.spec_from_file_location("node_agent_main_execlim", _HERE / "main.py")
assert _SPEC and _SPEC.loader
agent = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(agent)


class FakeVsock:
    """模拟 Firecracker vsock UDS:握手 OK 后交给 behavior(conn) 回包。"""

    def __init__(self, behavior):
        self.dir = tempfile.mkdtemp(dir="/tmp")
        self.path = os.path.join(self.dir, "v.sock")
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.path)
        self.srv.listen(1)
        self.behavior = behavior
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        conn, _ = self.srv.accept()
        try:
            conn.recv(64)  # CONNECT 2222\n
            conn.sendall(b"OK 1\n")
            conn.recv(65536)  # 请求
            self.behavior(conn)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.srv.close()
        try:
            os.unlink(self.path)
            os.rmdir(self.dir)
        except OSError:
            pass


class TestVsockExecBounds(unittest.TestCase):
    def _run(self, behavior, timeout=5):
        fake = FakeVsock(behavior)
        self.addCleanup(fake.close)
        return agent._vsock_exec(fake.path, "echo hi", timeout)

    def test_normal_reply_still_works(self):
        r = self._run(lambda c: c.sendall(b'{"rc":0,"stdout":"hi\\n","stderr":""}\n'))
        self.assertEqual(r, {"rc": 0, "stdout": "hi\n", "stderr": ""})

    def test_endless_stream_without_newline_is_capped(self):
        sent = []

        def flood(conn):
            chunk = b"A" * 65536
            for _ in range(1000):  # 远大于 cap
                conn.sendall(chunk)
                sent.append(len(chunk))

        with patch.object(agent, "MAX_EXEC_OUTPUT_BYTES", 256 * 1024):
            with self.assertRaises(agent.ExecOutputTooLarge) as cm:
                self._run(flood)
        self.assertIn("MAX_EXEC_OUTPUT_BYTES", str(cm.exception))
        self.assertLess(len(sent), 20)  # 超限即断开,没读完整个洪流

    def test_oversized_line_with_newline_is_rejected(self):
        body = b'{"rc":0,"stdout":"' + b"x" * (300 * 1024) + b'","stderr":""}\n'
        with patch.object(agent, "MAX_EXEC_OUTPUT_BYTES", 256 * 1024):
            with self.assertRaises(agent.ExecOutputTooLarge):
                self._run(lambda c: c.sendall(body))

    def test_reply_at_cap_is_accepted(self):
        payload = b'{"rc":0,"stdout":"ok","stderr":""}'
        with patch.object(agent, "MAX_EXEC_OUTPUT_BYTES", len(payload)):
            r = self._run(lambda c: c.sendall(payload + b"\n"))
        self.assertEqual(r["stdout"], "ok")

    def test_slow_trickle_hits_wall_clock_deadline(self):
        def trickle(conn):
            for _ in range(50):  # 每次都在 per-recv 超时内,但总时长超 deadline
                conn.sendall(b"x")
                time.sleep(0.1)

        t0 = time.monotonic()
        with self.assertRaises(agent.ExecDeadlineExceeded):
            self._run(trickle, timeout=1)
        self.assertLess(time.monotonic() - t0, 3)

    def test_silent_guest_hits_deadline(self):
        with self.assertRaises(agent.ExecDeadlineExceeded):
            self._run(lambda c: time.sleep(3), timeout=1)


class TestOpExec(unittest.TestCase):
    def setUp(self):
        agent._VMS.clear()
        agent._VMS["abcd1234"] = {"state": "running", "dir": _TMP.name, "ip": "172.19.0.2"}
        open(os.path.join(_TMP.name, "v.sock"), "w").close()
        self.addCleanup(agent._VMS.clear)

    def test_too_large_is_not_retried_nor_ssh_fallback(self):
        with patch.object(agent, "_vsock_exec", side_effect=agent.ExecOutputTooLarge("big")) as v, \
                patch.object(agent, "_run_bounded") as ssh, \
                patch.object(agent.time, "sleep") as sl:
            with self.assertRaises(agent.ExecOutputTooLarge):
                agent.op_exec({"id": "abcd1234", "cmd": "x"})
        self.assertEqual(v.call_count, 1)
        ssh.assert_not_called()
        sl.assert_not_called()

    def test_deadline_is_not_retried_nor_ssh_fallback(self):
        with patch.object(agent, "_vsock_exec", side_effect=agent.ExecDeadlineExceeded("slow")) as v, \
                patch.object(agent, "_run_bounded") as ssh:
            with self.assertRaises(agent.ExecDeadlineExceeded):
                agent.op_exec({"id": "abcd1234", "cmd": "x"})
        self.assertEqual(v.call_count, 1)
        ssh.assert_not_called()


class TestRunBounded(unittest.TestCase):
    def test_collects_output(self):
        r = agent._run_bounded(["sh", "-c", "echo out; echo err >&2; exit 3"], 5, 1024)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (3, "out\n", "err\n"))

    def test_output_flood_is_killed(self):
        with self.assertRaises(agent.ExecOutputTooLarge):
            agent._run_bounded(["sh", "-c", "yes"], 10, 128 * 1024)

    def test_wall_clock_deadline(self):
        t0 = time.monotonic()
        with self.assertRaises(agent.ExecDeadlineExceeded):
            agent._run_bounded(["sh", "-c", "sleep 30"], 1, 1024)
        self.assertLess(time.monotonic() - t0, 5)


if __name__ == "__main__":
    unittest.main()
