#!/usr/bin/env python3
"""控制面读取 node-agent 回包必须有界(Continuum finding #6, CWE-770)。

运行(项目根):python3 -m sandbox_api.exec_limits_test
"""
from __future__ import annotations

import io
import os
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from sandbox_api.drivers import firecracker as fc  # noqa: E402


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class TestAgentBoundedRead(unittest.TestCase):
    def _call(self, payload: bytes, cap: int):
        with patch.object(fc, "MAX_NODE_AGENT_RESPONSE_BYTES", cap), \
                patch.object(fc.node_agent_auth, "signed_headers", return_value={}), \
                patch.object(fc.urllib.request, "urlopen", return_value=_Resp(payload)):
            return fc.FirecrackerDriver()._agent("10.0.0.1", "POST", "/vm/exec", {"id": "x"})

    def test_small_reply_ok(self):
        self.assertEqual(self._call(b'{"rc":0}', 1024), {"rc": 0})

    def test_reply_at_cap_ok(self):
        body = b'{"rc":0}'
        self.assertEqual(self._call(body, len(body)), {"rc": 0})

    def test_oversized_reply_rejected_with_clear_error(self):
        body = b'{"stdout":"' + b"x" * 5000 + b'"}'
        with self.assertRaises(RuntimeError) as cm:
            self._call(body, 1024)
        self.assertIn("exceeded 1024 bytes", str(cm.exception))

    def test_read_is_bounded(self):
        resp = MagicMock()
        resp.__enter__.return_value = resp
        resp.read.return_value = b'{"rc":0}'
        with patch.object(fc, "MAX_NODE_AGENT_RESPONSE_BYTES", 100), \
                patch.object(fc.node_agent_auth, "signed_headers", return_value={}), \
                patch.object(fc.urllib.request, "urlopen", return_value=resp):
            fc.FirecrackerDriver()._agent("10.0.0.1", "POST", "/vm/exec", {})
        resp.read.assert_called_once_with(101)


if __name__ == "__main__":
    unittest.main()
