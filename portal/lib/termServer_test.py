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
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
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




def _spawn(port: int, extra_env: dict | None = None, origin: str = ORIGIN):
    d = tempfile.mkdtemp()
    script = os.path.join(d, "term-server.py")
    with open(script, "w", encoding="utf-8") as f:
        f.write(_extract_py())
    env = {k: v for k, v in os.environ.items() if k not in ("TERM_SECRET", "TERM_TTL_S")}
    env["TERM_SECRET"] = SECRET
    env.update(extra_env or {})
    args = [sys.executable, script, str(port)] + ([origin] if origin else [])
    return subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def _wait_listen(port: int):
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.1)


HDR_END = b"\r\n\r\n"


class TermServerAuth(unittest.TestCase):
    def setUp(self):  # secret 单次有效、会话结束即退出 → 每个用例独立服务
        self.port = _free_port()
        self.proc = _spawn(self.port)
        _wait_listen(self.port)

    def tearDown(self):
        self.proc.kill()
        self.proc.wait()
        self.proc.stdout.close()

    def _run_cmd(self, s: socket.socket) -> bytes:
        try:
            s.sendall(_frame(b"echo PWN$((40+2))\n"))
        except OSError:  # 服务端已因拒绝而关闭连接
            return b""
        return _read_all(s, b"PWN42")

    def _auth(self) -> socket.socket:
        s = _handshake(self.port, ORIGIN)
        self.assertIn(b"101 Switching", _read_all(s, HDR_END))
        s.sendall(_frame(SECRET.encode()))
        return s

    def _wait_exit(self, secs):
        end = time.time() + secs
        while time.time() < end:
            if self.proc.poll() is not None:
                return self.proc.returncode
            time.sleep(0.1)
        return None

    def test_correct_secret_and_origin_gets_shell(self):
        s = self._auth()
        self.assertIn(b"PWN42", self._run_cmd(s))
        s.close()

    def test_wrong_secret_no_shell(self):
        s = _handshake(self.port, ORIGIN)
        _read_all(s, HDR_END)
        s.sendall(_frame(b"x" * 43))
        self.assertNotIn(b"PWN42", self._run_cmd(s))
        s.close()

    def test_no_secret_command_first_no_shell(self):
        s = _handshake(self.port, ORIGIN)
        _read_all(s, HDR_END)
        self.assertNotIn(b"PWN42", self._run_cmd(s))  # 首帧被当作错误 secret
        s.close()

    def test_wrong_or_missing_origin_rejected(self):
        for origin in ("http://evil.example", None, ""):
            s = _handshake(self.port, origin)
            resp = _read_all(s, HDR_END)
            self.assertIn(b"403", resp, origin)
            self.assertNotIn(b"101", resp, origin)
            try:
                s.sendall(_frame(SECRET.encode()))
            except OSError:
                pass
            self.assertNotIn(b"PWN42", self._run_cmd(s))
            s.close()

    def test_secret_not_leaked_to_shell_env(self):
        s = self._auth()
        s.sendall(_frame(b"echo N=$(env | grep -c TERM_SECRET)\n"))
        out = _read_all(s, b"N=0\r\n")
        self.assertIn(b"N=0\r\n", out)  # shell 确实应答,且其环境里 0 条
        self.assertNotIn(SECRET.encode(), out)
        s.close()

    def test_secret_is_single_use_replay_rejected(self):
        s1 = self._auth()
        self.assertIn(b"PWN42", self._run_cmd(s1))
        # 第一个会话仍在时,重放同一 secret(Origin 正确)被拒,且拿不到 shell
        s2 = _handshake(self.port, ORIGIN)
        self.assertNotIn(b"101", _read_all(s2, HDR_END))
        try:
            s2.sendall(_frame(SECRET.encode()))
        except OSError:
            pass
        self.assertNotIn(b"PWN42", self._run_cmd(s2))
        s1.close()
        s2.close()

    def test_server_exits_after_session_ends(self):
        s = self._auth()
        self.assertIn(b"PWN42", self._run_cmd(s))
        s.sendall(_frame(b"exit\n"))
        self.assertIsNotNone(self._wait_exit(5))
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
        s.close()

    def test_concurrent_auth_only_one_wins(self):
        socks = [_handshake(self.port, ORIGIN) for _ in range(4)]
        for s in socks:
            s.sendall(_frame(SECRET.encode()))
        wins = 0
        for s in socks:
            try:
                s.sendall(_frame(b"echo PWN$((40+2))\n"))
            except OSError:
                pass
            if b"PWN42" in _read_all(s, b"PWN42", secs=2):
                wins += 1
            s.close()
        self.assertEqual(wins, 1)


