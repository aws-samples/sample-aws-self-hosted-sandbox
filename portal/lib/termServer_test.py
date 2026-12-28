#!/usr/bin/env python3
"""portal/lib/termServer.ts 内嵌 term-server.py 的鉴权回归测试(finding #4, CWE-306)。

从 termServer.ts 抽出 Python 源,真实起进程,用原始 socket 走 WS 握手:
缺 secret / 错 secret / 错 Origin / 缺 Origin → 不得得到 shell;正确 → 得到 shell;
缺 TERM_SECRET 或 origin 时拒绝启动;默认绑 127.0.0.1。

运行(项目根):python3 portal/lib/termServer_test.py
"""
from __future__ import annotations

import base64
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
SECRET = "s" * 43
ORIGIN = "http://preview.example:8000"


def _extract_py() -> str:
    with open(os.path.join(_HERE, "termServer.ts"), encoding="utf-8") as f:
        src = f.read()
    m = re.search(r"String\.raw`(.*?)`\.trim\(\)", src, re.S)
    assert m, "TERM_PY not found"
    return m.group(1).strip()


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _frame(payload: bytes) -> bytes:  # client→server masked text frame
    mask = b"\x01\x02\x03\x04"
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return struct.pack("!BB", 0x81, 0x80 | len(payload)) + mask + masked


def _handshake(port: int, origin: str | None) -> socket.socket:
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    h = ("GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
         "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: " + base64.b64encode(b"0123456789abcdef").decode() + "\r\n")
    if origin is not None:
        h += f"Origin: {origin}\r\n"
    s.sendall((h + "\r\n").encode())
    return s


def _read_all(s: socket.socket, want: bytes | None = None, secs: float = 3.0) -> bytes:
    s.settimeout(0.3)
    out, end = b"", time.time() + secs
    while time.time() < end:
        try:
            d = s.recv(65536)
        except socket.timeout:
            d = None
        except OSError:
            break
        if d == b"":
            break
        if d:
            out += d
        if want and want in out:
            break
    return out


class TermServerAuth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.script = os.path.join(cls.dir, "term-server.py")
        with open(cls.script, "w", encoding="utf-8") as f:
            f.write(_extract_py())
        cls.port = _free_port()
        env = dict(os.environ, TERM_SECRET=SECRET)
        cls.proc = subprocess.Popen([sys.executable, cls.script, str(cls.port), ORIGIN],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", cls.port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.kill()
        cls.proc.wait()

    def _run_cmd(self, s: socket.socket) -> bytes:
        s.sendall(_frame(b"echo PWN$((40+2))\n"))
        return _read_all(s, b"PWN42")

    def test_correct_secret_and_origin_gets_shell(self):
        s = _handshake(self.port, ORIGIN)
        self.assertIn(b"101 Switching", _read_all(s, b"\r\n\r\n"))
        s.sendall(_frame(SECRET.encode()))
        self.assertIn(b"PWN42", self._run_cmd(s))
        s.close()

    def test_wrong_secret_no_shell(self):
        s = _handshake(self.port, ORIGIN)
        _read_all(s, b"\r\n\r\n")
        s.sendall(_frame(b"x" * 43))
        self.assertNotIn(b"PWN42", self._run_cmd(s))
        s.close()

    def test_no_secret_command_first_no_shell(self):
        s = _handshake(self.port, ORIGIN)
        _read_all(s, b"\r\n\r\n")
        self.assertNotIn(b"PWN42", self._run_cmd(s))  # 首帧被当作错误 secret
        s.close()

    def test_wrong_or_missing_origin_rejected(self):
        for origin in ("http://evil.example", None, ""):
            s = _handshake(self.port, origin)
            resp = _read_all(s, b"\r\n\r\n")
            self.assertIn(b"403", resp, origin)
            self.assertNotIn(b"101", resp, origin)
            s.sendall(_frame(SECRET.encode()))
            self.assertNotIn(b"PWN42", self._run_cmd(s))
            s.close()

    def test_secret_not_leaked_to_shell_env(self):
        s = _handshake(self.port, ORIGIN)
        _read_all(s, b"\r\n\r\n")
        s.sendall(_frame(SECRET.encode()))
        s.sendall(_frame(b"env | grep -c TERM_SECRET; echo DONE\n"))
        out = _read_all(s, b"DONE\r\n")
        self.assertNotIn(SECRET.encode(), out)
        s.close()


class TermServerStartup(unittest.TestCase):
    def _launch(self, args, env_secret):
        d = tempfile.mkdtemp()
        script = os.path.join(d, "term-server.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(_extract_py())
        env = {k: v for k, v in os.environ.items() if k != "TERM_SECRET"}
        if env_secret is not None:
            env["TERM_SECRET"] = env_secret
        return subprocess.Popen([sys.executable, script, *args], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def test_refuses_without_secret_or_origin(self):
        p = self._launch([str(_free_port()), ORIGIN], None)
        self.assertNotEqual(p.wait(timeout=5), 0)
        p.stdout.close()
        p = self._launch([str(_free_port()), ORIGIN], "short")
        self.assertNotEqual(p.wait(timeout=5), 0)
        p = self._launch([str(_free_port())], SECRET)
        self.assertNotEqual(p.wait(timeout=5), 0)

    def test_default_bind_is_loopback(self):
        port = _free_port()
        p = self._launch([str(port), ORIGIN], SECRET)
        try:
            time.sleep(1)
            self.assertIsNone(p.poll())
            line = p.stdout.readline().decode()
            self.assertIn("127.0.0.1", line)
        finally:
            p.kill()
            p.wait()


if __name__ == "__main__":
    unittest.main()
