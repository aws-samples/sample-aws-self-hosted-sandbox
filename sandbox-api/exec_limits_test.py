#!/usr/bin/env python3
"""控制面读取 node-agent 回包必须有界、扁平、计入内存预算(Continuum finding #6, CWE-770)。

用真实的本地 HTTP 服务当 node-agent。
运行(项目根):python3 -m sandbox_api.exec_limits_test
"""
from __future__ import annotations

import http.server
import json
import os
import threading
import unittest
import unittest.mock
from unittest.mock import patch

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from sandbox_api import reply_budget  # noqa: E402
from sandbox_api.drivers import firecracker as fc  # noqa: E402


class _FakeAgent:
    """status/body/chunked 可配的假 node-agent。"""

    def __init__(self, body: bytes, status: int = 200, chunked: bool = False):
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    try:
                        for i in range(0, len(body), 8192):
                            part = body[i:i + 8192]
                            self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                        self.wfile.write(b"0\r\n\r\n")
                    except OSError:
                        pass
                else:
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except OSError:
                        pass

            def log_message(self, *_):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.node = f"127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=lambda: self.srv.serve_forever(poll_interval=0.01), daemon=True).start()
        outer.srv = self.srv

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class _Base(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(fc.node_agent_auth, "signed_headers", return_value={}),):
            p.start()
            self.addCleanup(p.stop)

    def agent(self, body, **kw):
        a = _FakeAgent(body, **kw)
        self.addCleanup(a.close)
        return a

    def call(self, a, exec_reply=False):
        return fc.FirecrackerDriver()._agent(a.node, "POST", "/vm/exec", {"id": "x"},
                                             exec_reply=exec_reply)


class TestBoundedRead(_Base):
    def test_small_reply_ok(self):
        self.assertEqual(self.call(self.agent(b'{"rc":0}')), {"rc": 0})

    def test_reply_at_cap_ok(self):
        body = b'{"rc":0}'
        with patch.object(fc, "MAX_NODE_AGENT_RESPONSE_BYTES", len(body)):
            self.assertEqual(self.call(self.agent(body)), {"rc": 0})

    def test_oversized_reply_rejected_by_content_length(self):
        body = b'{"stdout":"' + b"x" * 5000 + b'"}'
        with patch.object(fc, "MAX_NODE_AGENT_RESPONSE_BYTES", 1024):
            with self.assertRaises(RuntimeError) as cm:
                self.call(self.agent(body))
        self.assertIn("exceeded 1024 bytes", str(cm.exception))

    def test_oversized_chunked_reply_rejected_without_content_length(self):
        body = b'{"stdout":"' + b"x" * 50000 + b'"}'
        with patch.object(fc, "MAX_NODE_AGENT_RESPONSE_BYTES", 1024):
            with self.assertRaises(RuntimeError) as cm:
                self.call(self.agent(body, chunked=True))
        self.assertIn("exceeded 1024 bytes", str(cm.exception))

    def test_http_error_body_is_bounded(self):
        body = b'{"error":"' + b"E" * (2 * 1024 * 1024) + b'"}'
        with self.assertRaises(RuntimeError) as cm:
            self.call(self.agent(body, status=413))
        self.assertIn("→ 413", str(cm.exception))
        self.assertLess(len(str(cm.exception)), 8192)

    def test_nonpositive_limits_rejected_at_startup(self):
        for bad in ("0", "-1", "abc", str(2 ** 40)):
            with patch.dict(os.environ, {"X_LIMIT": bad}):
                with self.assertRaises(ValueError):
                    reply_budget.positive_int_env("X_LIMIT", 10, 1024)
        with patch.dict(os.environ, {"X_LIMIT": "512"}):
            self.assertEqual(reply_budget.positive_int_env("X_LIMIT", 10, 1024), 512)


