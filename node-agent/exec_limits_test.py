#!/usr/bin/env python3
"""exec 回包有界读取测试(Continuum finding #6, CWE-770):字节上限 + 墙钟 deadline。"""
from __future__ import annotations

import importlib.util
import json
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


_REAL_SLEEP = time.sleep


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


class TestReplySchemaAndBudget(unittest.TestCase):
    def test_flat_reply_with_braces_in_strings(self):
        r = agent._parse_exec_reply(
            b'{"rc":0,"stdout":"[{}] {\\"a\\": [1]}","stderr":""}')
        self.assertEqual(r["stdout"], '[{}] {"a": [1]}')

    def test_containers_rejected_before_json_parse(self):
        bomb = b'{"rc":0,"stdout":"","stderr":"","x":[' + b"{}," * 100000 + b"{}]}"
        with patch.object(agent.json, "loads", side_effect=AssertionError("parsed")):
            for body in (bomb, b'{"rc":0,"stdout":["a"],"stderr":""}', b'[1]', b'{"rc":{"a":1}}'):
                with self.assertRaises(agent.ExecReplyInvalid):
                    agent._parse_exec_reply(body)

    def test_adversarial_quote_streams_are_linear_time(self):
        # 未闭合字符串 + 大量 \" 曾让正则二次回溯(64KB 即 12s)
        for body in (b'{"a":"' + b'\\"' * 2_000_000,           # 未闭合,4MB
                     b'{"a":"' + b'\\' * 4_000_000,            # 未闭合反斜杠
                     b'{"rc":0,"stdout":"' + b'\\"' * 1_000_000 + b'","stderr":""}'):
            t0 = time.monotonic()
            try:
                agent._parse_exec_reply(bytearray(body))
            except agent.ExecReplyInvalid:
                pass
            self.assertLess(time.monotonic() - t0, 3)

    def test_lone_surrogate_is_normalized_not_a_500_after_exec(self):
        r = agent._finalize_exec_result(agent._parse_exec_reply(
            b'{"rc":0,"stdout":"a\\ud800b","stderr":""}'))
        self.assertEqual(r["stdout"], "a?b")
        json.dumps(r, ensure_ascii=False).encode("utf-8")  # 不抛 UnicodeEncodeError

    def test_final_serialized_size_is_rechecked(self):
        with patch.object(agent, "MAX_EXEC_OUTPUT_BYTES", 100):
            with self.assertRaises(agent.ExecOutputTooLarge):
                agent._finalize_exec_result({"rc": 0, "stdout": "\x01" * 50, "stderr": ""})
            agent._finalize_exec_result({"rc": 0, "stdout": "ok", "stderr": ""})

    def test_wrong_types_rejected(self):
        for body in (b'{"rc":"0"}', b'{"rc":true}', b'{"rc":1.5}', b'{"stdout":5}',
                     b'{"stderr":null}', b"not json", b""):
            with self.assertRaises(agent.ExecReplyInvalid):
                agent._parse_exec_reply(body)

    def test_budget_exhausted_is_clear_error_and_released(self):
        body = b'{"rc":0,"stdout":"' + b"x" * 4000 + b'","stderr":""}\n'
        fake = FakeVsock(lambda c: c.sendall(body))
        self.addCleanup(fake.close)
        with patch.object(agent, "EXEC_REPLY_BUDGET_BYTES", 1000):
            with self.assertRaises(agent.ExecReplyBudgetExceeded):
                agent._vsock_exec(fake.path, "x", 5)
        self.assertEqual(agent._ExecReservation._used, 0)

    def test_reservation_held_by_outer_scope_then_released(self):
        fake = FakeVsock(lambda c: c.sendall(b'{"rc":0,"stdout":"hi","stderr":""}\n'))
        self.addCleanup(fake.close)
        with agent._exec_reservation() as res:
            agent._vsock_exec(fake.path, "x", 5)
            self.assertGreater(res.reserved, 0)
            self.assertEqual(agent._ExecReservation._used, res.reserved)
        self.assertEqual(agent._ExecReservation._used, 0)

    def test_standalone_call_releases_budget(self):
        fake = FakeVsock(lambda c: c.sendall(b'{"rc":0,"stdout":"hi","stderr":""}\n'))
        self.addCleanup(fake.close)
        agent._vsock_exec(fake.path, "x", 5)
        self.assertEqual(agent._ExecReservation._used, 0)

    def test_nonpositive_limits_fail_at_startup(self):
        for bad in ("0", "-5", "abc", str(2 ** 40)):
            with patch.dict(os.environ, {"MAX_EXEC_OUTPUT_BYTES": bad}):
                with self.assertRaises(SystemExit):
                    agent._positive_int_env("MAX_EXEC_OUTPUT_BYTES", 1024, 1 << 30)