class TermServerLifecycle(unittest.TestCase):
    def test_header_read_has_absolute_deadline(self):
        port = _free_port()
        p = _spawn(port, {"TERM_AUTH_TIMEOUT_S": "1.5"})
        try:
            _wait_listen(port)
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
            start, closed = time.time(), False
            # 慢速发送:每 0.3s 一字节(每次都早于空闲超时),绝对时限到点仍必须断开
            while time.time() - start < 5:
                try:
                    s.sendall(b"G")
                except OSError:
                    closed = True
                    break
                time.sleep(0.3)
                s.settimeout(0.01)
                try:
                    if s.recv(1) == b"":
                        closed = True
                        break
                except socket.timeout:
                    pass
                except OSError:
                    closed = True
                    break
            self.assertTrue(closed)
            self.assertLess(time.time() - start, 3.5)
            s.close()
        finally:
            p.kill()
            p.wait()
            p.stdout.close()

    def test_refuses_without_secret_or_origin(self):
        for kw in ({"extra_env": {"TERM_SECRET": ""}}, {"extra_env": {"TERM_SECRET": "short"}}, {"origin": ""}):
            p = _spawn(_free_port(), **kw)
            self.assertNotEqual(p.wait(timeout=5), 0, kw)
            p.stdout.close()

    def test_default_bind_is_loopback(self):
        p = _spawn(_free_port())
        try:
            self.assertIn("127.0.0.1", p.stdout.readline().decode())
        finally:
            p.kill()
            p.wait()
            p.stdout.close()

    def test_unused_secret_expires(self):
        p = _spawn(_free_port(), {"TERM_TTL_S": "1"})
        try:
            self.assertEqual(p.wait(timeout=6), 0)  # 未使用 → TTL 后自行退出
        finally:
            p.kill()
            p.wait()
            p.stdout.close()

    def test_bind_failure_exits_nonzero(self):
        port = _free_port()
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", port))
        blocker.listen(1)
        try:
            p = _spawn(port)
            self.assertNotEqual(p.wait(timeout=5), 0)
            p.stdout.close()
        finally:
            blocker.close()


class _HostRewritingProxy(threading.Thread):
    """模拟 /s/ 两层反代的关键行为:Host 改写为 guest ip:port、其余头(含 Origin)原样透传、双向字节转发。"""

    def __init__(self, upstream_port: int):
        super().__init__(daemon=True)
        self.upstream_port = upstream_port
        self.lsock = socket.socket()
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(4)
        self.port = self.lsock.getsockname()[1]

    def run(self):
        while True:
            try:
                c, _ = self.lsock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        req = b""
        while HDR_END not in req:
            d = c.recv(4096)
            if not d:
                c.close()
                return
            req += d
        head, rest = req.split(HDR_END, 1)
        lines = [ln for ln in head.split(b"\r\n") if not ln.lower().startswith(b"host:")]
        lines.insert(1, b"Host: 10.200.0.2:%d" % self.upstream_port)
        u = socket.create_connection(("127.0.0.1", self.upstream_port))
        u.sendall(b"\r\n".join(lines) + HDR_END + rest)

        def pump(a, b):
            try:
                while True:
                    d = a.recv(65536)
                    if not d:
                        break
                    b.sendall(d)
            except OSError:
                pass
            for x in (a, b):
                try:
                    x.close()
                except OSError:
                    pass
        threading.Thread(target=pump, args=(u, c), daemon=True).start()
        pump(c, u)


