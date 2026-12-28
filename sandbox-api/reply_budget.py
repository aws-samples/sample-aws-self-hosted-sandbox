"""node-agent 回包的内存护栏(Continuum finding #6, CWE-770)。

- 同时在途的回包内存预算:按 AMPLIFICATION 倍线上字节计(原始缓冲 + 解码 + 解析 + 再序列化 + 编码),
  从读取 node-agent 回包起,一直持有到控制面把响应写给客户端(见 app.py 的 exec 分支)。
- exec 回包必须是扁平标量对象 {rc:int, stdout:str, stderr:str},在 json.loads 分配容器前先校验。
"""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager

# 实测 16MiB 的转义密集回包解析+序列化峰值约 2.5~3 倍;
# ASCII 夹少量 emoji(UCS4 字符串)的回包 + 响应序列化实测可达 ~13 倍,取 16。
AMPLIFICATION = 16


def positive_int_env(name: str, default: int, maximum: int) -> int:
    """读取正整数环境变量;非数字/≤0/超过 maximum 时启动即失败(避免负数变成"无上限")。"""
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if not 0 < value <= maximum:
        raise ValueError(f"{name} must be in 1..{maximum}, got {value}")
    return value


BUDGET_BYTES = positive_int_env("REPLY_BUDGET_BYTES", 512 * 1024 * 1024, 64 * 1024 ** 3)


class ReplyBudgetExceeded(RuntimeError):
    """同时在途的 node-agent 回包占用超过 REPLY_BUDGET_BYTES。"""


class Reservation:
    _lock = threading.Lock()
    _used = 0

    def __init__(self) -> None:
        self.reserved = 0

    def add(self, wire_bytes: int) -> int:
        n = wire_bytes * AMPLIFICATION
        with Reservation._lock:
            if Reservation._used + n > BUDGET_BYTES:
                raise ReplyBudgetExceeded(
                    f"too many large node-agent replies in flight "
                    f"(REPLY_BUDGET_BYTES={BUDGET_BYTES}); retry later")
            Reservation._used += n
        self.reserved += n
        return n

    def give_back(self, n: int) -> None:
        with Reservation._lock:
            Reservation._used -= n
        self.reserved -= n

    def release(self) -> None:
        self.give_back(self.reserved)


_TLS = threading.local()


@contextmanager
def reservation():
    """处理线程在最外层开一个,持有到响应写完;内层调用复用它,无外层时自建。"""
    outer = getattr(_TLS, "res", None)
    if outer is not None:
        yield outer
        return
    res = Reservation()
    _TLS.res = res
    try:
        yield res
    finally:
        _TLS.res = None
        res.release()


# 合法回包去掉所有 JSON 字符串后,只剩 {"":0,"":"","":""} 这种极小骨架。
_MAX_SKELETON = 256
_MAX_STRINGS = 16


def _is_flat_object(raw) -> bool:
    """线性扫描(只用 bytes.find,不用正则:转义密集输入会让 re 占数百 MB 或二次回溯):
    去掉所有 JSON 字符串后只剩一个 { 的极小骨架,才是扁平对象。"""
    n = len(raw)
    pos = 0
    skeleton = b""
    nstr = 0
    while True:
        q = raw.find(b'"', pos)
        end = n if q < 0 else q
        if end - pos + len(skeleton) > _MAX_SKELETON:
            return False
        skeleton += bytes(raw[pos:end])
        if q < 0:
            break
        nstr += 1
        if nstr > _MAX_STRINGS:
            return False
        i = q + 1
        while True:
            j = raw.find(b'"', i)
            if j < 0:
                return False
            k = j
            while k > i and raw[k - 1] == 92:
                k -= 1
            if (j - k) % 2 == 0:
                break
            i = j + 1
        pos = j + 1
    return skeleton.count(b"{") == 1 and b"[" not in skeleton


def parse_exec_reply(raw: bytes) -> dict:
    """node-agent /vm/exec 回包:在分配容器前强制扁平标量 schema,并校验字段类型。"""
    if not _is_flat_object(raw):
        raise RuntimeError("node-agent exec reply is not a flat JSON object")
    try:
        data = json.loads(bytes(raw).decode("utf-8"))  # 只接受 UTF-8:扫描器与 JSON 解码器不得对编码理解不一致
    except ValueError:
        raise RuntimeError("node-agent exec reply is not valid JSON") from None
    if not isinstance(data, dict):
        raise RuntimeError("node-agent exec reply is not a JSON object")
    rc = data.get("rc", -1)
    out = data.get("stdout", "")
    err = data.get("stderr", "")
    if (not isinstance(rc, int) or isinstance(rc, bool)
            or not isinstance(out, str) or not isinstance(err, str)):
        raise RuntimeError("node-agent exec reply has wrong field types")
    # 孤立代理字符 → ?,否则后续编码响应会抛错
    return {"rc": rc,
            "stdout": out.encode("utf-8", "replace").decode("utf-8"),
            "stderr": err.encode("utf-8", "replace").decode("utf-8")}
