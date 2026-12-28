#!/usr/bin/env python3
"""Device-bound TCP connections from the host into a sandbox guest.

node-agent never reaches a guest by IP routing alone: every connection is bound
to the sandbox's own tap device with SO_BINDTODEVICE, so even if two taps ever
carried the same /30 the kernel cannot deliver one tenant's traffic to another
tenant's VM.

Used two ways:
  * imported by main.py (`connect`) for the HTTP / WebSocket reverse proxy;
  * executed as an ssh ProxyCommand for the SSH exec fallback:
        guest_relay.py <guest_ip> <port> <tap> <connect_timeout_s>
    It connects (device-bound) and relays stdin/stdout <-> the socket.
"""
from __future__ import annotations

import ipaddress
import os
import re
import select
import socket
import sys
import time

# Linux value; the constant is missing from the socket module on macOS (tests only).
SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)
TAP_NAME_RE = re.compile(r"fctap[0-9]{1,10}")


def connect(guest_ip: str, port: int, tap: str, timeout: float) -> socket.socket:
    """Connect to guest_ip:port leaving only through `tap`. Fails closed if tap is unknown."""
    if not tap or not TAP_NAME_RE.fullmatch(tap):
        raise OSError("guest tap device unknown; refusing to connect by IP only")
    ipaddress.IPv4Address(guest_ip)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, tap.encode() + b"\0")
        sock.settimeout(timeout)
        sock.connect((guest_ip, port))
    except BaseException:
        sock.close()
        raise
    return sock


# stdin(ssh)EOF 后最多再等 guest 这么久把剩余输出发完;guest 不关连接也不会让 relay 常驻。
DRAIN_TIMEOUT_S = 10.0


def _relay(sock: socket.socket, stdin_fd: int, stdout_fd: int,
           drain_timeout: float = DRAIN_TIMEOUT_S) -> None:
    sock.settimeout(None)
    readers = [sock, stdin_fd]
    drain_deadline: float | None = None
    while readers:
        wait = None if drain_deadline is None else drain_deadline - time.monotonic()
        if wait is not None and wait <= 0:
            return
        ready, _, _ = select.select(readers, [], [], wait)
        if not ready:
            return
        if sock in ready:
            data = sock.recv(65536)
            if not data:
                return
            view = memoryview(data)
            while view:
                written = os.write(stdout_fd, view)
                view = view[written:]
        if stdin_fd in ready:
            data = os.read(stdin_fd, 65536)
            if not data:
                readers.remove(stdin_fd)
                drain_deadline = time.monotonic() + drain_timeout
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    return
            else:
                sock.sendall(data)


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        print("usage: guest_relay.py <guest_ip> <port> <tap> <timeout_s>", file=sys.stderr)
        return 2
    _, guest_ip, port, tap, timeout = argv
    try:
        sock = connect(guest_ip, int(port), tap, float(timeout))
    except (OSError, ValueError) as exc:
        print(f"guest_relay: {exc}", file=sys.stderr)
        return 1
    try:
        _relay(sock, sys.stdin.fileno(), sys.stdout.fileno())
    finally:
        sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