class ProxyHandoff(unittest.TestCase):
    """浏览器 → /s/ 反代 → guest:Host 被改写、Origin 透传时,终端握手/鉴权仍按预期工作。"""

    def setUp(self):
        self.port = _free_port()
        self.proc = _spawn(self.port)
        _wait_listen(self.port)
        self.proxy = _HostRewritingProxy(self.port)
        self.proxy.start()

    def tearDown(self):
        self.proxy.lsock.close()
        self.proc.kill()
        self.proc.wait()
        self.proc.stdout.close()

    def test_page_via_proxy_has_handoff_and_hardening_headers(self):
        s = socket.create_connection(("127.0.0.1", self.proxy.port), timeout=5)
        s.sendall(b"GET / HTTP/1.1\r\nHost: preview.example:8000\r\n\r\n")
        resp = _read_all(s, b"</html>")
        s.close()
        head, body = resp.split(HDR_END, 1)
        for h in (b"Cache-Control: no-store", b"Referrer-Policy: no-referrer", b"X-Frame-Options: DENY",
                  b"frame-ancestors 'none'"):
            self.assertIn(h, head)
        # 页面从 #fragment 取 secret、清除地址栏、作为首帧发送
        self.assertIn(b"location.hash.slice(1)", body)
        self.assertIn(b"history.replaceState", body)
        self.assertIn(b"ws.send(k)", body)

    def test_ws_via_proxy_with_browser_origin_gets_shell(self):
        s = _handshake(self.proxy.port, ORIGIN)
        self.assertIn(b"101", _read_all(s, HDR_END))
        s.sendall(_frame(SECRET.encode()))
        s.sendall(_frame(b"echo PWN$((40+2))\n"))
        self.assertIn(b"PWN42", _read_all(s, b"PWN42"))
        s.close()

    def test_ws_via_proxy_cross_origin_rejected(self):
        s = _handshake(self.proxy.port, "http://other-tenant.example")
        self.assertIn(b"403", _read_all(s, HDR_END))
        s.close()


_NODE = shutil.which("node")
_TS = os.path.join(_HERE, "termServer.ts")


def _node_eval(js: str) -> subprocess.CompletedProcess:
    code = 'import("' + _TS + '").then(async (m) => { ' + js + ' })'
    return subprocess.run([_NODE, "--experimental-strip-types", "--no-warnings", "-e", code],
                          capture_output=True, text=True, timeout=30)


def _node_can_run_ts() -> bool:
    return bool(_NODE) and _node_eval("console.log(1)").stdout.strip() == "1"