class TestDispatchAndDeadlines(unittest.TestCase):
    def setUp(self):
        agent._VMS.clear()
        self.addCleanup(agent._VMS.clear)

    def _vm(self, dirpath, ip="172.19.0.2"):
        agent._VMS["abcd1234"] = {"state": "running", "dir": dirpath, "ip": ip,
                                  "tap": "fctap300" if ip else ""}

    def _silent_vsock(self):
        # 监听但从不回 ACK 的 vsock UDS
        d = tempfile.mkdtemp(dir="/tmp")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(os.path.join(d, "v.sock"))
        srv.listen(20)
        self.addCleanup(srv.close)
        self._vm(d)

    def test_silent_handshake_within_tiny_overall_deadline_is_a_deadline_error(self):
        self._silent_vsock()
        t0 = time.monotonic()
        with patch.object(agent, "_run_bounded") as ssh:
            with self.assertRaises(agent.ExecDeadlineExceeded):
                agent.op_exec({"id": "abcd1234", "cmd": "x", "timeout": 1})
        self.assertLess(time.monotonic() - t0, 3)
        ssh.assert_not_called()

    def test_unanswered_ack_keeps_the_safe_ssh_fallback(self):
        # 整体 deadline 很长,但 vsock 建链预算很短:请求从未发出 → 回退 SSH 成功
        self._silent_vsock()
        t0 = time.monotonic()
        ssh = lambda argv, timeout, max_bytes: agent.subprocess.CompletedProcess(argv, 0, "via-ssh", "")
        with patch.object(agent, "VSOCK_SETUP_TIMEOUT_S", 0.3), \
                patch.object(agent, "VSOCK_SETUP_BUDGET_S", 1), \
                patch.object(agent, "_run_bounded", side_effect=ssh) as run:
            r = agent.op_exec({"id": "abcd1234", "cmd": "x", "timeout": 60})
        self.assertEqual(r["stdout"], "via-ssh")
        self.assertLess(time.monotonic() - t0, 5)
        # ssh 拿到的是剩余预算,不是全新的 timeout
        self.assertLessEqual(run.call_args.kwargs["timeout"], 60)

    def test_connect_failure_is_not_dispatched_and_total_budget_shared(self):
        deadlines = []

        def fail(path, cmd, timeout, port=2222, deadline=None, **kw):
            deadlines.append(deadline)
            raise agent.ExecNotDispatched("refused")

        d = tempfile.mkdtemp(dir="/tmp")
        open(os.path.join(d, "v.sock"), "w").close()
        self._vm(d)
        t0 = time.monotonic()
        with patch.object(agent, "_vsock_exec", side_effect=fail), \
                patch.object(agent, "_run_bounded") as ssh:
            with self.assertRaises(agent.ExecDeadlineExceeded):
                agent.op_exec({"id": "abcd1234", "cmd": "x", "timeout": 2})
        self.assertLess(time.monotonic() - t0, 4)  # 不是 10 次 × timeout
        self.assertGreaterEqual(len(deadlines), 2)
        self.assertEqual(len(set(deadlines)), 1)  # 所有重试共用同一个 deadline
        ssh.assert_not_called()

    def test_ssh_fallback_uses_remaining_budget(self):
        d = tempfile.mkdtemp(dir="/tmp")
        open(os.path.join(d, "v.sock"), "w").close()
        self._vm(d)
        calls = {}

        def ssh(argv, timeout, max_bytes):
            calls["timeout"] = timeout
            return agent.subprocess.CompletedProcess(argv, 0, "ok", "")

        with patch.object(agent, "_vsock_exec", side_effect=agent.ExecNotDispatched("x")), \
                patch.object(agent.time, "sleep", side_effect=lambda s: _REAL_SLEEP(0.01)), \
                patch.object(agent, "_run_bounded", side_effect=ssh):
            r = agent.op_exec({"id": "abcd1234", "cmd": "x", "timeout": 30})
        self.assertEqual(r["stdout"], "ok")
        self.assertLessEqual(calls["timeout"], 30)

    def test_ssh_reply_is_capped_on_serialized_size(self):
        # 原始输出在上限内,但控制字符转义后(6 倍)超过上限 → 413 语义
        d = tempfile.mkdtemp(dir="/tmp")
        self._vm(d)
        raw = "\x01" * 1000
        ssh = lambda argv, timeout, max_bytes: agent.subprocess.CompletedProcess(argv, 0, raw, "")
        with patch.object(agent, "MAX_EXEC_OUTPUT_BYTES", 2000), \
                patch.object(agent, "_run_bounded", side_effect=ssh):
            with self.assertRaises(agent.ExecOutputTooLarge):
                agent.op_exec({"id": "abcd1234", "cmd": "x"})

    def test_post_dispatch_failures_are_never_retried_or_rerun(self):
        for behavior in (lambda c: None,                      # 收到请求后直接断开
                         lambda c: c.sendall(b"garbage\n"),   # 损坏回包
                         lambda c: c.sendall(b'{"rc":[1]}\n')):  # 类型不符
            fake = FakeVsock(behavior)
            self.addCleanup(fake.close)
            self._vm(fake.dir)
            with patch.object(agent, "_run_bounded") as ssh, \
                    patch.object(agent.time, "sleep") as sl:
                with self.assertRaises(agent.ExecReplyInvalid):
                    agent.op_exec({"id": "abcd1234", "cmd": "x", "timeout": 5})
            ssh.assert_not_called()
            sl.assert_not_called()  # 没有重试退避
            fake.thread.join(2)
            self.assertFalse(fake.thread.is_alive())  # 只有一次连接被服务

    def test_pre_dispatch_connect_error_is_marked_retryable(self):
        d = tempfile.mkdtemp(dir="/tmp")
        path = os.path.join(d, "v.sock")
        open(path, "w").close()  # 不是 socket → connect 失败
        with self.assertRaises(agent.ExecNotDispatched):
            agent._vsock_exec(path, "x", 5)