class TestExecReplySchema(_Base):
    def ok(self, body):
        return self.call(self.agent(body), exec_reply=True)

    def test_valid_reply(self):
        self.assertEqual(self.ok(b'{"rc":3,"stdout":"a\\n","stderr":"b"}'),
                         {"rc": 3, "stdout": "a\n", "stderr": "b"})

    def test_braces_inside_strings_are_fine(self):
        r = self.ok(json.dumps({"rc": 0, "stdout": "[{}] {\"a\": [1]}", "stderr": ""}).encode())
        self.assertEqual(r["stdout"], '[{}] {"a": [1]}')

    def test_containers_rejected_before_parsing(self):
        bomb = b'{"rc":0,"stdout":"","stderr":"","x":[' + b"{}," * 100000 + b"{}]}"
        for body in (bomb, b'{"rc":0,"stdout":["a"],"stderr":""}', b'{"rc":{"a":1}}',
                     b'[1,2]'):
            with self.assertRaises(RuntimeError):
                self.ok(body)

    def test_adversarial_quote_streams_are_linear_time(self):
        import time
        for body in (b'{"a":"' + b'\\"' * 2_000_000, b'{"a":"' + b'\\' * 4_000_000):
            t0 = time.monotonic()
            with self.assertRaises(RuntimeError):
                reply_budget.parse_exec_reply(body)
            self.assertLess(time.monotonic() - t0, 3)

    def test_non_utf8_encodings_rejected(self):
        body = '{"rc":0,"stdout":"hi","stderr":""}'
        for enc in ("utf-16", "utf-32"):
            with self.assertRaises(RuntimeError):
                reply_budget.parse_exec_reply(body.encode(enc))

    def test_lone_surrogate_normalized(self):
        r = reply_budget.parse_exec_reply(b'{"rc":0,"stdout":"a\\ud800b","stderr":""}')
        r["stdout"].encode("utf-8")

    def test_many_scalar_keys_rejected(self):
        body = b"{" + b",".join(b'"k%d":1' % i for i in range(5000)) + b"}"
        with self.assertRaises(RuntimeError):
            self.ok(body)

    def test_wrong_types_rejected(self):
        for body in (b'{"rc":"0","stdout":"","stderr":""}', b'{"rc":true}',
                     b'{"rc":0,"stdout":5}', b'{"rc":0,"stderr":null}', b'{"rc":1.5}'):
            with self.assertRaises(RuntimeError):
                self.ok(body)


class TestReplyBudget(_Base):
    def test_budget_exhaustion_is_clear_error_and_released(self):
        body = b'{"rc":0,"stdout":"' + b"x" * 4000 + b'","stderr":""}'
        with patch.object(reply_budget, "BUDGET_BYTES", 1000):
            with self.assertRaises(reply_budget.ReplyBudgetExceeded):
                self.call(self.agent(body), exec_reply=True)
        self.assertEqual(reply_budget.Reservation._used, 0)

    def test_outer_reservation_holds_until_response_written(self):
        a = self.agent(b'{"rc":0,"stdout":"","stderr":""}')
        with reply_budget.reservation() as res:
            self.call(a, exec_reply=True)
            self.assertGreater(res.reserved, 0)
            self.assertEqual(reply_budget.Reservation._used, res.reserved)
        self.assertEqual(reply_budget.Reservation._used, 0)

    def test_standalone_call_releases(self):
        self.call(self.agent(b'{"rc":0}'))
        self.assertEqual(reply_budget.Reservation._used, 0)


class TestRespondWithBudget(unittest.TestCase):
    """app.Handler._respond_with_reply_budget:预算持有到写完、写有总时限、耗尽返回 503。"""

    def setUp(self):
        from sandbox_api import app
        self.app = app
        self.sent = []

        class FakeHandler:
            close_connection = False

            def __init__(h):
                h.connection = unittest.mock.MagicMock()
                h.held = None

            def _send(h, code, obj):
                h.held = reply_budget.Reservation._used
                if h.fail:
                    raise BrokenPipeError()
                self.sent.append((code, obj))

        FakeHandler.fail = False
        self.H = FakeHandler
        self.call = lambda h, fn: app.Handler._respond_with_reply_budget(h, fn)

    def test_budget_held_during_write_and_write_has_deadline(self):
        h = self.H()

        # 外层预算:produce 里的 add 记在外层,写的时候仍被持有
        def produce_outer():
            res = reply_budget._TLS.res
            res.add(100)
            return 200, {"ok": 1}

        self.call(h, produce_outer)
        self.assertEqual(h.held, 100 * reply_budget.AMPLIFICATION)
        h.connection.settimeout.assert_called_once_with(self.app.RESPONSE_WRITE_TIMEOUT_S)
        self.assertEqual(self.sent, [(200, {"ok": 1})])
        self.assertEqual(reply_budget.Reservation._used, 0)  # 写完释放

    def test_budget_exhausted_is_503_with_not_a_retry_hint(self):
        h = self.H()

        def produce():
            raise reply_budget.ReplyBudgetExceeded("busy")

        self.call(h, produce)
        code, obj = self.sent[-1]
        self.assertEqual(code, 503)
        self.assertIn("may already have executed", obj["note"])

    def test_slow_or_gone_client_releases_budget(self):
        h = self.H()
        h.fail = True

        def produce_outer():
            reply_budget._TLS.res.add(100)
            return 200, {}

        self.call(h, produce_outer)
        self.assertTrue(h.close_connection)
        self.assertEqual(reply_budget.Reservation._used, 0)


if __name__ == "__main__":
    unittest.main()