@unittest.skipUnless(_node_can_run_ts(), "node 无法直接运行 .ts(需 node>=22.6)")
class LauncherIntegration(unittest.TestCase):
    """用真实的 termServerCommand() 输出在 sh 里启动,覆盖启动器 → 服务全链路。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        shim = os.path.join(self.dir, "bin")
        os.mkdir(shim)
        with open(os.path.join(shim, "setsid"), "w") as f:  # macOS 无 setsid
            f.write('#!/bin/sh\nexec "$@"\n')
        os.chmod(os.path.join(shim, "setsid"), 0o755)
        self.secret = os.urandom(24).hex()
        self.env = dict(os.environ, PATH=shim + os.pathsep + os.environ["PATH"])

    def _launch(self, port: int):
        r = _node_eval('console.log(m.termServerCommand("%s", "%s", %d))' % (self.secret, ORIGIN, port))
        self.assertEqual(r.returncode, 0, r.stderr)
        cmd = r.stdout.strip().replace("/usr/local/bin/python3", sys.executable)
        cmd = cmd.replace(" 0.0.0.0 ", " 127.0.0.1 ")  # 测试只在回环上监听,不对局域网开放 shell
        cmd = cmd.replace("/tmp/", self.dir + "/")  # guest 的 /tmp 重定向到临时目录
        return subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, env=self.env, timeout=30)

    def test_launch_success_then_auth_works(self):
        port = _free_port()
        r = self._launch(port)
        try:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("terminal server on :%d" % port, r.stdout)
            self.assertNotIn(self.secret, r.stdout + r.stderr)
            s = _handshake(port, ORIGIN)
            self.assertIn(b"101", _read_all(s, HDR_END))
            s.sendall(_frame(self.secret.encode()))
            s.sendall(_frame(b"echo PWN$((40+2)) UM=$(umask)/\n"))
            out, end = b"", time.time() + 5
            while time.time() < end and not re.search(rb"PWN42 UM=\d+/", out):
                out += _read_all(s, b"/\r\n", secs=0.5)
            self.assertRegex(out, rb"PWN42 UM=\d+/")
            self.assertNotRegex(out, rb"UM=0*77/")  # 安装用的 umask 077 不得泄漏进用户 shell
            s.close()
        finally:
            subprocess.run(["pkill", "-f", "term-server.py %d" % port])

    def test_launch_reports_failure_when_port_taken(self):
        port = _free_port()
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", port))
        blocker.listen(1)
        try:
            r = self._launch(port)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("failed to start", r.stdout)
            self.assertNotIn("terminal server on", r.stdout)
        finally:
            blocker.close()

    def test_install_failure_aborts_and_never_runs_stale_script(self):
        port = _free_port()
        # 预置一个"旧版"脚本:若被运行会监听端口并打印旧式就绪行
        stale = os.path.join(self.dir, "term-server.py")
        with open(stale, "w") as f:
            f.write("import socket,sys\ns=socket.socket();s.bind(('127.0.0.1',int(sys.argv[1])));s.listen(1)\n"
                    "print('term-server on', flush=True)\nimport time\ntime.sleep(30)\n")
        os.chmod(self.dir, 0o555)  # 目录只读 → 安装(写临时文件)失败
        try:
            r = self._launch(port)
        finally:
            os.chmod(self.dir, 0o755)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("install failed", r.stdout)
        self.assertNotIn("terminal server on", r.stdout)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()

    def test_readiness_requires_this_launch_id(self):
        port = _free_port()
        r = _node_eval('console.log(m.termServerCommand("%s", "%s", %d))' % (self.secret, ORIGIN, port))
        cmd = r.stdout.strip()
        ids = set(re.findall(r"ready ([0-9a-f]{16})", cmd))
        self.assertEqual(len(ids), 1)  # 就绪判定绑定唯一的本次 launchId
        r2 = _node_eval('console.log(m.termServerCommand("%s", "%s", %d))' % (self.secret, ORIGIN, port))
        self.assertNotEqual(ids, set(re.findall(r"ready ([0-9a-f]{16})", r2.stdout)))
        self.assertIn("TERM_LAUNCH_ID=%s" % ids.pop(), cmd)

    def test_launcher_rejects_bad_inputs(self):
        for call in ('m.termServerCommand("short", "http://a:1")',
                     'm.termServerCommand("%s", "http://a;rm -rf /")' % SECRET,
                     'm.termServerCommand("%s", "http://a:1", 0)' % SECRET):
            r = _node_eval("try { " + call + "; console.log('NOERR') } catch (e) { console.log('REJECTED') }")
            self.assertEqual(r.stdout.strip(), "REJECTED", call)

    def test_terminal_origin_requires_tls_off_loopback(self):
        r = _node_eval(
            "const a = m.terminalOriginAllowed; console.log(JSON.stringify(["
            "a('https://nlb.example'), a('http://localhost:18000'), a('http://127.0.0.1:18000'),"
            "a('http://nlb.example:8000'), a('http://nlb.example:8000', true), a('ftp://x'), a('garbage')]))")
        self.assertEqual(r.stdout.strip(), "[true,true,true,false,true,false,false]", r.stderr)

    def test_terminal_disabled_on_shared_origin_by_default(self):
        r = _node_eval(
            "const f = m.terminalLaunchBlockReason; console.log(JSON.stringify(["
            "f('https://nlb.example') !== null,"
            "f('http://localhost:18000') !== null,"
            "f('https://nlb.example', {allowSharedOrigin: true}) === null,"
            "f('http://nlb.example', {allowSharedOrigin: true}) !== null,"
            "f('http://nlb.example', {allowSharedOrigin: true, allowPlaintext: true}) === null]))")
        self.assertEqual(r.stdout.strip(), "[true,true,true,true,true]", r.stderr)

    def test_default_terminal_port_is_not_legacy_port(self):
        r = _node_eval("console.log(m.TERMINAL_PORT)")
        self.assertEqual(r.stdout.strip(), "7682")


if __name__ == "__main__":
    unittest.main()