class TestHttpPropagation(unittest.TestCase):
    """真实 node-agent Handler:413/504/502/503 能原样回到调用方。"""

    def setUp(self):
        import http.client
        import http.server
        agent._VMS.clear()
        self.addCleanup(agent._VMS.clear)
        agent._VMS["abcd1234"] = {"state": "running", "dir": _TMP.name, "ip": ""}
        open(os.path.join(_TMP.name, "v.sock"), "w").close()

        def protected(handler):
            n = int(handler.headers.get("Content-Length") or 0)
            return handler.rfile.read(n)

        p = patch.object(agent.Handler, "_protected_body", protected)
        p.start()
        self.addCleanup(p.stop)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), agent.Handler)
        threading.Thread(target=lambda: self.srv.serve_forever(poll_interval=0.01),
                         daemon=True).start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))
        self.http = http.client

    def post(self):
        c = self.http.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        c.request("POST", "/vm/exec", body=b'{"id":"abcd1234","cmd":"x"}',
                  headers={"Content-Type": "application/json"})
        r = c.getresponse()
        import json as _j
        return r.status, _j.loads(r.read())

    def test_status_codes(self):
        cases = [
            (agent.ExecOutputTooLarge("big"), 413, "exec_output_too_large"),
            (agent.ExecDeadlineExceeded("slow"), 504, "exec_deadline_exceeded"),
            (agent.ExecReplyInvalid("bad"), 502, "exec_reply_invalid"),
            (agent.ExecReplyBudgetExceeded("busy"), 503, "exec_reply_budget_exhausted"),
        ]
        for exc, code, reason in cases:
            with patch.object(agent, "_vsock_exec", side_effect=exc):
                status, body = self.post()
            self.assertEqual((status, body.get("reason")), (code, reason))

    def test_end_to_end_flood_returns_413_and_budget_released(self):
        fake = FakeVsock(lambda c: [c.sendall(b"A" * 65536) for _ in range(1000)])
        self.addCleanup(fake.close)
        agent._VMS["abcd1234"]["dir"] = fake.dir
        with patch.object(agent, "MAX_EXEC_OUTPUT_BYTES", 256 * 1024):
            status, body = self.post()
        self.assertEqual((status, body["reason"]), (413, "exec_output_too_large"))
        self.assertEqual(agent._ExecReservation._used, 0)

    def test_success_releases_budget_after_response(self):
        fake = FakeVsock(lambda c: c.sendall(b'{"rc":0,"stdout":"hi","stderr":""}\n'))
        self.addCleanup(fake.close)
        agent._VMS["abcd1234"]["dir"] = fake.dir
        status, body = self.post()
        self.assertEqual((status, body["stdout"]), (200, "hi"))
        time.sleep(0.2)
        self.assertEqual(agent._ExecReservation._used, 0)


