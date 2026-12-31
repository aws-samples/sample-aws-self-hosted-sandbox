#!/usr/bin/env python3
"""/proxy/ 反代响应不整体缓冲:流式转发 + 大小上限 + 总时限(含向客户端写)+ WS 握手校验。
Continuum #9, CWE-770。"""
from __future__ import annotations

import importlib.util
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
_TMP = tempfile.TemporaryDirectory()
os.environ.update({"SBX_BASE": _TMP.name})

_SPEC = importlib.util.spec_from_file_location("node_agent_main_proxy", _HERE / "main.py")
assert _SPEC and _SPEC.loader
agent = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(agent)

MiB = 1024 * 1024


def start_raw_upstream(handler) -> socket.socket:
    """原始 TCP "恶意上游":每个连接读完请求头后交给 handler(conn, head)。"""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)

    def loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return

            def run(c=c):
                try:
                    c.settimeout(10)
                    buf = b""
                    while b"\r\n\r\n" not in buf:
                        d = c.recv(4096)
                        if not d:
                            return
                        buf += d
                    handler(c, buf)
                except OSError:
                    pass
                finally:
                    c.close()
            threading.Thread(target=run, daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return srv


def http_get(port: int, path: str, version: str = "HTTP/1.1", wall_s: float = 6.0,
             on_data=None) -> dict:
    """原始 socket GET。返回 status/headers/body(已解 chunked)/complete(按 Content-Length 或
    chunked 结束块判断是否完整)/end(eof|reset|timeout)/elapsed。总读时长不超过 wall_s。"""
    t0 = time.monotonic()
    s = socket.create_connection(("127.0.0.1", port), timeout=wall_s)
    s.sendall(f"GET {path} {version}\r\nHost: x\r\n\r\n".encode())
    buf, end = b"", "timeout"
    try:
        while True:
            left = wall_s - (time.monotonic() - t0)
            if left <= 0:
                break
            s.settimeout(left)
            d = s.recv(65536)
            if not d:
                end = "eof"
                break
            buf += d
            if on_data:
                on_data(buf)
    except ConnectionResetError:
        end = "reset"
    except socket.timeout:
        pass
    finally:
        s.close()
    head, _, raw = buf.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    hdrs = {k.lower(): v for k, v in (ln.split(": ", 1) for ln in lines[1:] if ": " in ln)}
    status = int(lines[0].split()[1]) if len(lines[0].split()) > 1 else 0
    if "content-length" in hdrs:
        body, complete = raw, len(raw) == int(hdrs["content-length"])
    elif hdrs.get("transfer-encoding", "").lower() == "chunked":
        body, complete = decode_chunked(raw)
    else:
        body, complete = raw, end == "eof"
    return {"status": status, "headers": hdrs, "body": body, "complete": complete,
            "end": end, "elapsed": time.monotonic() - t0, "status_line": lines[0]}


def decode_chunked(raw: bytes) -> tuple[bytes, bool]:
    out = b""
    while True:
        line, sep, rest = raw.partition(b"\r\n")
        if not sep:
            return out, False
        try:
            n = int(line.split(b";")[0], 16)
        except ValueError:
            return out, False
        if n == 0:
            return out, rest.startswith(b"\r\n")
        if len(rest) < n + 2:
            return out + rest[:n], False
        out += rest[:n]
        raw = rest[n + 2:]


def chunked_endless(max_chunks: int = 64):
    """有界的"无限" chunked 上游:最多 max_chunks×64 KiB,足以超过测试用上限。"""
    def h(c, _):
        c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
        chunk = b"10000\r\n" + b"x" * 0x10000 + b"\r\n"
        for _ in range(max_chunks):
            c.sendall(chunk)
    return h


def chunked_drip(max_iter: int = 50):
    def h(c, _):
        c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
        for _ in range(max_iter):  # 每次读都在单次 socket 超时内,逐字节涂抹
            c.sendall(b"1\r\nx\r\n")
            time.sleep(0.2)
    return h


def header_drip(max_iter: int = 50):
    def h(c, _):
        c.sendall(b"HTTP/1.1 200 OK\r\n")
        for _ in range(max_iter):  # 永不结束头部:getresponse() 内部多次读
            c.sendall(b"X-A: b\r\n")
            time.sleep(0.2)
    return h


class _Base(unittest.TestCase):
    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), agent.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self._ups: list[socket.socket] = []
        self._patches = [
            patch.object(agent.Handler, "_authorize", lambda self: True),
            patch.object(agent.agent_auth, "body_matches", lambda raw, sha: True),
            # 本机测试没有 fctap 设备:目标解析到回环,并把"绑定 tap 连接"替换成普通连接
            # (设备绑定本身见 tap_isolation_test.py)。
            patch.object(agent, "_guest_target_for", lambda sid: ("127.0.0.1", "fctap0")),
            patch.object(agent, "_connect_guest",
                         lambda ip, port, tap, timeout: socket.create_connection(
                             (ip, port), timeout=timeout)),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self.srv.shutdown()
        self.srv.server_close()
        for u in self._ups:
            u.close()

    def upstream(self, handler) -> str:
        u = start_raw_upstream(handler)
        self._ups.append(u)
        return f"/proxy/sbx1/{u.getsockname()[1]}/x"


class TestProxyResponseLimits(_Base):
    def test_small_response_passthrough_with_content_length(self):
        path = self.upstream(lambda c, _: c.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nX-A: b\r\n\r\nhello"))
        r = http_get(self.port, path)
        self.assertEqual((r["status"], r["body"], r["complete"]), (200, b"hello", True))
        self.assertEqual(r["headers"]["content-length"], "5")
        self.assertEqual(r["headers"]["x-a"], "b")

    def test_chunked_upstream_streamed_as_chunked_to_http11_client(self):
        path = self.upstream(lambda c, _: c.sendall(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n"))
        r = http_get(self.port, path)
        self.assertEqual((r["status"], r["body"], r["complete"]), (200, b"abcde", True))
        self.assertEqual(r["headers"]["transfer-encoding"], "chunked")
        self.assertTrue(r["status_line"].startswith("HTTP/1.1 "))

    def test_unknown_length_spooled_for_http10_client(self):
        path = self.upstream(lambda c, _: c.sendall(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n"))
        r = http_get(self.port, path, version="HTTP/1.0")
        self.assertEqual((r["status"], r["body"], r["complete"]), (200, b"abc", True))
        self.assertEqual(r["headers"]["content-length"], "3")
        self.assertNotIn("transfer-encoding", r["headers"])

    def test_http10_unknown_length_over_spool_cap_is_502_not_200(self):
        path = self.upstream(chunked_endless())
        with patch.object(agent, "PROXY_HTTP10_SPOOL_BYTES", 256 * 1024):
            r = http_get(self.port, path, version="HTTP/1.0")
        self.assertEqual(r["status"], 502)
        self.assertLess(len(r["body"]), 4096)

    def test_http10_unknown_length_timeout_is_502_not_200(self):
        path = self.upstream(chunked_drip())
        with patch.object(agent, "PROXY_RESPONSE_DEADLINE_S", 1.5):
            r = http_get(self.port, path, version="HTTP/1.0")
        self.assertEqual(r["status"], 502)
        self.assertLess(r["elapsed"], 4)

    def test_close_delimited_and_empty_responses(self):
        path = self.upstream(lambda c, _: c.sendall(b"HTTP/1.0 200 OK\r\n\r\nabc"))
        r = http_get(self.port, path)
        self.assertEqual((r["status"], r["body"], r["complete"]), (200, b"abc", True))
        path = self.upstream(lambda c, _: c.sendall(
            b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"))
        with patch("builtins.print") as pr:
            r = http_get(self.port, path)
        self.assertEqual((r["status"], r["body"], r["end"]), (204, b"", "eof"))
        self.assertFalse([c for c in pr.call_args_list if "abort" in str(c)])

    def test_declared_oversize_content_length_rejected_before_any_body(self):
        def h(c, _):
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 900000000\r\n\r\n")
            for _ in range(64):
                c.sendall(b"x" * 65536)

        path = self.upstream(h)
        with patch.object(agent, "MAX_PROXY_RESPONSE_BYTES", 1024):
            r = http_get(self.port, path)
        self.assertEqual(r["status"], 502)
        self.assertLess(len(r["body"]), 4096)
        self.assertEqual(r["end"], "eof")

    def test_endless_chunked_response_is_cut_at_cap(self):
        path = self.upstream(chunked_endless())
        cap = 256 * 1024
        with patch.object(agent, "MAX_PROXY_RESPONSE_BYTES", cap):
            r = http_get(self.port, path)
        self.assertEqual(r["status"], 200)
        self.assertLessEqual(len(r["body"]), cap)
        self.assertFalse(r["complete"], "truncated response must not look complete")
        self.assertNotEqual(r["end"], "timeout", "server must actually close the connection")

    def test_slow_drip_body_cut_at_total_deadline(self):
        path = self.upstream(chunked_drip())
        with patch.object(agent, "PROXY_RESPONSE_DEADLINE_S", 1.5):
            r = http_get(self.port, path)
        self.assertEqual(r["status"], 200)
        self.assertLess(r["elapsed"], 4)
        self.assertFalse(r["complete"])
        self.assertNotEqual(r["end"], "timeout")

    def test_slow_drip_headers_cut_at_total_deadline(self):
        path = self.upstream(header_drip())
        with patch.object(agent, "PROXY_RESPONSE_DEADLINE_S", 1.5):
            r = http_get(self.port, path)
        self.assertEqual(r["status"], 502)
        self.assertLess(r["elapsed"], 4)

    def test_short_content_length_body_is_incomplete(self):
        path = self.upstream(lambda c, _: c.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nabc"))
        r = http_get(self.port, path)
        self.assertEqual(r["status"], 200)
        self.assertFalse(r["complete"])
        self.assertNotEqual(r["end"], "timeout")

    def test_downstream_write_bounded_by_deadline(self):
        """客户端不读:向客户端的阻塞写也必须在总时限内结束(而非 120s socket 超时)。"""
        done: list[float] = []
        orig = agent.Handler._maybe_proxy

        def wrapped(handler, body):
            try:
                return orig(handler, body)
            finally:
                done.append(time.monotonic())

        path = self.upstream(chunked_endless(max_chunks=4000))
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        with patch.object(agent, "PROXY_RESPONSE_DEADLINE_S", 1.5), \
             patch.object(agent.Handler, "_maybe_proxy", wrapped):
            s.connect(("127.0.0.1", self.port))
            t0 = time.monotonic()
            s.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            while not done and time.monotonic() - t0 < 8:
                time.sleep(0.05)  # 故意不读
        s.close()
        self.assertTrue(done, "handler still blocked writing to a non-reading client")
        self.assertLess(done[0] - t0, 4)


WS_KEY = "dGhlIHNhbXBsZSBub25jZQ=="
WS_ACCEPT = "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="  # RFC 6455 §1.3 示例


def ws_101(accept: str = WS_ACCEPT) -> bytes:
    return (b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: " + accept.encode() + b"\r\n\r\n")


def ws_echo_guest(c, _):
    c.sendall(ws_101())
    c.sendall(b"echo:" + c.recv(100))


def ws_connect(port: int, path: str, key: str | None = WS_KEY, wall_s: float = 5.0):
    """发 Upgrade 请求,读到响应头结束;返回 (原始字节, socket)。"""
    s = socket.create_connection(("127.0.0.1", port), timeout=wall_s)
    req = (f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
           "Sec-WebSocket-Version: 13\r\n")
    if key:
        req += f"Sec-WebSocket-Key: {key}\r\n"
    s.sendall((req + "\r\n").encode())
    buf = b""
    t0 = time.monotonic()
    try:
        while b"\r\n\r\n" not in buf and time.monotonic() - t0 < wall_s:
            d = s.recv(65536)
            if not d:
                break
            buf += d
    except (socket.timeout, ConnectionResetError):
        pass
    return buf, s


def ws_ping(s: socket.socket, buf: bytes) -> bytes:
    rest = buf.partition(b"\r\n\r\n")[2]
    s.sendall(b"ping")
    while b"echo:ping" not in rest:
        d = s.recv(100)
        if not d:
            break
        rest += d
    return rest


class TestWebSocketHandshake(_Base):
    def _expect_502(self, handler):
        buf, s = ws_connect(self.port, self.upstream(handler))
        s.close()
        self.assertTrue(buf.startswith(b"HTTP/1.0 502"), buf[:80])
        self.assertLess(len(buf), 4096)

    def test_ws_accept_matches_rfc6455_example(self):
        self.assertEqual(agent._ws_accept(WS_KEY), WS_ACCEPT)

    def test_non_101_reply_is_not_tunneled(self):
        def h(c, _):
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 900000000\r\n\r\n")
            for _ in range(64):
                c.sendall(b"x" * 65536)
        self._expect_502(h)

    def test_status_only_101_rejected(self):
        self._expect_502(lambda c, _: c.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n"))

    def test_wrong_accept_rejected(self):
        self._expect_502(lambda c, _: c.sendall(ws_101(accept="AAAAAAAAAAAAAAAAAAAAAAAAAAA=")))

    def test_oversize_handshake_head_rejected(self):
        def h(c, _):
            c.sendall(b"HTTP/1.1 101 Switching Protocols\r\n")
            for _ in range(40):
                c.sendall(b"X-Pad: " + b"a" * 4000 + b"\r\n")
        self._expect_502(h)

    def test_head_over_cap_detected_at_terminator(self):
        """响应头在最后一次 recv 才越过上限(结束符就在其中),也必须拒绝;刚好不超限则放行。"""
        cap = 8 * 1024

        def head_of(total: int) -> bytes:
            base = ws_101()[:-2]  # 去掉结尾空行,再补一个填充头
            n = total - len(base) - len(b"X-Pad: \r\n\r\n")
            out = base + b"X-Pad: " + b"a" * n + b"\r\n\r\n"
            assert len(out) == total
            return out

        with patch.object(agent, "WS_HANDSHAKE_MAX_BYTES", cap):
            self._expect_502(lambda c, _: c.sendall(head_of(cap + 2)))
            buf, s = ws_connect(self.port, self.upstream(lambda c, _: c.sendall(head_of(cap))))
            s.close()
        self.assertTrue(buf.startswith(b"HTTP/1.1 101"), buf[:80])

    def test_slow_handshake_cut_at_deadline(self):
        with patch.object(agent, "PROXY_RESPONSE_DEADLINE_S", 1.5):
            t0 = time.monotonic()
            self._expect_502(header_drip())
        self.assertLess(time.monotonic() - t0, 4)

    def test_missing_client_key_rejected(self):
        buf, s = ws_connect(self.port, self.upstream(ws_echo_guest), key=None)
        s.close()
        self.assertTrue(buf.startswith(b"HTTP/1.0 400"), buf[:80])

    def test_valid_101_is_tunneled(self):
        buf, s = ws_connect(self.port, self.upstream(ws_echo_guest))
        try:
            self.assertTrue(buf.startswith(b"HTTP/1.1 101"), buf[:80])
            self.assertIn(b"echo:ping", ws_ping(s, buf))
        finally:
            s.close()

    def test_tunnel_write_to_non_reading_client_is_bounded(self):
        """隧道期间客户端不读:向它的写在有限超时内失败,handler 结束并关闭上游。"""
        done: list[float] = []
        orig = agent.Handler._tunnel_ws

        def wrapped(handler, *a):
            try:
                return orig(handler, *a)
            finally:
                done.append(time.monotonic())

        def guest(c, _):
            c.sendall(ws_101())
            for _ in range(4000):
                c.sendall(b"x" * 65536)

        path = self.upstream(guest)
        with patch.object(agent, "WS_TUNNEL_WRITE_TIMEOUT_S", 1.0), \
             patch.object(agent.Handler, "_tunnel_ws", wrapped):
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            s.connect(("127.0.0.1", self.port))
            t0 = time.monotonic()
            s.sendall((f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\n"
                       f"Upgrade: websocket\r\nSec-WebSocket-Key: {WS_KEY}\r\n\r\n").encode())
            while not done and time.monotonic() - t0 < 8:
                time.sleep(0.05)  # 故意不读
            s.close()
        self.assertTrue(done, "ws tunnel still blocked writing to a non-reading client")
        self.assertLess(done[0] - t0, 5)


class TestGatewayCredentialsNotForwarded(_Base):
    """发给网关的凭证头(Authorization 等)不能到达 guest:HTTP 与 WebSocket 握手都兜底剥离。"""

    CREDS = ("Authorization: Bearer admin-key-LEAK\r\nProxy-Authorization: Basic cHJveHk6eA==\r\n"
             "X-Sbx-Token: gw-token-LEAK\r\n")
    SENT = (b"authorization:", b"proxy-authorization:", b"x-sbx-token:", b"leak")

    def test_http_request_headers(self):
        seen: list[bytes] = []

        def h(c, head):
            seen.append(head.lower())
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        path = self.upstream(h)
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: x\r\n{self.CREDS}X-Custom: keep\r\n\r\n").encode())
        self.assertIn(b"200", s.recv(4096))
        s.close()
        for needle in self.SENT:
            self.assertNotIn(needle, seen[0])
        self.assertIn(b"x-custom: keep", seen[0])

    def test_guest_auth_challenge_not_returned(self):
        path = self.upstream(lambda c, _: c.sendall(
            b"HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm=\"g\"\r\n"
            b"Proxy-Authenticate: Basic realm=\"p\"\r\nX-Other: 1\r\nContent-Length: 0\r\n\r\n"))
        r = http_get(self.port, path)
        self.assertEqual(r["status"], 401)
        self.assertNotIn("www-authenticate", r["headers"])
        self.assertNotIn("proxy-authenticate", r["headers"])
        self.assertEqual(r["headers"].get("x-other"), "1")

    def test_guest_auth_challenge_not_returned_on_websocket_101(self):
        def guest(c, _):
            c.sendall(ws_101()[:-2] + b"WWW-Authenticate: Basic realm=\"g\"\r\n  , Bearer realm=\"a:b\"\r\n"
                      b"Proxy-Authenticate: Basic\r\nX-Other: 1\r\n\r\nFRAME")
        buf, s = ws_connect(self.port, self.upstream(guest))
        try:
            while not buf.endswith(b"FRAME"):
                d = s.recv(100)
                if not d:
                    break
                buf += d
        finally:
            s.close()
        head, _, rest = buf.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 101"), buf[:80])
        self.assertNotIn(b"authenticate", head.lower())
        self.assertNotIn(b"bearer", head.lower())               # obs-fold 续行一并丢弃
        self.assertIn(b"Sec-WebSocket-Accept: " + WS_ACCEPT.encode(), head)
        self.assertIn(b"Upgrade: websocket", head)
        self.assertIn(b"X-Other: 1", head)
        self.assertEqual(rest, b"FRAME")                        # 已读到的帧字节原样保留

    def test_websocket_handshake_headers(self):
        seen: list[bytes] = []

        def h(c, head):
            seen.append(head.lower())
            ws_echo_guest(c, head)
        path = self.upstream(h)
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                   f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {WS_KEY}\r\n{self.CREDS}"
                   "X-Custom: keep\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            d = s.recv(4096)
            if not d:
                break
            buf += d
        s.close()
        self.assertTrue(buf.startswith(b"HTTP/1.1 101"), buf[:80])
        for needle in self.SENT:
            self.assertNotIn(needle, seen[0])
        self.assertIn(b"x-custom: keep", seen[0])


class TestRelayProxyBody(unittest.TestCase):
    class _Resp:
        length = None

        def __init__(self, data: bytes):
            self.data, self.reads = data, []

        def isclosed(self):
            return False

        def read1(self, n):
            self.reads.append(n)
            out, self.data = self.data[:n], self.data[n:]
            return out

    class _W:
        def __init__(self):
            self.buf = bytearray()

        def write(self, b):
            self.buf += b

    class _Sock:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, t):
            self.timeouts.append(t)

    def test_reads_are_bounded_chunks_and_writes_use_remaining_deadline(self):
        r, w, cs = self._Resp(b"a" * 200_000), self._W(), self._Sock()
        n = agent._relay_proxy_body(r, None, w, cs, time.monotonic() + 30, 10**9)
        self.assertEqual(n, 200_000)
        self.assertEqual(len(w.buf), 200_000)
        self.assertTrue(all(x <= agent.PROXY_STREAM_CHUNK for x in r.reads))
        self.assertTrue(cs.timeouts and all(0 < t <= 30 for t in cs.timeouts))

    def test_chunked_framing_has_terminator_only_on_success(self):
        w = self._W()
        agent._relay_proxy_body(self._Resp(b"abc"), None, w, self._Sock(),
                                time.monotonic() + 30, 10, chunked=True)
        self.assertEqual(bytes(w.buf), b"3\r\nabc\r\n0\r\n\r\n")
        w = self._W()
        with self.assertRaises(agent._ProxyResponseTooLarge):
            agent._relay_proxy_body(self._Resp(b"a" * 50), None, w, self._Sock(),
                                    time.monotonic() + 30, 10, chunked=True)
        self.assertNotIn(b"0\r\n\r\n", bytes(w.buf))

    def test_over_cap_raises_without_writing_past_cap(self):
        r, w = self._Resp(b"a" * 5000), self._W()
        with self.assertRaises(agent._ProxyResponseTooLarge):
            agent._relay_proxy_body(r, None, w, self._Sock(), time.monotonic() + 30, 1000)
        self.assertLessEqual(len(w.buf), 1000)

    def test_expired_deadline_raises(self):
        with self.assertRaises(TimeoutError):
            agent._relay_proxy_body(self._Resp(b"x"), None, self._W(), self._Sock(),
                                    time.monotonic() - 1, 10)


if __name__ == "__main__":
    unittest.main()