class TestProbesAndPreflight(unittest.TestCase):
    def test_probe_reply_is_tiny_capped_and_does_not_use_budget(self):
        fake = FakeVsock(lambda c: c.sendall(b'{"rc":0,"stdout":"NET_OK\\n","stderr":""}\n'))
        self.addCleanup(fake.close)
        with patch.object(agent, "EXEC_REPLY_BUDGET_BYTES", 1):  # 预算耗尽也不影响探针
            r = agent._vsock_exec(fake.path, "x", 5, max_reply_bytes=agent._PROBE_REPLY_BYTES)
        self.assertIn("NET_OK", r["stdout"])
        self.assertEqual(agent._ExecReservation._used, 0)

    def test_probe_oversized_reply_rejected(self):
        body = b'{"rc":0,"stdout":"' + b"x" * 8000 + b'","stderr":""}\n'
        fake = FakeVsock(lambda c: c.sendall(body))
        self.addCleanup(fake.close)
        with self.assertRaises(agent.ExecOutputTooLarge):
            agent._vsock_exec(fake.path, "x", 5, max_reply_bytes=agent._PROBE_REPLY_BYTES)

    def test_callers_use_probe_cap(self):
        import inspect
        src = inspect.getsource(agent)
        self.assertEqual(src.count("max_reply_bytes=_PROBE_REPLY_BYTES"), 2)

    def test_escaped_len_matches_real_serialization(self):
        samples = ["", "plain", "a\nb\r\t\b\f", "q\"uote\\back", "\x01\x1f\x7f",
                   "中文😀", "x" * 1000 + "\u00e9", "\ud800".encode("utf-8", "replace").decode()]
        for t in samples:
            real = len(json.dumps(t, ensure_ascii=False).encode("utf-8"))
            self.assertEqual(agent._escaped_json_len(t), real, repr(t))

    def test_oversize_rejected_before_serializing_anything(self):
        with patch.object(agent, "MAX_EXEC_OUTPUT_BYTES", 10000), \
                patch.object(agent.json, "dumps", side_effect=AssertionError("serialized")):
            # 字符数 3000 < 上限,但转义后 18000 > 上限
            with self.assertRaises(agent.ExecOutputTooLarge):
                agent._finalize_exec_result({"rc": 0, "stdout": "\x01" * 3000, "stderr": ""})
            # 字符数本身就超限:连计数都不做
            with self.assertRaises(agent.ExecOutputTooLarge):
                agent._finalize_exec_result({"rc": 0, "stdout": "x" * 20000, "stderr": ""})

    def test_finalize_reserves_before_unicode_copies(self):
        with patch.object(agent, "EXEC_REPLY_BUDGET_BYTES", 10):
            with self.assertRaises(agent.ExecReplyBudgetExceeded):
                agent._finalize_exec_result({"rc": 0, "stdout": "中" * 100, "stderr": ""})
        self.assertEqual(agent._ExecReservation._used, 0)

    def test_ssh_path_charges_double(self):
        with agent._exec_reservation() as res:
            agent._run_bounded(["sh", "-c", "printf abcd"], 5, 1024)
            self.assertEqual(res.reserved, 4 * 2 * agent.EXEC_REPLY_AMPLIFICATION)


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

    def test_crlf_and_cr_normalized_like_text_mode(self):
        r = agent._run_bounded(["sh", "-c", "printf 'a\\r\\nb\\rc\\n'; printf 'x\\r\\n' >&2"], 5, 1024)
        self.assertEqual((r.stdout, r.stderr), ("a\nb\nc\n", "x\n"))

    def test_setup_failure_does_not_leak_child(self):
        procs = []
        real = agent.subprocess.Popen

        def spy(*a, **k):
            p = real(*a, **k)
            procs.append(p)
            return p

        import selectors
        with patch.object(agent.subprocess, "Popen", spy), \
                patch.object(selectors, "DefaultSelector", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                agent._run_bounded(["sh", "-c", "sleep 30"], 5, 1024)
        self.assertIsNotNone(procs[0].poll())  # 子进程已被 kill/回收
        self.assertTrue(procs[0].stdout.closed and procs[0].stderr.closed)

    def test_budget_released_on_overflow_but_held_on_success(self):
        with agent._exec_reservation() as res:
            agent._run_bounded(["sh", "-c", "echo hi"], 5, 1024)
            self.assertGreater(res.reserved, 0)
        self.assertEqual(agent._ExecReservation._used, 0)

    def test_wall_clock_deadline(self):
        t0 = time.monotonic()
        with self.assertRaises(agent.ExecDeadlineExceeded):
            agent._run_bounded(["sh", "-c", "sleep 30"], 1, 1024)
        self.assertLess(time.monotonic() - t0, 5)


if __name__ == "__main__":
    unittest.main()
