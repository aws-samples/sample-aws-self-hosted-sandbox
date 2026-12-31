#!/usr/bin/env python3
"""
控制面冒烟测试 — 本地无 AWS 账号、无 EKS、无 .metal 节点即可跑。

覆盖:
  1. DynamoDB 层 (db.py) — CRUD / lease / tap_idx / 幂等键 / 事件
  2. FirecrackerDriver — 用内嵌 mock node-agent HTTP server
  3. 统一 API (app.py) — create / get / wait / suspend / resume / destroy / exec
  4. Warm Pool — replenish + claim 路径
  5. Reconcile / 心跳 / leader 锁

所有 DynamoDB 操作通过 moto 在内存中 mock。
node-agent 用 threading.Thread 起一个最小 stub HTTP server。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

# ---------- moto 必须在 boto3 import 前 patch ----------
import boto3
from moto import mock_aws

# moto 가 localhost HTTP 를 차단하지 않도록 passthrough 설정
os.environ.setdefault("MOTO_ALLOW_NONEXISTENT_REGION", "true")
# responses 라이브러리가 localhost passthrough 허용
os.environ.setdefault("RESPONSES_PASSTHROUGH_PREFIXES", "http://127.0.0.1,http://localhost")

# 路径设置:项目根有 sandbox_api -> sandbox-api/ 软链接
# 把项目根加进 sys.path 即可 import sandbox_api.*
_HERE = os.path.dirname(os.path.abspath(__file__))  # sandbox-api/
_ROOT = os.path.dirname(_HERE)                       # 项目根
sys.path.insert(0, _ROOT)
os.environ.update({
    "AWS_DEFAULT_REGION":        "us-east-1",
    "AWS_REGION":                "us-east-1",
    "AWS_ACCESS_KEY_ID":         "test",
    "AWS_SECRET_ACCESS_KEY":     "test",
    "DYNAMODB_TABLE":            "sandboxes",
    "DYNAMODB_EVENTS_TABLE":     "sandbox_events",
    "DYNAMODB_TAPIDX_TABLE":     "sandbox_tap_idx",
    "DYNAMODB_NODES_TABLE":      "sandbox_nodes",
    "DYNAMODB_LOCKS_TABLE":      "sandbox_locks",
    "SANDBOX_DRIVER":            "firecracker",
    "FC_KERNEL_PATH":            "/fake/vmlinux",
    "SNAPSHOT_S3_BUCKET":        "test-bucket",
    "WARM_POOL_SIZE":            "2",
    "WARM_POOL_REFILL_S":        "9999",  # 禁止自动 refill 干扰测试
    "ALLOW_UNAUTHENTICATED":     "1",     # 测试环境跳过认证
    # 控制面 → node-agent HMAC 签名密钥(stub agent 用同一把校验)
    "NODE_AGENT_AUTH_KEY":       "smoke-test-node-agent-key-0123456789abcdef",
})


def _verify_agent_signature(handler, body: bytes) -> bool:
    """按 node-agent 的 canonical 格式校验控制面签名(见 node-agent/agent_auth.py)。"""
    import hashlib
    import hmac
    from sandbox_api import node_agent_auth
    h = handler.headers
    ts, nonce = h.get(node_agent_auth.HEADER_TIMESTAMP, ""), h.get(node_agent_auth.HEADER_NONCE, "")
    content_sha = h.get(node_agent_auth.HEADER_CONTENT_SHA256, "")
    if content_sha != hashlib.sha256(body).hexdigest():
        return False
    expected = hmac.new(
        os.environ["NODE_AGENT_AUTH_KEY"].encode(),
        node_agent_auth.canonical_string(ts, nonce, handler.command, handler.path, content_sha),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(f"v1={expected}", h.get(node_agent_auth.HEADER_SIGNATURE, ""))


# ────────────────────────────────────────────────
# Mock node-agent stub
# ────────────────────────────────────────────────

class _AgentStub(BaseHTTPRequestHandler):
    """最小 node-agent stub:记录调用、返回合理假数据。"""
    calls: list[tuple[str, str, dict]] = []
    request_ids: list[str] = []
    traceparents: list[str] = []
    unsigned: list[str] = []   # 未通过签名校验的请求路径(真实 node-agent 会 401)

    def log_message(self, *_): pass

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n) if n else b""
        self._signed = _verify_agent_signature(self, raw)
        return json.loads(raw) if raw else {}

    def _reject_unsigned(self) -> bool:
        if self._signed:
            return False
        _AgentStub.unsigned.append(self.path)
        self._send(401, {"error": "unauthorized"})
        return True

    def _send(self, code: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        b = self._body()
        _AgentStub.calls.append(("POST", self.path, b))
        _AgentStub.request_ids.append(self.headers.get("X-Request-ID", ""))
        _AgentStub.traceparents.append(self.headers.get("traceparent", ""))
        if self._reject_unsigned():
            return
        sid = b.get("id", "unknown")
        if self.path == "/vm/create":
            return self._send(200, {"state": "running", "ip": "172.18.1.2"})
        if self.path == "/vm/destroy":
            return self._send(200, {"deleted": True})
        if self.path == "/vm/suspend":
            return self._send(200, {
                "snapshot_create_time_s": 0.012,
                "mem_file_bytes": 1024,
            })
        if self.path == "/vm/resume":
            return self._send(200, {"restore_time_s": 0.007, "ip": "172.18.1.2"})
        if self.path == "/vm/exec":
            return self._send(200, {"rc": 0, "stdout": "hello", "stderr": ""})
        self._send(404, {"error": "not found"})

    def do_GET(self):
        _AgentStub.calls.append(("GET", self.path, {}))
        _AgentStub.request_ids.append(self.headers.get("X-Request-ID", ""))
        _AgentStub.traceparents.append(self.headers.get("traceparent", ""))
        self._signed = _verify_agent_signature(self, b"")
        # /health 在真实 node-agent 上是公开路由;其余 GET 必须签名
        if self.path != "/health" and self._reject_unsigned():
            return
        if self.path == "/health":
            return self._send(200, {"node_id": "mock-node", "free_mem_mib": 90000, "vm_count": 0})
        if self.path.startswith("/vm/"):
            return self._send(200, {"state": "running", "ip": "172.18.1.2", "pid": 12345})
        self._send(404, {"error": "not found"})


def _start_stub_agent() -> tuple[HTTPServer, int]:
    server = HTTPServer(("127.0.0.1", 0), _AgentStub)
    port   = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


# 全局 stub agent:模块加载时启动一次,所有测试共用,避免 port 变化
_STUB_SERVER, _STUB_PORT = _start_stub_agent()
os.environ["FC_NODES"]       = f"127.0.0.1:{_STUB_PORT}"
os.environ["NODE_AGENT_PORT"] = str(_STUB_PORT)


# ────────────────────────────────────────────────
# DynamoDB table setup helper
# ────────────────────────────────────────────────

def _create_tables():
    ddb = boto3.resource("dynamodb", region_name="us-east-1")

    ddb.create_table(
        TableName="sandboxes",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "id",               "AttributeType": "S"},
            {"AttributeName": "tenant_id",        "AttributeType": "S"},
            {"AttributeName": "updated_at",       "AttributeType": "S"},
            {"AttributeName": "idempotency_key",  "AttributeType": "S"},
            {"AttributeName": "pool_state",       "AttributeType": "S"},
            {"AttributeName": "driver",           "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "tenant_id-updated_at-index",
                "KeySchema": [
                    {"AttributeName": "tenant_id",  "KeyType": "HASH"},
                    {"AttributeName": "updated_at", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": "idempotency_key-index",
                "KeySchema": [{"AttributeName": "idempotency_key", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": "pool_state-driver-index",
                "KeySchema": [
                    {"AttributeName": "pool_state", "KeyType": "HASH"},
                    {"AttributeName": "driver",     "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
    )

    ddb.create_table(
        TableName="sandbox_events",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[
            {"AttributeName": "id", "KeyType": "HASH"},
            {"AttributeName": "ts", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "id", "AttributeType": "S"},
            {"AttributeName": "ts", "AttributeType": "S"},
        ],
    )

    ddb.create_table(
        TableName="sandbox_tap_idx",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "node", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "node", "AttributeType": "S"}],
    )
    # 初始化 counter
    ddb.Table("sandbox_tap_idx").put_item(
        Item={"node": "global", "next_idx": 0}
    )

    # P0:节点心跳注册表 + 分布式锁表
    ddb.create_table(
        TableName="sandbox_nodes",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "node_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "node_id", "AttributeType": "S"}],
    )
    ddb.create_table(
        TableName="sandbox_locks",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "lock_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "lock_id", "AttributeType": "S"}],
    )


# ────────────────────────────────────────────────
# Test cases
# ────────────────────────────────────────────────

class TestDB(unittest.TestCase):
    """db.py 单元测试。"""

    @mock_aws
    def setUp(self):
        _create_tables()

    def _run(self, fn):
        """每个 test 方法内部需要 mock_aws context,用此 helper wrap。"""
        pass  # setUp 已在 mock_aws 里,但每个 test 方法需要自己的 decorator

    @mock_aws
    def test_put_and_get(self):
        _create_tables()
        from sandbox_api import db
        db.put({"id": "aaa", "tenant_id": "t1", "state": "running",
                "updated_at": db._utcnow()})
        r = db.get("aaa")
        self.assertEqual(r["state"], "running")

    @mock_aws
    def test_get_missing(self):
        _create_tables()
        from sandbox_api import db
        self.assertIsNone(db.get("nonexistent"))

    @mock_aws
    def test_update_state_ok(self):
        _create_tables()
        from sandbox_api import db
        db.put({"id": "bbb", "tenant_id": "t1", "state": "running",
                "updated_at": db._utcnow()})
        db.update_state("bbb", "suspending", "running")
        self.assertEqual(db.get("bbb")["state"], "suspending")

    @mock_aws
    def test_update_state_wrong_expected(self):
        _create_tables()
        from sandbox_api import db
        from botocore.exceptions import ClientError
        db.put({"id": "ccc", "tenant_id": "t1", "state": "running",
                "updated_at": db._utcnow()})
        with self.assertRaises(ClientError) as ctx:
            db.update_state("ccc", "suspending", "suspended")  # 当前是 running,期望 suspended → 应该失败
        self.assertIn("ConditionalCheckFailed",
                      ctx.exception.response["Error"]["Code"])

    @mock_aws
    def test_lease_acquire_and_release(self):
        _create_tables()
        from sandbox_api import db
        db.put({"id": "ddd", "tenant_id": "t1", "state": "running",
                "updated_at": db._utcnow()})
        lid = db.acquire_lease("ddd")
        self.assertTrue(len(lid) > 0)
        # 再抢同一把锁 → 失败
        from botocore.exceptions import ClientError
        with self.assertRaises(ClientError):
            db.acquire_lease("ddd")
        # 释放后可重新抢
        db.release_lease("ddd", lid)
        lid2 = db.acquire_lease("ddd")
        self.assertNotEqual(lid, lid2)

    @mock_aws
    def test_tap_idx_monotonic(self):
        _create_tables()
        from sandbox_api import db
        idx1 = db.alloc_tap_idx()
        idx2 = db.alloc_tap_idx()
        idx3 = db.alloc_tap_idx()
        self.assertEqual(idx2, idx1 + 1)
        self.assertEqual(idx3, idx1 + 2)

    @mock_aws
    def test_idempotency_key(self):
        _create_tables()
        from sandbox_api import db
        db.put({"id": "eee", "tenant_id": "t1", "state": "running",
                "idempotency_key": "idem-abc", "updated_at": db._utcnow()})
        r = db.get_by_idempotency_key("idem-abc")
        self.assertIsNotNone(r)
        self.assertEqual(r["id"], "eee")

    @mock_aws
    def test_write_event(self):
        _create_tables()
        from sandbox_api import db
        db.write_event("fff", "created", "creating", {"detail": "ok"})
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        resp = ddb.Table("sandbox_events").query(
            KeyConditionExpression="id = :i",
            ExpressionAttributeValues={":i": "fff"},
        )
        self.assertEqual(len(resp["Items"]), 1)
        self.assertEqual(resp["Items"][0]["event"], "created")

    @mock_aws
    def test_warm_pool_claim(self):
        _create_tables()
        from sandbox_api import db
        db.put({"id": "warm-001", "tenant_id": "pool", "state": "warm",
                "driver": "firecracker", "pool_state": "warm",
                "pool": "protected",
                "updated_at": db._utcnow()})
        db.put({"id": "warm-spot", "tenant_id": "pool", "state": "warm",
                "driver": "firecracker", "pool_state": "warm",
                "pool": "spot", "updated_at": db._utcnow()})
        claimed = db.claim_warm_item("firecracker", "protected")
        self.assertEqual(claimed, "warm-001")
        # protected 已被 claim；spot 条目不能跨池领取。
        self.assertIsNone(db.claim_warm_item("firecracker", "protected"))
        self.assertEqual(
            db.claim_warm_item("firecracker", "spot"), "warm-spot"
        )

    @mock_aws
    def test_list_events_single_and_global(self):
        _create_tables()
        from sandbox_api import db
        db.write_event("sbxA", "created", "creating")
        db.write_event("sbxA", "suspended", "running", {"snapshot_size_bytes": 1024})
        db.write_event("sbxB", "created", "creating")

        # 单沙盒:只返回该沙盒事件,最新在前
        a = db.list_events("sbxA")
        self.assertEqual({e["id"] for e in a}, {"sbxA"})
        self.assertEqual(a[0]["event"], "suspended")

        # 全局:跨沙盒,按 ts 倒序,limit 生效
        g = db.list_events(limit=2)
        self.assertEqual(len(g), 2)
        self.assertEqual({e["id"] for e in db.list_events()}, {"sbxA", "sbxB"})


class TestFirecrackerDriver(unittest.TestCase):
    """FirecrackerDriver + node-agent stub 集成测试。"""

    def setUp(self):
        _AgentStub.calls.clear()
        _AgentStub.unsigned.clear()

    @mock_aws
    def test_agent_calls_are_signed(self):
        """所有 driver → node-agent 调用都带有效 HMAC 签名;缺密钥时拒绝发出请求。"""
        _create_tables()
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from sandbox_api.driver import SandboxSpec
        from sandbox_api import node_agent_auth
        drv = FirecrackerDriver()
        result = drv.create("sbx-signed", SandboxSpec(image="min", cpu=1, mem_mib=256))
        drv.exec("sbx-signed", result, "true")
        self.assertGreaterEqual(len(_AgentStub.calls), 3)
        self.assertEqual(_AgentStub.unsigned, [])

        cached = node_agent_auth._KEY_CACHE
        node_agent_auth._KEY_CACHE = None
        try:
            with patch.dict(os.environ, {"NODE_AGENT_AUTH_KEY": "short"}):
                with self.assertRaises(RuntimeError):
                    node_agent_auth.signed_headers("GET", "/vm/x")
        finally:
            node_agent_auth._KEY_CACHE = cached

    @mock_aws
    def test_create_and_destroy(self):
        _create_tables()
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from sandbox_api.driver import SandboxSpec
        drv = FirecrackerDriver()
        spec = SandboxSpec(image="test:img", cpu=2, mem_mib=512)

        result = drv.create("sbx-test1", spec)
        self.assertIn("node", result)
        self.assertIn("guest_ip", result)
        self.assertIn("tap_idx", result)

        calls = [c[1] for c in _AgentStub.calls]
        self.assertIn("/vm/create", calls)

        drv.destroy("sbx-test1", {**result, "tap_idx": result["tap_idx"]})
        calls = [c[1] for c in _AgentStub.calls]
        self.assertIn("/vm/destroy", calls)

    @mock_aws
    def test_confirmed_destroy_propagates_node_agent_failure(self):
        _create_tables()
        from sandbox_api.drivers.firecracker import FirecrackerDriver

        drv = FirecrackerDriver()
        drv._agent = lambda *_args, **_kwargs: (
            (_ for _ in ()).throw(RuntimeError("destroy not acknowledged"))
        )
        record = {
            "node": "127.0.0.1:1",
            "tap_idx": 77,
        }

        # The legacy path intentionally retains its old best-effort behavior.
        drv.destroy("legacy-delete", record)
        with self.assertRaisesRegex(RuntimeError, "not acknowledged"):
            drv.destroy_confirmed("crd-delete", record)

    @mock_aws
    def test_create_reuses_journaled_node_and_tap(self):
        _create_tables()
        from sandbox_api import db
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from sandbox_api.driver import SandboxSpec

        db.put({
            "id": "sbx-retry",
            "tenant_id": "t1",
            "state": "creating",
            "driver": "firecracker",
            "node": f"127.0.0.1:{_STUB_PORT}",
            "tap_idx": 77,
            "updated_at": db._utcnow(),
        })
        _AgentStub.calls.clear()

        result = FirecrackerDriver().create(
            "sbx-retry",
            SandboxSpec(image="min", cpu=1, mem_mib=256),
        )

        self.assertEqual(result["tap_idx"], 77)
        self.assertEqual(result["node"], f"127.0.0.1:{_STUB_PORT}")
        self.assertNotIn(
            "/vm/create",
            [path for method, path, _body in _AgentStub.calls
             if method == "POST"],
        )

    def test_placement_group_is_a_hard_constraint(self):
        from sandbox_api.drivers.firecracker import FirecrackerDriver

        drv = FirecrackerDriver()
        registry = [
            ("10.0.1.10", 9000, "protected", ""),
            ("10.0.1.20", 8000, "protected", "test-group"),
        ]
        with patch.object(drv, "_agent", return_value={}):
            self.assertEqual(
                drv._pick_from_registry(
                    registry,
                    "protected",
                    "test-group",
                ),
                "10.0.1.20",
            )
            self.assertIsNone(
                drv._pick_from_registry(
                    registry,
                    "protected",
                    "missing-group",
                )
            )

        with (
            patch.object(
                drv,
                "_active_nodes_from_registry",
                return_value=registry,
            ),
            patch.object(drv, "_agent", return_value={}),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "no reachable node in placement group"
            ):
                drv._pick_node(
                    pool="protected",
                    placement_group="missing-group",
                )

    def test_vcpu_room_filter(self):
        from sandbox_api.drivers.firecracker import _has_vcpu_room

        self.assertTrue(_has_vcpu_room({}, 2))             # 老节点不上报
        self.assertTrue(_has_vcpu_room({"vcpu_free": -1}, 2))  # 不限
        self.assertTrue(_has_vcpu_room({"vcpu_free": 2}, 2))
        self.assertFalse(_has_vcpu_room({"vcpu_free": 1}, 2))
        self.assertTrue(_has_vcpu_room({"vcpu_free": 0}, 0))

    def test_pick_node_reports_vcpu_full_cluster(self):
        from sandbox_api.drivers.firecracker import FirecrackerDriver

        drv = FirecrackerDriver()
        live = [("10.0.1.10", 9000, "protected", "")]
        with patch.object(
            drv, "_active_nodes_from_registry",
            side_effect=lambda vcpus=0, exclude=frozenset(): [] if vcpus else live,
        ):
            with self.assertRaisesRegex(RuntimeError, "vcpu_capacity_exceeded"):
                drv._pick_node(vcpus=1)

    def test_fc_nodes_fallback_skips_vcpu_full_node(self):
        from sandbox_api.drivers.firecracker import FirecrackerDriver

        drv = FirecrackerDriver()
        health = {"full": {"free_mem_mib": 9000, "vcpu_free": 0},
                  "roomy": {"free_mem_mib": 100, "vcpu_free": 4}}
        with (
            patch.object(drv, "_active_nodes_from_registry", return_value=[]),
            patch.object(drv, "_list_metal_nodes", return_value=["full", "roomy"]),
            patch.object(drv, "_agent", side_effect=lambda n, m, p, *a, **k: health[n]),
        ):
            self.assertEqual(drv._pick_node(vcpus=1), "roomy")

    def test_create_retries_on_vcpu_full_node(self):
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from sandbox_api.driver import SandboxSpec

        drv = FirecrackerDriver()
        picked: list[set] = []

        def pick(**kwargs):
            picked.append(set(kwargs["exclude"]))
            return "full" if "full" not in kwargs["exclude"] else "roomy"

        def agent(node, method, path, body=None, timeout=120):
            if path == "/vm/create" and node == "full":
                raise RuntimeError(
                    "node-agent POST /vm/create → 409: "
                    '{"reason": "vcpu_capacity_exceeded"}'
                )
            return {"state": "running", "ip": "172.18.0.2"}

        with (
            patch("sandbox_api.drivers.firecracker.db.get", return_value=None),
            patch("sandbox_api.drivers.firecracker.db.alloc_tap_idx", return_value=5),
            patch.object(drv, "_pick_node", side_effect=pick),
            patch.object(drv, "_agent", side_effect=agent),
        ):
            result = drv.create("sbx-full", SandboxSpec(image="min", cpu=1, mem_mib=256))
        self.assertEqual(result["node"], "roomy")
        self.assertEqual(picked, [set(), {"full"}])

    def test_create_retries_with_fresh_tap_idx_on_tap_address_conflict(self):
        from sandbox_api.drivers.firecracker import FirecrackerDriver, NodeAgentError
        from sandbox_api.driver import SandboxSpec

        drv = FirecrackerDriver()
        used: list[int] = []

        def agent(node, method, path, body=None, timeout=120):
            if path == "/vm/create":
                used.append(body["tap_idx"])
                if body["tap_idx"] == 16640:
                    raise NodeAgentError(
                        "node-agent POST /vm/create → 409", 409, "tap_address_conflict")
            return {"state": "running", "ip": "172.19.0.2"}

        with (
            patch("sandbox_api.drivers.firecracker.db.get", return_value=None),
            patch("sandbox_api.drivers.firecracker.db.alloc_tap_idx",
                  side_effect=[16640, 16641]),
            patch.object(drv, "_pick_node", return_value="n1"),
            patch.object(drv, "_agent", side_effect=agent),
        ):
            result = drv.create("sbx-tap", SandboxSpec(image="min", cpu=1, mem_mib=256))
        self.assertEqual(used, [16640, 16641])
        self.assertEqual(result["tap_idx"], 16641)
        self.assertEqual(result["node"], "n1")

    def test_create_gives_up_after_tap_conflict_retries(self):
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from sandbox_api.driver import SandboxSpec

        drv = FirecrackerDriver()
        calls: list[int] = []

        def agent(node, method, path, body=None, timeout=120):
            calls.append(1)
            raise fc.NodeAgentError("node-agent POST /vm/create → 409", 409,
                                    "tap_address_conflict")

        with (
            patch("sandbox_api.drivers.firecracker.db.get", return_value=None),
            patch("sandbox_api.drivers.firecracker.db.alloc_tap_idx", return_value=9),
            patch.object(drv, "_pick_node", return_value="n1"),
            patch.object(drv, "_agent", side_effect=agent),
        ):
            from sandbox_api.driver import GuestAddressConflict
            with self.assertRaises(GuestAddressConflict) as ctx:  # 类型化、可重试
                drv.create("sbx-tap2", SandboxSpec(image="min", cpu=1, mem_mib=256))
        self.assertEqual(ctx.exception.reason, "tap_address_conflict")
        self.assertEqual(len(calls), fc.TAP_CONFLICT_RETRIES + 1)

    def test_create_moves_off_node_with_unavailable_inventory(self):
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.driver import SandboxSpec

        drv = fc.FirecrackerDriver()
        picked: list[set] = []

        def pick(**kwargs):
            picked.append(set(kwargs["exclude"]))
            return "bad" if "bad" not in kwargs["exclude"] else "good"

        def agent(node, method, path, body=None, timeout=120):
            if path == "/vm/create" and node == "bad":
                raise fc.NodeAgentError("503", 503, "tap_inventory_unavailable")
            return {"state": "running", "ip": "172.18.0.2"}

        with (
            patch("sandbox_api.drivers.firecracker.db.get", return_value=None),
            patch("sandbox_api.drivers.firecracker.db.alloc_tap_idx", return_value=5),
            patch.object(drv, "_pick_node", side_effect=pick),
            patch.object(drv, "_agent", side_effect=agent),
        ):
            result = drv.create("sbx-inv", SandboxSpec(image="min", cpu=1, mem_mib=256))
        self.assertEqual(result["node"], "good")

    @mock_aws
    def test_resume_journals_target_before_request_and_reuses_it(self):
        _create_tables()
        from sandbox_api import db
        from sandbox_api.drivers import firecracker as fc

        drv = fc.FirecrackerDriver()
        db.put({"id": "sbx-pin", "tenant_id": "t", "state": "resuming",
                "driver": "firecracker", "node": "orig", "tap_idx": 9,
                "updated_at": db._utcnow()})
        order = []

        def agent(node, method, path, body=None, timeout=120):
            if path == "/vm/resume":
                order.append((node, db.get("sbx-pin").get("resume_target_node")))
                raise TimeoutError("ack lost")   # 非类型化:目标必须保持钉住
            return {"state": "running", "ip": "172.18.9.2"}

        picks = iter(["picked-1", "picked-2"])
        with (
            patch.object(drv, "_resume_node", side_effect=lambda p: next(picks)),
            patch.object(drv, "_agent", side_effect=agent),
        ):
            with self.assertRaises(TimeoutError):
                drv.resume("sbx-pin", {"tap_idx": 9, "node": "orig"})
            # journal 先于请求落库,且重试不会换节点(没有再调用 _resume_node)
            with self.assertRaises(TimeoutError):
                drv.resume("sbx-pin", {"tap_idx": 9, "node": "orig"})
        self.assertEqual(order, [("picked-1", "picked-1"), ("picked-1", "picked-1")])
        self.assertEqual(db.get("sbx-pin")["resume_target_node"], "picked-1")

        # 成功:返回的字段清掉钉子(调用方落库后围栏解除)
        with (
            patch.object(drv, "_agent", side_effect=lambda n, m, p, b=None, timeout=120: (
                {"restore_time_s": 0.1} if p == "/vm/resume" else {"ip": "172.18.9.2"})),
        ):
            fields = drv.resume("sbx-pin", {"tap_idx": 9, "node": "orig"})
        self.assertEqual((fields["node"], fields["resume_target_node"]), ("picked-1", ""))

    @mock_aws
    def test_typed_resume_failure_releases_the_pin(self):
        _create_tables()
        from sandbox_api import db
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.driver import GuestAddressConflict

        drv = fc.FirecrackerDriver()
        db.put({"id": "sbx-pin2", "tenant_id": "t", "state": "resuming",
                "driver": "firecracker", "node": "orig", "tap_idx": 9,
                "updated_at": db._utcnow()})
        with (
            patch.object(drv, "_resume_node", return_value="n1"),
            patch.object(drv, "_agent", side_effect=fc.NodeAgentError(
                "409", 409, "tap_address_conflict")),
        ):
            with self.assertRaises(GuestAddressConflict):
                drv.resume("sbx-pin2", {"tap_idx": 9, "node": "orig"})
        self.assertEqual(db.get("sbx-pin2").get("resume_target_node", ""), "")

    @mock_aws
    def test_resume_does_not_create_a_ghost_record(self):
        _create_tables()
        from sandbox_api import db
        from sandbox_api.drivers import firecracker as fc
        drv = fc.FirecrackerDriver()
        with (
            patch.object(drv, "_resume_node", return_value="n1"),
            patch.object(drv, "_agent", return_value={"ip": "1.2.3.4"}),
        ):
            with self.assertRaisesRegex(RuntimeError, "record is missing"):
                drv.resume("sbx-ghost", {"tap_idx": 9, "node": "orig"})
        self.assertIsNone(db.get("sbx-ghost"))        # 既没起 VM,也没凭空建行

    def test_destroy_unconfirmed_stop_is_never_swallowed(self):
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.driver import VmmStopUnconfirmed

        drv = fc.FirecrackerDriver()
        unconfirmed = fc.NodeAgentError("409", 409, "vmm_stop_unconfirmed")
        for call in (drv.destroy, drv.destroy_confirmed):   # legacy(best-effort)也不例外
            with patch.object(drv, "_agent", side_effect=unconfirmed), \
                    patch.object(fc.FirecrackerDriver, "_current_row", return_value={}):
                with self.assertRaises(VmmStopUnconfirmed):
                    call("sbx-x", {"node": "n1", "tap_idx": 5})
        # 其余失败:legacy 仍是 best-effort(节点挂了 / 沙盒不存在),confirmed 仍抛
        with patch.object(drv, "_agent", side_effect=OSError("node down")), \
                patch.object(fc.FirecrackerDriver, "_current_row", return_value={}), \
                patch("sandbox_api.drivers.firecracker.db.release_tap_idx"):
            drv.destroy("sbx-x", {"node": "n1", "tap_idx": 5})
            with self.assertRaises(OSError):
                drv.destroy_confirmed("sbx-x", {"node": "n1", "tap_idx": 5})

    @mock_aws
    def test_destroy_also_cleans_the_pinned_resume_target(self):
        _create_tables()
        from sandbox_api import db
        from sandbox_api.drivers import firecracker as fc
        drv = fc.FirecrackerDriver()
        db.put({"id": "sbx-t", "tenant_id": "t", "state": "creating",
                "driver": "firecracker", "node": "warm-node", "tap_idx": 9,
                "resume_target_node": "pinned-node", "updated_at": db._utcnow()})
        calls = []
        with patch.object(drv, "_agent", side_effect=lambda n, m, p, b=None, timeout=120:
                          calls.append((n, p)) or {"deleted": True}), \
                patch("sandbox_api.drivers.firecracker.db.release_tap_idx"):
            drv.destroy_confirmed("sbx-t", db.get("sbx-t"))
        self.assertEqual(calls, [("warm-node", "/vm/destroy"), ("pinned-node", "/vm/destroy")])

    @mock_aws
    def test_pin_is_a_conditional_write_on_an_existing_row(self):
        _create_tables()
        from sandbox_api import db
        self.assertEqual(db.pin_resume_target("nope", "n1"), "missing")
        self.assertIsNone(db.get("nope", consistent=True))        # 没凭空建行
        db.put({"id": "pin1", "tenant_id": "t", "state": "resuming", "updated_at": db._utcnow()})
        self.assertEqual(db.pin_resume_target("pin1", "n1"), "pinned")
        self.assertEqual(db.pin_resume_target("pin1", "n1"), "pinned")      # 同节点幂等
        self.assertEqual(db.pin_resume_target("pin1", "n2"), "conflict")    # 不覆盖未决钉子
        self.assertEqual(db.get("pin1", consistent=True)["resume_target_node"], "n1")
        self.assertFalse(db.clear_resume_target("pin1", "n2"))              # 只清自己钉的
        self.assertEqual(db.get("pin1", consistent=True)["resume_target_node"], "n1")
        self.assertTrue(db.clear_resume_target("pin1", "n1"))
        self.assertEqual(db.pin_resume_target("pin1", "n2"), "pinned")      # 清掉后才能重新钉

    @mock_aws
    def test_get_consistent_sends_consistent_read(self):
        _create_tables()
        from sandbox_api import db
        calls = []

        class Table:
            def get_item(self, **kw):
                calls.append(kw)
                return {}

        with patch.object(db, "_sb", return_value=Table()):
            db.get("x")
            db.get("x", consistent=True)
        self.assertNotIn("ConsistentRead", calls[0])
        self.assertIs(calls[1]["ConsistentRead"], True)

    @mock_aws
    def test_recovery_target_never_replaces_an_unresolved_pin(self):
        """一个 resume 应答丢了(钉在 n1);另一路要按 recovery_target_node=n2 resume:
        不能因为想去的目标不同就换节点 —— 只会发出一次 /vm/resume(到 n1)。"""
        _create_tables()
        from sandbox_api import db
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.driver import ResumeTargetPinned
        drv = fc.FirecrackerDriver()
        db.put({"id": "sbx-r1", "tenant_id": "t", "state": "resuming", "driver": "firecracker",
                "node": "orig", "tap_idx": 9, "updated_at": db._utcnow()})
        sent = []

        def agent(node, method, path, body=None, timeout=120):
            if path == "/vm/resume":
                sent.append(node)
                raise TimeoutError("ack lost")
            return {"ip": "172.18.9.2"}

        with patch.object(drv, "_agent", side_effect=agent), \
                patch.object(drv, "_resume_node", return_value="n1"):
            with self.assertRaises(TimeoutError):
                drv.resume("sbx-r1", {"tap_idx": 9, "node": "orig"})
            with self.assertRaises(ResumeTargetPinned):
                drv.resume("sbx-r1", {"tap_idx": 9, "node": "orig", "recovery_target_node": "n2"})
            # 同一目标的重试照常回到 n1
            with self.assertRaises(TimeoutError):
                drv.resume("sbx-r1", {"tap_idx": 9, "node": "orig", "recovery_target_node": "n1"})
        self.assertEqual(sent, ["n1", "n1"])
        self.assertEqual(db.get("sbx-r1", consistent=True)["resume_target_node"], "n1")

    @mock_aws
    def test_concurrent_resumers_cannot_pin_two_targets(self):
        _create_tables()
        from sandbox_api import db
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.driver import ResumeTargetPinned
        db.put({"id": "sbx-r2", "tenant_id": "t", "state": "resuming", "driver": "firecracker",
                "node": "orig", "tap_idx": 9, "updated_at": db._utcnow()})
        a, b = fc.FirecrackerDriver(), fc.FirecrackerDriver()
        stale_read = {"resume_target_node": ""}      # B 的读是陈旧的:看不到 A 已经钉了 n1
        sent = []

        def agent(node, method, path, body=None, timeout=120):
            if path == "/vm/resume":
                sent.append(node)
                raise TimeoutError("lost")
            return {}

        with patch.object(a, "_agent", side_effect=agent), patch.object(b, "_agent", side_effect=agent), \
                patch.object(a, "_resume_node", return_value="n1"), \
                patch.object(b, "_resume_node", return_value="n2"):
            with self.assertRaises(TimeoutError):
                a.resume("sbx-r2", {"tap_idx": 9, "node": "orig"})
            with patch.object(fc.FirecrackerDriver, "_journaled_resume_target",
                              return_value=stale_read["resume_target_node"]):
                with self.assertRaises(ResumeTargetPinned):     # 条件写拒绝覆盖
                    b.resume("sbx-r2", {"tap_idx": 9, "node": "orig"})
        self.assertEqual(sent, ["n1"])
        self.assertEqual(db.get("sbx-r2", consistent=True)["resume_target_node"], "n1")

    @mock_aws
    def test_typed_rollback_does_not_erase_a_newer_pin(self):
        _create_tables()
        from sandbox_api import db
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.driver import GuestAddressConflict
        drv = fc.FirecrackerDriver()
        db.put({"id": "sbx-r3", "tenant_id": "t", "state": "resuming", "driver": "firecracker",
                "node": "orig", "tap_idx": 9, "updated_at": db._utcnow()})

        def agent(node, method, path, body=None, timeout=120):
            db.force_update("sbx-r3", {"resume_target_node": "n9"})   # 别处已经钉了别的目标
            raise fc.NodeAgentError("409", 409, "tap_address_conflict")

        with patch.object(drv, "_agent", side_effect=agent), \
                patch.object(drv, "_resume_node", return_value="n1"):
            with self.assertRaises(GuestAddressConflict):
                drv.resume("sbx-r3", {"tap_idx": 9, "node": "orig"})
        self.assertEqual(db.get("sbx-r3", consistent=True)["resume_target_node"], "n9")

    def test_retry_cleanup_and_delete_use_strongly_consistent_reads(self):
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.warm_pool import WarmPool
        from sandbox_api.driver import SandboxSpec, ClaimUnconfirmed
        reads = []
        stale = {"id": "real-s", "warm_source_id": "warm-s"}                  # 陈旧:没有钉子
        fresh = {**stale, "resume_target_node": "pinned-node"}                # 强一致:有钉子
        warm = {"id": "warm-s", "pool": "protected", "node": "warm-node", "tap_idx": 9}

        def get(sid, consistent=False):
            reads.append((sid, consistent))
            if sid == "warm-s":
                return warm
            return fresh if consistent else stale

        destroyed = []

        class Driver:
            def resume(self, *a, **k):
                raise TimeoutError("lost ack")

            def get_runtime_state(self, *a, **k):
                return "unknown"

            def destroy_confirmed(self, sid, record):
                destroyed.append((sid, record["node"]))
                raise OSError("unreachable")

        with patch("sandbox_api.warm_pool.db.get", side_effect=get), \
                patch("sandbox_api.warm_pool.db.force_update"), \
                patch("sandbox_api.warm_pool.db.claim_warm_item", return_value="warm-s"):
            pool = WarmPool("firecracker", Driver())
            with self.assertRaises(ClaimUnconfirmed):
                pool.claim("real-s", SandboxSpec(image="min", cpu=1, mem_mib=256), pool="protected")
        # 清理选的是强一致读到的钉住节点,而不是陈旧读里缺失后退回的 warm 原节点
        self.assertEqual(destroyed, [("real-s", "pinned-node")])
        self.assertTrue(all(c for sid, c in reads if sid == "real-s"), reads)

        # driver 侧:重试 / DELETE 读钉子也必须是强一致
        seen = []
        with patch("sandbox_api.drivers.firecracker.db.get",
                   side_effect=lambda sid, consistent=False: seen.append(consistent) or {}):
            fc.FirecrackerDriver._journaled_resume_target("x")
        self.assertEqual(seen, [True])

    @mock_aws
    def test_legacy_suspend_unconfirmed_stop_is_typed_and_keeps_running(self):
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.drivers import firecracker as fc
        app._driver = fc.FirecrackerDriver()
        app._CRD_CONTROL_ENABLED = False
        db.put({"id": "sus1", "tenant_id": "t1", "state": "running", "driver": "firecracker",
                "node": "n1", "tap_idx": 5, "updated_at": db._utcnow()})
        with patch.object(app._driver, "_agent", side_effect=fc.NodeAgentError(
                "409", 409, "vmm_stop_unconfirmed")):
            code, body = app.suspend_sandbox("sus1")
        self.assertEqual((code, body["reason"], body["state"]), (409, "vmm_stop_unconfirmed", "running"))
        self.assertEqual(db.get("sus1")["state"], "running")

    def test_destroy_reads_pin_consistently_even_if_the_record_is_stale(self):
        from sandbox_api.drivers import firecracker as fc
        drv = fc.FirecrackerDriver()
        calls = []
        with patch.object(drv, "_agent", side_effect=lambda n, m, p, b=None, timeout=120:
                          calls.append(n) or {"deleted": True}), \
                patch.object(fc.FirecrackerDriver, "_current_row",
                             return_value={"node": "recorded-node", "resume_target_node": "pinned-node"}), \
                patch("sandbox_api.drivers.firecracker.db.release_tap_idx"):
            drv.destroy_confirmed("sbx-z", {"node": "recorded-node", "tap_idx": 5})  # 陈旧记录:无钉子
        self.assertEqual(calls, ["recorded-node", "pinned-node"])

    def test_pinned_conflict_during_warm_claim_fences_instead_of_requeueing(self):
        from sandbox_api.warm_pool import WarmPool
        from sandbox_api.driver import ClaimUnconfirmed, ResumeTargetPinned, SandboxSpec
        warm = {"id": "warm-p", "pool": "protected", "node": "wn", "tap_idx": 9}

        class Driver:
            destroyed = []

            def resume(self, *a, **k):
                raise ResumeTargetPinned()

            def destroy_confirmed(self, sid, record):
                self.destroyed.append(sid)

        updates = []
        driver = Driver()
        with patch("sandbox_api.warm_pool.db.get",
                   side_effect=lambda sid, consistent=False: warm if sid == "warm-p" else
                   {"id": "real-p", "warm_source_id": "warm-p", "resume_target_node": "n1"}), \
                patch("sandbox_api.warm_pool.db.force_update", side_effect=lambda *a, **k: updates.append(a)):
            pool = WarmPool("firecracker", driver)
            with self.assertRaises(ClaimUnconfirmed):
                pool.claim("real-p", SandboxSpec(image="min", cpu=1, mem_mib=256), pool="protected")
        self.assertEqual(driver.destroyed, [])           # 没清理、没放回、没丢弃
        self.assertFalse([u for u in updates if u[0] == "warm-p"])

    def _pinned_row_driver(self, pre_pinned: bool):
        from sandbox_api import db
        from sandbox_api.drivers import firecracker as fc
        drv = fc.FirecrackerDriver()
        db.put({"id": "sbx-cf", "tenant_id": "t", "state": "resuming", "driver": "firecracker",
                "node": "orig", "tap_idx": 9, "updated_at": db._utcnow()})
        if pre_pinned:
            db.pin_resume_target("sbx-cf", "n1")
        return drv, db, fc

    @mock_aws
    def test_typed_conflict_keeps_a_pin_it_did_not_write(self):
        """上次丢了应答留下的钉子:这次的地址冲突不证明"什么都没起",钉子必须保留。"""
        _create_tables()
        from sandbox_api.driver import GuestAddressConflict
        drv, db, fc = self._pinned_row_driver(pre_pinned=True)
        with patch.object(drv, "_agent", side_effect=fc.NodeAgentError("409", 409, "tap_address_conflict")):
            with self.assertRaises(GuestAddressConflict):
                drv.resume("sbx-cf", {"tap_idx": 9, "node": "orig"})
        self.assertEqual(db.get("sbx-cf", consistent=True)["resume_target_node"], "n1")

    @mock_aws
    def test_typed_conflict_releases_only_the_pin_this_call_wrote(self):
        _create_tables()
        from sandbox_api.driver import GuestAddressConflict
        drv, db, fc = self._pinned_row_driver(pre_pinned=False)
        with patch.object(drv, "_agent", side_effect=fc.NodeAgentError("409", 409, "tap_address_conflict")), \
                patch.object(drv, "_resume_node", return_value="n1"):
            with self.assertRaises(GuestAddressConflict):
                drv.resume("sbx-cf", {"tap_idx": 9, "node": "orig"})
        self.assertEqual(db.get("sbx-cf", consistent=True).get("resume_target_node", ""), "")

    @mock_aws
    def test_own_quarantine_conflict_never_releases_the_pin(self):
        _create_tables()
        from sandbox_api.driver import GuestAddressQuarantined
        drv, db, fc = self._pinned_row_driver(pre_pinned=False)
        with patch.object(drv, "_agent", side_effect=fc.NodeAgentError("409", 409, "tap_quarantined")), \
                patch.object(drv, "_resume_node", return_value="n1"):
            with self.assertRaises(GuestAddressQuarantined):
                drv.resume("sbx-cf", {"tap_idx": 9, "node": "orig"})
        self.assertEqual(db.get("sbx-cf", consistent=True)["resume_target_node"], "n1")

    @mock_aws
    def test_warm_claim_with_surviving_pin_confirms_destroy_instead_of_cold_create(self):
        _create_tables()
        from sandbox_api.warm_pool import WarmPool
        from sandbox_api.driver import ClaimUnconfirmed, GuestAddressQuarantined, SandboxSpec
        from sandbox_api import db
        db.put({"id": "real-q", "tenant_id": "t", "state": "creating", "driver": "firecracker",
                "pool": "protected", "updated_at": db._utcnow()})
        db.put({"id": "warm-q", "tenant_id": "__pool__", "state": "warm", "driver": "firecracker",
                "pool_state": "warm", "pool": "protected", "node": "10.0.0.10", "tap_idx": 9,
                "updated_at": db._utcnow()})
        db.pin_resume_target("real-q", "n1")

        class Driver:
            destroyed = []

            def resume(self, *a, **k):
                raise GuestAddressQuarantined()

            def destroy_confirmed(self, sid, record):
                self.destroyed.append((sid, record["node"]))
                raise OSError("unreachable")

        driver = Driver()
        with self.assertRaises(ClaimUnconfirmed):
            WarmPool("firecracker", driver).claim(
                "real-q", SandboxSpec(image="min", cpu=1, mem_mib=256), pool="protected")
        self.assertEqual(driver.destroyed, [("real-q", "n1")])      # 没跳过确认销毁
        self.assertEqual(db.get("real-q", consistent=True)["resume_target_node"], "n1")
        self.assertEqual(db.get("real-q")["warm_source_id"], "warm-q")

    @mock_aws
    def test_destroy_derives_targets_and_ack_policy_from_the_current_row(self):
        """传进来的 record 是陈旧的(没有钉子);当前整行有钉子 → 必须逐节点确认,
        不可达的钉住目标不能被 legacy best-effort 吞掉,journal 也不能被删。"""
        _create_tables()
        from sandbox_api import db
        from sandbox_api.drivers import firecracker as fc
        drv = fc.FirecrackerDriver()
        db.put({"id": "sbx-ack", "tenant_id": "t", "state": "creating", "driver": "firecracker",
                "node": "warm-node", "tap_idx": 9, "warm_source_id": "warm-ack",
                "resume_target_node": "pinned", "updated_at": db._utcnow()})
        stale = {"id": "sbx-ack", "node": "warm-node", "tap_idx": 9, "state": "creating"}
        seen = []

        def agent(node, method, path, body=None, timeout=120):
            seen.append(node)
            if node == "pinned":
                raise OSError("unreachable")
            return {"deleted": True}

        with patch.object(drv, "_agent", side_effect=agent):
            with self.assertRaises(OSError):                       # legacy destroy 也要报错
                drv.destroy("sbx-ack", stale)
        self.assertEqual(seen, ["warm-node", "pinned"])
        row = db.get("sbx-ack", consistent=True)
        self.assertEqual((row["warm_source_id"], row["resume_target_node"]), ("warm-ack", "pinned"))

    @mock_aws
    def test_legacy_delete_rereads_the_row_under_the_lease_and_keeps_the_journal(self):
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.drivers import firecracker as fc
        app._driver = fc.FirecrackerDriver()
        app._CRD_CONTROL_ENABLED = False
        db.put({"id": "del-j", "tenant_id": "t1", "state": "creating", "driver": "firecracker",
                "node": "warm-node", "tap_idx": 9, "warm_source_id": "warm-j",
                "resume_target_node": "pinned", "updated_at": db._utcnow()})
        real_get = db.get
        calls = []

        def get(sid, consistent=False):
            row = real_get(sid, consistent=consistent)
            calls.append(consistent)
            if row and not consistent:                       # 第一次(无租约、最终一致)读到陈旧行
                row = {k: v for k, v in row.items() if k not in ("resume_target_node", "warm_source_id")}
            return row

        with patch("sandbox_api.app.db.get", side_effect=get), \
                patch.object(app._driver, "_agent", side_effect=OSError("pinned node unreachable")):
            code, body = app.destroy_sandbox("del-j")
        self.assertEqual(code, 503)
        self.assertIn(True, calls)
        row = db.get("del-j", consistent=True)
        self.assertIsNotNone(row)                                       # 记录没删
        self.assertEqual((row["warm_source_id"], row["resume_target_node"]), ("warm-j", "pinned"))

    @mock_aws
    def test_pin_is_never_released_by_a_dead_host_guess(self):
        """连不上 / 心跳缺失都不是"VM 已消失"的证据:钉子保持,resume 仍然回到同一节点。"""
        _create_tables()
        from sandbox_api import db
        from sandbox_api.drivers import firecracker as fc
        drv = fc.FirecrackerDriver()
        db.put({"id": "sbx-d", "tenant_id": "t", "state": "resuming", "driver": "firecracker",
                "node": "orig", "tap_idx": 9, "resume_target_node": "10.0.0.99",
                "updated_at": db._utcnow()})
        seen = []

        def agent(node, method, path, body=None, timeout=120):
            if path == "/vm/resume":
                seen.append(node)
                raise OSError("unreachable")
            return {"ip": "172.18.9.2"}

        with (patch.object(drv, "_agent", side_effect=agent),
              patch.object(drv, "_active_nodes_from_registry",
                           return_value=[("10.0.0.5", 1, "protected", "")]),  # 它不在注册表
              patch.object(drv, "_resume_node", return_value="10.0.0.5") as pick):
            with self.assertRaises(OSError):
                drv.resume("sbx-d", {"tap_idx": 9, "node": "orig"})
        self.assertEqual(seen, ["10.0.0.99"])
        pick.assert_not_called()

    @mock_aws
    def test_legacy_delete_of_journaled_sandbox_requires_ack_and_cleans_warm_source(self):
        _create_tables()
        from sandbox_api import db
        from sandbox_api.drivers import firecracker as fc
        drv = fc.FirecrackerDriver()
        db.put({"id": "real-j", "tenant_id": "t", "state": "creating", "driver": "firecracker",
                "node": "warm-node", "tap_idx": 9, "warm_source_id": "warm-j",
                "resume_target_node": "pinned", "updated_at": db._utcnow()})
        db.put({"id": "warm-j", "tenant_id": "__pool__", "state": "warm",
                "pool_state": "claimed", "driver": "firecracker", "updated_at": db._utcnow()})
        # 目标节点连不上:legacy best-effort 在这里不适用,必须报错、保留一切
        with patch.object(drv, "_agent", side_effect=OSError("unreachable")):
            with self.assertRaises(OSError):
                drv.destroy("real-j", db.get("real-j"))
        self.assertEqual(db.get("warm-j")["pool_state"], "claimed")
        with patch.object(drv, "_agent", return_value={"deleted": True}), \
                patch("sandbox_api.drivers.firecracker.db.release_tap_idx"):
            drv.destroy("real-j", db.get("real-j"))
        self.assertEqual(db.get("warm-j")["pool_state"], "discard_pending")

    @mock_aws
    def test_legacy_delete_keeps_record_when_stop_unconfirmed(self):
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.drivers import firecracker as fc
        app._driver = fc.FirecrackerDriver()
        app._CRD_CONTROL_ENABLED = False
        db.put({"id": "del1", "tenant_id": "t1", "state": "running",
                "driver": "firecracker", "node": "n1", "tap_idx": 5,
                "updated_at": db._utcnow()})
        with patch.object(app._driver, "_agent", side_effect=fc.NodeAgentError(
                "409", 409, "vmm_stop_unconfirmed")):
            code, body = app.destroy_sandbox("del1")
        self.assertEqual((code, body["reason"]), (409, "vmm_stop_unconfirmed"))
        rec = db.get("del1")
        self.assertIsNotNone(rec)                       # 没删记录
        self.assertEqual(rec["state"], "running")       # 状态还原,可重试 DELETE
        # 之后确认已停 → 正常删除
        with patch.object(app._driver, "_agent", return_value={"deleted": True}), \
                patch("sandbox_api.drivers.firecracker.db.release_tap_idx"):
            code, _ = app.destroy_sandbox("del1")
        self.assertEqual(code, 200)
        self.assertIsNone(db.get("del1"))

    def test_single_node_inventory_failure_stays_typed(self):
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.driver import NodeInventoryUnavailable, SandboxSpec

        drv = fc.FirecrackerDriver()

        def pick(**kwargs):
            if kwargs["exclude"]:
                raise RuntimeError("no schedulable node: vcpu_capacity_exceeded")
            return "only"

        with (
            patch("sandbox_api.drivers.firecracker.db.get", return_value=None),
            patch("sandbox_api.drivers.firecracker.db.alloc_tap_idx", return_value=5),
            patch.object(drv, "_pick_node", side_effect=pick),
            patch.object(drv, "_agent", side_effect=fc.NodeAgentError(
                "503", 503, "tap_inventory_unavailable")),
        ):
            with self.assertRaises(NodeInventoryUnavailable):
                drv.create("sbx-one", SandboxSpec(image="min", cpu=1, mem_mib=256))

    def test_resume_inventory_and_busy_are_typed_retryable(self):
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.driver import (
            NodeInventoryUnavailable, NodeSandboxBusy, RetryableNodeError)

        drv = fc.FirecrackerDriver()
        for status, reason, cls in ((503, "tap_inventory_unavailable", NodeInventoryUnavailable),
                                    (409, "sandbox_busy", NodeSandboxBusy)):
            with (
                patch.object(drv, "_resume_node", return_value="n1"),
                patch.object(drv, "_agent", side_effect=fc.NodeAgentError("x", status, reason)),
                patch.object(fc.FirecrackerDriver, "_journaled_resume_target", return_value=""),
                patch.object(fc.FirecrackerDriver, "_journal_resume_target"),
                patch("sandbox_api.drivers.firecracker.db.clear_resume_target"),
            ):
                with self.assertRaises(cls) as ctx:
                    drv.resume("sbx-r", {"tap_idx": 3, "node": "n1"})
            self.assertIsInstance(ctx.exception, RetryableNodeError)
            self.assertEqual(ctx.exception.http_status, status)

    def test_tap_conflict_match_is_exact(self):
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from sandbox_api.driver import SandboxSpec

        drv = FirecrackerDriver()
        calls: list[int] = []

        def agent(node, method, path, body=None, timeout=120):
            calls.append(1)
            # 文案里带同名字符串但 status/reason 不匹配:不得当成地址冲突重试
            raise fc.NodeAgentError("500: tap_address_conflict", 500, "")

        with (
            patch("sandbox_api.drivers.firecracker.db.get", return_value=None),
            patch("sandbox_api.drivers.firecracker.db.alloc_tap_idx", return_value=9),
            patch.object(drv, "_pick_node", return_value="n1"),
            patch.object(drv, "_agent", side_effect=agent),
        ):
            with self.assertRaises(fc.NodeAgentError):
                drv.create("sbx-tap3", SandboxSpec(image="min", cpu=1, mem_mib=256))
        self.assertEqual(len(calls), 1)

    def test_agent_http_error_is_typed(self):
        import io
        import urllib.error
        from sandbox_api.drivers import firecracker as fc

        err = urllib.error.HTTPError(
            "http://n1:8002/vm/resume", 409, "Conflict", {},
            io.BytesIO(b'{"error": "x", "reason": "tap_address_conflict"}'))
        drv = fc.FirecrackerDriver()
        with (
            patch("sandbox_api.drivers.firecracker.node_agent_auth.signed_headers",
                  return_value={}),
            patch("sandbox_api.drivers.firecracker.urllib.request.urlopen",
                  side_effect=err),
        ):
            with self.assertRaises(fc.NodeAgentError) as ctx:
                drv._agent("n1", "POST", "/vm/resume", {})
        self.assertEqual((ctx.exception.status, ctx.exception.reason),
                         (409, "tap_address_conflict"))

    def test_resume_tap_conflict_becomes_guest_address_conflict(self):
        from sandbox_api.drivers import firecracker as fc
        from sandbox_api.driver import GuestAddressConflict

        drv = fc.FirecrackerDriver()

        def agent(node, method, path, body=None, timeout=120):
            raise fc.NodeAgentError(
                'node-agent POST /vm/resume → 409: {"detail": "victim-sid"}', 409,
                "tap_address_conflict")

        with (
            patch.object(drv, "_resume_node", return_value="n1"),
            patch.object(drv, "_agent", side_effect=agent),
            patch.object(fc.FirecrackerDriver, "_journaled_resume_target", return_value=""),
            patch.object(fc.FirecrackerDriver, "_journal_resume_target"),
                patch("sandbox_api.drivers.firecracker.db.clear_resume_target"),
        ):
            with self.assertRaises(GuestAddressConflict) as ctx:
                drv.resume("sbx-r", {"tap_idx": 300, "node": "n1"})
        self.assertNotIn("victim-sid", str(ctx.exception))

    @mock_aws
    def test_api_create_retryable_error_is_typed_and_not_failed(self):
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.driver import GuestAddressConflict
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        app._driver = FirecrackerDriver()
        orig_claim = app._warm_pool.claim
        app._warm_pool.claim = lambda *a, **k: False
        try:
            with patch.object(app._driver, "create", side_effect=GuestAddressConflict()):
                code, body = app.create_sandbox({"image": "t"}, caller_tenant="t1")
        finally:
            app._warm_pool.claim = orig_claim
        self.assertEqual((code, body["reason"]), (409, "tap_address_conflict"))
        self.assertEqual(db.list_by_states(["failed"]), [])

    @mock_aws
    def test_api_resume_inventory_unavailable_is_503_and_resumable(self):
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.driver import NodeInventoryUnavailable
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        app._driver = FirecrackerDriver()
        cf = app._driver.create("ri1", __import__("sandbox_api.driver", fromlist=["SandboxSpec"]).SandboxSpec(image="t", cpu=1, mem_mib=256))
        db.put({"id": "ri1", "tenant_id": "t1", "state": "suspended",
                "driver": "firecracker", **cf, "updated_at": db._utcnow()})
        with patch.object(app._driver, "resume", side_effect=NodeInventoryUnavailable()):
            code, body = app.resume_sandbox("ri1")
        self.assertEqual((code, body["reason"]), (503, "tap_inventory_unavailable"))
        self.assertEqual(db.get("ri1")["state"], "suspended")

    @mock_aws
    def test_api_resume_conflict_keeps_state_and_returns_409(self):
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.driver import GuestAddressConflict
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        app._driver = FirecrackerDriver()
        cf = app._driver.create("rc1", __import__("sandbox_api.driver", fromlist=["SandboxSpec"]).SandboxSpec(image="t", cpu=1, mem_mib=256))
        db.put({"id": "rc1", "tenant_id": "t1", "state": "slept",
                "driver": "firecracker", **cf,
                "updated_at": db._utcnow()})
        with patch.object(app._driver, "resume", side_effect=GuestAddressConflict()):
            code, body = app.resume_sandbox("rc1")
        self.assertEqual(code, 409)
        self.assertEqual(body["reason"], "tap_address_conflict")
        self.assertEqual(db.get("rc1")["state"], "slept")
        code, body = app.resume_sandbox("rc1")
        self.assertEqual(code, 200, body)
        self.assertEqual(db.get("rc1")["state"], "running")

    @mock_aws
    def test_suspend_and_resume(self):
        _create_tables()
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from sandbox_api.driver import SandboxSpec
        drv  = FirecrackerDriver()
        spec = SandboxSpec(image="test:img", cpu=2, mem_mib=512)

        cf = drv.create("sbx-test2", spec)
        record = {**cf, "id": "sbx-test2", "state": "running"}
        from sandbox_api import db as _db
        _db.put({"id": "sbx-test2", "tenant_id": "t", "state": "running",
                 "driver": "firecracker", "updated_at": _db._utcnow()})  # 真实调用方总有记录

        snap = drv.suspend("sbx-test2", record)
        # 方案C:快照落节点持久状态 EBS,不传 S3;返回 snapshot_type 而非 snapshot_s3。
        self.assertIn("snapshot_type", snap)
        self.assertIn("snapshot_create_time_s", snap)

        record["state"] = "suspended"
        resumed = drv.resume("sbx-test2", record)
        self.assertIn("node", resumed)
        self.assertIn("guest_ip", resumed)

    @mock_aws
    def test_capabilities(self):
        _create_tables()
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        caps = FirecrackerDriver().capabilities()
        self.assertTrue(caps.suspend_resume)
        self.assertTrue(caps.warm_pool)

    @mock_aws
    def test_exec(self):
        _create_tables()
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from sandbox_api.driver import SandboxSpec
        drv = FirecrackerDriver()
        cf  = drv.create("sbx-exec", SandboxSpec(image="t", cpu=1, mem_mib=256))
        rc, out, err = drv.exec("sbx-exec", cf, "echo hello")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "hello")


class TestAPIEndToEnd(unittest.TestCase):
    """app.py HTTP API 端到端测试(内嵌 ThreadingHTTPServer)。"""

    def _call(self, port: int, method: str, path: str,
              body: dict | None = None,
              api_key: str | None = None) -> tuple[int, dict]:
        url  = f"http://127.0.0.1:{port}{path}"
        data = json.dumps(body).encode() if body else None
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req  = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def _start_api(self, driver) -> tuple[object, int]:
        from sandbox_api import app as app_module
        from sandbox_api.warm_pool import WarmPool
        from http.server import ThreadingHTTPServer
        app_module._driver = driver
        # 测试期间禁用 warm pool 后台 loop(避免并发干扰)
        app_module._warm_pool = WarmPool.__new__(WarmPool)
        app_module._warm_pool._driver_name = "firecracker"
        app_module._warm_pool._driver = driver
        app_module._warm_pool._lock = threading.Lock()
        # 重写 claim 使其永远返回 False(走冷建路径)
        app_module._warm_pool.claim = lambda *a, **kw: False
        app_module._warm_pool.start_replenish_loop = lambda: None

        srv  = ThreadingHTTPServer(("127.0.0.1", 0), app_module.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        time.sleep(0.1)  # nosemgrep: arbitrary-sleep -- 测试:等后台 HTTP server 线程绑定端口
        return srv, port

    @mock_aws
    def test_full_lifecycle(self):
        _create_tables()
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        srv, port = self._start_api(FirecrackerDriver())

        try:
            c = lambda m, p, b=None: self._call(port, m, p, b)

            # GET / → 服务 info
            code, body = c("GET", "/")
            self.assertEqual(code, 200)
            self.assertIn("endpoints", body)

            # GET /capabilities
            code, body = c("GET", "/capabilities")
            self.assertEqual(code, 200)
            self.assertTrue(body["suspend_resume"])

            # POST /sandboxes → create
            code, body = c("POST", "/sandboxes", {
                "image": "test:latest", "cpu": 2, "mem_mib": 512,
                "tenant_id": "t1",
                "services": [{"port": 8080}],
            })
            self.assertEqual(code, 201)
            sid = body["id"]
            self.assertEqual(body["state"], "running")

            # GET /sandboxes/{id}
            code, body = c("GET", f"/sandboxes/{sid}")
            self.assertEqual(code, 200)
            self.assertEqual(body["id"], sid)

            # GET /sandboxes?tenant_id=t1
            code, body = c("GET", "/sandboxes?tenant_id=t1")
            self.assertEqual(code, 200)
            ids = [s["id"] for s in body["sandboxes"]]
            self.assertIn(sid, ids)

            # GET /sandboxes/{id}/wait?state=running
            code, body = c("GET", f"/sandboxes/{sid}/wait?state=running&timeout=5")
            self.assertEqual(code, 200)
            self.assertEqual(body["state"], "running")

            # GET /sandboxes/{id}/locate
            code, body = c("GET", f"/sandboxes/{sid}/locate")
            self.assertEqual(code, 200)
            self.assertIn("runtime_state", body)

            # POST /sandboxes/{id}/exec
            code, body = c("POST", f"/sandboxes/{sid}/exec", {"cmd": "echo hi"})
            self.assertEqual(code, 200)
            self.assertEqual(body["rc"], 0)

            # POST /sandboxes/{id}/suspend
            code, body = c("POST", f"/sandboxes/{sid}/suspend")
            self.assertEqual(code, 200)
            self.assertEqual(body["state"], "suspended")
            # 方案C:快照落节点持久状态 EBS,不传 S3;返回体含 snapshot_type。
            self.assertIn("snapshot_type", body)

            # POST /sandboxes/{id}/resume
            code, body = c("POST", f"/sandboxes/{sid}/resume")
            self.assertEqual(code, 200)
            self.assertEqual(body["state"], "running")
            self.assertIn("resume_queue_wait_s", body)

            # DELETE /sandboxes/{id}
            code, body = c("DELETE", f"/sandboxes/{sid}")
            self.assertEqual(code, 200)
            self.assertTrue(body["deleted"])

            # 删除后 GET → 404
            code, _ = c("GET", f"/sandboxes/{sid}")
            self.assertEqual(code, 404)

            # 指标标签使用归一化 route，不能泄露 sandbox id。
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/metrics", timeout=5
            ) as response:
                metrics = response.read().decode()
            self.assertIn("http_requests_total", metrics)
            self.assertNotIn(sid, metrics)

            # 控制面生成的 request id 会返回客户端并透传到 node-agent。
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/capabilities",
                headers={"X-Request-ID": "test-correlation-id"},
            )
            with urllib.request.urlopen(req, timeout=5) as response:
                self.assertEqual(
                    response.headers["X-Request-ID"], "test-correlation-id"
                )
            self.assertTrue(any(_AgentStub.request_ids))
            self.assertTrue(any(_AgentStub.traceparents))

        finally:
            srv.shutdown()

    @mock_aws
    def test_idempotency(self):
        _create_tables()
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        srv, port = self._start_api(FirecrackerDriver())
        try:
            body1_req = {"image": "t", "cpu": 1, "mem_mib": 256,
                         "tenant_id": "t1", "idempotency_key": "key-xyz"}
            code1, r1 = self._call(port, "POST", "/sandboxes", body1_req)
            code2, r2 = self._call(port, "POST", "/sandboxes", body1_req)
            self.assertIn(code1, (200, 201))
            self.assertEqual(code2, 200)
            self.assertEqual(r1["id"], r2["id"])
        finally:
            srv.shutdown()

class TestAdminAggregates(unittest.TestCase):
    """portal Dashboard 用的只读聚合 endpoint(/admin/*)。"""

    def _call(self, port, method, path, body=None, api_key=None):
        url  = f"http://127.0.0.1:{port}{path}"
        data = json.dumps(body).encode() if body else None
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def _start_api(self):
        from sandbox_api import app as app_module
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from http.server import ThreadingHTTPServer
        app_module._driver = FirecrackerDriver()
        app_module._warm_pool.claim = lambda *a, **kw: False
        srv  = ThreadingHTTPServer(("127.0.0.1", 0), app_module.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        time.sleep(0.1)  # nosemgrep: arbitrary-sleep -- 测试:等后台 HTTP server 线程绑定端口
        return srv, port

    @mock_aws
    def test_admin_views(self):
        _create_tables()
        from sandbox_api import db
        # 跨租户造数据:两个不同 tenant 的沙盒 + 一个暖池 + 节点心跳 + 事件
        db.put({"id": "s1", "tenant_id": "t1", "state": "running",
                "driver": "firecracker", "updated_at": db._utcnow()})
        db.put({"id": "s2", "tenant_id": "t2", "state": "suspended",
                "driver": "firecracker", "updated_at": db._utcnow()})
        db.put({"id": "w1", "tenant_id": "__pool__", "state": "warm",
                "driver": "firecracker", "pool_state": "warm",
                "updated_at": db._utcnow()})
        db.heartbeat_node("nodeA", "10.0.1.5", 90000, 2)
        db.write_event("s1", "created", "creating")

        srv, port = self._start_api()
        try:
            # /admin/sandboxes:跨租户全部可见(单租户 GET /sandboxes 做不到)
            code, body = self._call(port, "GET", "/admin/sandboxes")
            self.assertEqual(code, 200)
            self.assertEqual({s["id"] for s in body["sandboxes"]}, {"s1", "s2", "w1"})

            # /admin/nodes
            code, body = self._call(port, "GET", "/admin/nodes")
            self.assertEqual(code, 200)
            self.assertEqual(body["nodes"][0]["node_id"], "nodeA")

            # /admin/stats:计数 + 内存 + 暖池水位
            code, body = self._call(port, "GET", "/admin/stats")
            self.assertEqual(code, 200)
            self.assertEqual(body["total_sandboxes"], 3)
            self.assertEqual(body["by_state"]["running"], 1)
            self.assertEqual(body["node_count"], 1)
            self.assertEqual(body["cluster_free_mem_mib"], 90000)
            self.assertEqual(body["warm_pool"], 1)

            # /admin/events
            code, body = self._call(port, "GET", "/admin/events?id=s1")
            self.assertEqual(code, 200)
            self.assertEqual(body["events"][0]["event"], "created")
        finally:
            srv.shutdown()

    @mock_aws
    def test_admin_cluster(self):
        _create_tables()
        import sandbox_api.app as app_module
        app_module.NLB_HOSTNAME = "test-nlb.elb.amazonaws.com"
        app_module.EXPOSE_TOKEN = "sekret"
        try:
            srv, port = self._start_api()
            try:
                code, body = self._call(port, "GET", "/admin/cluster")
                self.assertEqual(code, 200)
                self.assertEqual(body["nlb_hostname"], "test-nlb.elb.amazonaws.com")
                self.assertEqual(body["proxy_base"], "http://test-nlb.elb.amazonaws.com")
                # 新增字段:任意端口模式 + 端口暴露 token
                self.assertIn("allow_all_ports", body)
                self.assertTrue(body["expose_auth"])
                self.assertNotIn("sekret", json.dumps(body))   # 集群 token 不再下发(Continuum #7)
            finally:
                srv.shutdown()
        finally:
            app_module.NLB_HOSTNAME = ""
            app_module.EXPOSE_TOKEN = ""

    @mock_aws
    def test_proxy_requires_token_when_set(self):
        """EXPOSE_TOKEN 非空且预览未完全隔离 → /s/ 一律 403(隔离 origin 下的 401/放行见 TestPreviewIsolation)。"""
        _create_tables()
        import sandbox_api.app as app_module
        from sandbox_api import db
        db.put({"id": "tk1", "tenant_id": "t", "state": "running",
                "driver": "firecracker", "node": "127.0.0.1",
                "services": [{"port": 9}], "updated_at": db._utcnow()})
        app_module.EXPOSE_TOKEN = "sekret"
        try:
            srv, port = self._start_api()
            try:
                # 共享 origin 上不支持预览鉴权:明确拒绝并指向隔离部署(Continuum #7)
                code, body = self._call(port, "GET", "/s/tk1/9/")
                self.assertEqual(code, 403)
                self.assertEqual(body["error"], "preview_auth_requires_isolated_origin")
                self.assertIn("PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX", body["hint"])
                code, _ = self._call(port, "GET", "/s/tk1/9/?token=wrong")
                self.assertEqual(code, 403)
            finally:
                srv.shutdown()
        finally:
            app_module.EXPOSE_TOKEN = ""

    @mock_aws
    def test_gateway_proxy_signs_and_drops_client_agent_headers(self):
        """/s/ 网关转发到 node-agent 时由控制面签名;客户端伪造的 X-Sbx-Agent-* 头被丢弃。"""
        _create_tables()
        from sandbox_api import db
        db.put({"id": "px9", "tenant_id": "t", "state": "running",
                "driver": "firecracker", "node": f"127.0.0.1:{_STUB_PORT}",
                "services": [{"port": 80}], "updated_at": db._utcnow()})
        _AgentStub.calls.clear()
        _AgentStub.unsigned.clear()
        srv, port = self._start_api()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/s/px9/80/hello?q=1",
                headers={"X-Sbx-Agent-Signature": "v1=" + "0" * 64,
                         "X-Sbx-Agent-Nonce": "forged-nonce-forged-nonce"})
            try:
                urllib.request.urlopen(req, timeout=10).read()
            except urllib.error.HTTPError:
                pass  # stub 对 /proxy/ 回 404,只关心它收到的签名
        finally:
            srv.shutdown()
        proxied = [c[1] for c in _AgentStub.calls if c[1].startswith("/proxy/px9/80/")]
        self.assertEqual(proxied, ["/proxy/px9/80/hello?q=1"])
        self.assertEqual(_AgentStub.unsigned, [])

    @mock_aws
    def test_admin_requires_admin_key(self):
        _create_tables()
        import sandbox_api.app as app_module
        app_module._API_KEYS = {"tenant-key"}
        app_module._KEY_TENANT = {"tenant-key": "t1"}  # 非 default → 非 admin
        app_module._ALLOW_UNAUTH = False
        try:
            srv, port = self._start_api()
            try:
                # 非 admin key → 403
                code, _ = self._call(port, "GET", "/admin/sandboxes", api_key="tenant-key")
                self.assertEqual(code, 403)
            finally:
                srv.shutdown()
        finally:
            app_module._API_KEYS = set()
            app_module._KEY_TENANT = {}
            app_module._ALLOW_UNAUTH = True


class _HostileGuest(BaseHTTPRequestHandler):
    """模拟恶意 guest 服务:回一堆想跨沙盒生效的响应头;记录收到的 (path, Cookie, Authorization)。"""
    seen: list[tuple[str, str | None]] = []
    auth_seen: list[str | None] = []
    hdrs_seen: list[dict[str, str]] = []   # 每个请求收到的全部头(小写名)

    def log_message(self, *_): pass

    def do_GET(self):
        _HostileGuest.seen.append((self.path, self.headers.get("Cookie")))
        _HostileGuest.auth_seen.append(self.headers.get("Authorization"))
        _HostileGuest.hdrs_seen.append({k.lower(): v for k, v in self.headers.items()})
        body = b"<h1>guest</h1>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Set-Cookie", "sess=1; Path=/; Domain=evil.example; HttpOnly")
        self.send_header("Set-Cookie", "deep=2; Path=/s/hx1/80/app")
        self.send_header("Set-Cookie", "rel=3; Path=/app")
        self.send_header("Set-Cookie", "__Host-h=4; Path=/; Secure")
        self.send_header("Set-Cookie", "sbx_token=forged; Path=/")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Service-Worker-Allowed", "/")
        self.send_header("X-Evil", "1")
        self.send_header("Content-Security-Policy", "img-src 'self'")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


_WS_SEEN: list[bytes] = []   # WS guest 收到的握手请求头


def _start_hostile_ws_guest() -> tuple[socket.socket, int]:
    """原始 socket:对任何请求回带恶意头的 101,随后发几个字节模拟 WebSocket 帧。"""
    ls = socket.socket()
    ls.bind(("127.0.0.1", 0))
    ls.listen(8)

    def serve():
        while True:
            try:
                c, _ = ls.accept()
            except OSError:
                return
            buf = b""
            while b"\r\n\r\n" not in buf:
                d = c.recv(4096)
                if not d:
                    break
                buf += d
            _WS_SEEN.append(buf)
            import base64 as _b64m, hashlib as _hl
            key = ""
            for ln in buf.decode("latin-1").split("\r\n")[1:]:
                k, _, v = ln.partition(":")
                if k.strip().lower() == "sec-websocket-key":
                    key = v.strip()
            accept = _b64m.b64encode(_hl.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
            if b"/deny" in buf.split(b"\r\n", 1)[0]:
                c.sendall(b"HTTP/1.1 403 Forbidden\r\nSet-Cookie: x=1; Path=/\r\n"
                          b"Content-Length: 4\r\n\r\nguest")
                c.close()
                continue
            if b"/cont" in buf.split(b"\r\n", 1)[0]:
                # 先回 1xx 临时响应,企图把未过滤的头块藏在后面
                c.sendall(b"HTTP/1.1 100 Continue\r\nX-A: 1\r\n\r\n")
            c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                      b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n"
                      b"Set-Cookie: ws=1; Path=/; Domain=evil.example\r\n"
                      b"X-Evil: 1\nSet-Cookie: smuggled=1\r\n\r\nFRAME")
            c.close()
    threading.Thread(target=serve, daemon=True).start()
    return ls, ls.getsockname()[1]


def _status(raw: bytes) -> int:
    return int(raw.split(b" ", 2)[1]) if raw.startswith(b"HTTP/") else 0


class TestPreviewIsolation(unittest.TestCase):
    """Continuum #7:预览反代不原样转发 guest 响应头,Set-Cookie 收窄+命名空间,附隔离头,
    预览凭证只用绑定 (sid, port) 的短期能力,可选每沙盒 origin。

    这里是 HTTP 层(手写 Cookie / 握手头)的覆盖;浏览器侧行为(opaque origin 下 Lax Cookie
    是否随子资源/WS 发出、Clear-Site-Data 与 service worker 注销、PSL 下父域 Cookie 被拒)
    需要真实浏览器验证,见 docs/deploy.md。"""

    @classmethod
    def setUpClass(cls):
        cls.guest = HTTPServer(("127.0.0.1", 0), _HostileGuest)
        threading.Thread(target=cls.guest.serve_forever, daemon=True).start()
        cls.ws_sock, cls.ws_port = _start_hostile_ws_guest()

    @classmethod
    def tearDownClass(cls):
        cls.guest.shutdown()
        cls.ws_sock.close()

    def setUp(self):
        import sandbox_api.app as app_module
        from http.server import ThreadingHTTPServer
        self.app = app_module
        self._saved = (app_module.PREVIEW_DOMAIN, app_module.PREVIEW_SCHEME,
                       app_module.PREVIEW_CSP, app_module.EXPOSE_TOKEN,
                       app_module.PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX)
        self.upstream = f"127.0.0.1:{self.guest.server_address[1]}"
        self.resolved: list[tuple[str, int]] = []

        def resolve(sid, port):
            self.resolved.append((sid, port))
            return 200, self.upstream, f"/proxy/{sid}/{port}"
        p = patch.object(app_module, "resolve_proxy_target", resolve)
        p.start()
        self.addCleanup(p.stop)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), app_module.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        (self.app.PREVIEW_DOMAIN, self.app.PREVIEW_SCHEME, self.app.PREVIEW_CSP,
         self.app.EXPOSE_TOKEN, self.app.PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX) = self._saved

    def _isolated(self):
        self.app.PREVIEW_DOMAIN = "preview.test"
        self.app.PREVIEW_SCHEME = "https"
        self.app.PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX = True

    def _cap(self, sid="hx1", port=80):
        return self.app.issue_preview_cap(sid, port)[0]

    def _get(self, path, host=None, headers=None):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = dict(headers or {})
        if host:
            h["Host"] = host
        conn.request("GET", path, headers=h)
        r = conn.getresponse()
        r.body = r.read()
        conn.close()
        return r

    def _ws(self, path: str, host: str = "x", extra: str = "") -> bytes:
        self.upstream = f"127.0.0.1:{self.ws_port}"
        c = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        c.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: Upgrade\r\n"
                  f"Upgrade: websocket\r\nSec-WebSocket-Key: k\r\n{extra}\r\n".encode())
        data = b""
        while True:
            d = c.recv(65536)
            if not d:
                break
            data += d
        c.close()
        return data

    # ---------- 响应头 / Cookie ----------

    def test_shared_origin_filters_guest_headers(self):
        r = self._get("/s/hx1/80/")
        self.assertEqual(r.status, 200)
        for h in ("X-Evil", "Access-Control-Allow-Origin", "Service-Worker-Allowed"):
            self.assertIsNone(r.getheader(h), h)
        cookies = r.msg.get_all("Set-Cookie")
        # 名字加本沙盒命名空间,Path 收窄/映射到本沙盒前缀
        self.assertIn("sbx.hx1.80.sess=1; HttpOnly; Path=/s/hx1/80/", cookies)
        self.assertIn("sbx.hx1.80.deep=2; Path=/s/hx1/80/app", cookies)
        self.assertIn("sbx.hx1.80.rel=3; Path=/s/hx1/80/app", cookies)   # guest 相对根的路径
        self.assertFalse(any("__Host-" in c for c in cookies))              # 共享 origin 下不可用 → 丢弃
        self.assertFalse(any("Domain" in c or "forged" in c for c in cookies))
        csp = r.msg.get_all("Content-Security-Policy")
        self.assertIn(self.app._PREVIEW_CSP_SHARED_ORIGIN, csp)
        self.assertNotIn("allow-same-origin", self.app._PREVIEW_CSP_SHARED_ORIGIN)
        self.assertIn("img-src 'self'", csp)   # guest CSP 只会更严,允许保留
        self.assertEqual(r.getheader("Cross-Origin-Opener-Policy"), "same-origin")
        self.assertEqual(r.getheader("X-Frame-Options"), "DENY")
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")

    def test_csp_invariant_per_mode(self):
        cases = [("", False, "shared"), ("preview.test", False, "shared"),   # 未断言 PSL → fail closed
                 ("preview.test", True, "isolated")]
        for domain, psl, want in cases:
            self.app.PREVIEW_DOMAIN, self.app.PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX = domain, psl
            invariant = (self.app._PREVIEW_CSP_PER_SANDBOX_ORIGIN if want == "isolated"
                         else self.app._PREVIEW_CSP_SHARED_ORIGIN)
            get = (lambda: self._get("/x", host="hx1-80.preview.test")) if domain else \
                  (lambda: self._get("/s/hx1/80/"))
            self.app.PREVIEW_CSP = ""
            r = get()
            self.assertEqual(r.msg.get_all("Content-Security-Policy"), ["img-src 'self'", invariant])
            # CORS 只在完全隔离时放行
            self.assertEqual(r.getheader("Access-Control-Allow-Origin"),
                             "*" if want == "isolated" else None)
            self.app.PREVIEW_CSP = "default-src *"   # 试图放宽:只能追加,不变量仍在
            r = get()
            self.assertEqual(r.msg.get_all("Content-Security-Policy"),
                             ["img-src 'self'", invariant, "default-src *"])

    def test_two_previews_cookie_isolation_shared_origin(self):
        jar = ("sbx.aaa.80.sess=A; sbx.bbb.80.sess=B; sbx.aaa.800.sess=C; legacy=1; "
               "api_session=x; sbx_token=whatever; __Host-sbx.aaa.80.h=H")
        _HostileGuest.seen.clear()
        for sid in ("aaa", "bbb"):
            r = self._get(f"/s/{sid}/80/", headers={"Cookie": jar})
            self.assertEqual(r.status, 200)
            # 回给浏览器的 Cookie 只落在本沙盒的命名空间和路径下
            for c in r.msg.get_all("Set-Cookie"):
                self.assertTrue(c.startswith(f"sbx.{sid}.80."), c)
                self.assertIn(f"Path=/s/{sid}/80/", c)
        self.assertEqual(_HostileGuest.seen, [
            ("/proxy/aaa/80/", "sess=A; __Host-h=H"),   # 旧的根路径 Cookie / API Cookie / token 不转发
            ("/proxy/bbb/80/", "sess=B"),
        ])

    def test_preview_domain_without_psl_still_namespaces_cookies(self):
        self.app.PREVIEW_DOMAIN = "preview.test"          # 未断言 PSL → fail closed
        _HostileGuest.seen.clear()
        r = self._get("/", host="aaa-80.preview.test",
                      headers={"Cookie": "parent_app=x; sbx.aaa.80.sess=A; sbx.bbb.80.sess=B"})
        self.assertEqual(_HostileGuest.seen, [("/proxy/aaa/80/", "sess=A")])
        self.assertIn("sbx.aaa.80.sess=1; HttpOnly; Path=/", r.msg.get_all("Set-Cookie"))

    def test_preview_domain_forwards_own_cookies_only(self):
        self._isolated()
        self.app.EXPOSE_TOKEN = "sekret"
        cap = self._cap("aaa", 80)
        _HostileGuest.seen.clear()
        r = self._get("/", host="aaa-80.preview.test",
                      headers={"Cookie": f"sess=A; sbx_token={cap}"})
        self.assertEqual(r.status, 200)
        self.assertEqual(_HostileGuest.seen, [("/proxy/aaa/80/", "sess=A")])
        r2 = self._get(f"/?token={cap}", host="aaa-80.preview.test")
        gw = [c for c in r2.msg.get_all("Set-Cookie") if c.startswith("sbx_token=")]
        self.assertTrue(gw[0].endswith("; HttpOnly; Secure"), gw)
        # 独立 origin:host-only,不加命名空间;__Host- 可用
        cookies = r.msg.get_all("Set-Cookie")
        self.assertIn("sess=1; HttpOnly; Path=/", cookies)
        self.assertIn("__Host-h=4; Secure; Path=/", cookies)

    # ---------- 预览能力(capability) ----------

    def test_capability_bound_to_sandbox_port(self):
        self._isolated()
        self.app.EXPOSE_TOKEN = "sekret"
        host = "hx1-80.preview.test"
        ok = self._cap("hx1", 80)
        r = self._get(f"/?token={ok}", host=host)
        self.assertEqual(r.status, 200)
        # 网关自己的 Cookie 里是绑定本沙盒端口的能力,不是集群 EXPOSE_TOKEN
        gw = [c for c in r.msg.get_all("Set-Cookie") if c.startswith("sbx_token=")]
        self.assertEqual(len(gw), 1)
        self.assertTrue(gw[0].startswith(f"sbx_token={ok}; Path=/; Max-Age="), gw)
        self.assertNotIn("sekret", " ".join(r.msg.get_all("Set-Cookie")))
        for bad in ("sekret",                                    # 集群 token 不能放在 URL 里
                    self._cap("hx2", 80), self._cap("hx1", 81),  # 其他沙盒 / 其他端口的能力
                    ok[:-1] + ("0" if ok[-1] != "0" else "1"),   # 篡改
                    "v1.9999999999.%C3%A9",                       # 非 ASCII mac 不能让校验抛异常
                    self.app.issue_preview_cap("hx1", 80, now=time.time() - 10 ** 6)[0]):  # 过期
            self.assertEqual(self._get(f"/?token={bad}", host=host).status, 401, bad)
            self.assertEqual(self._get("/", host=host, headers={"Cookie": f"sbx_token={bad}"}).status,
                             401, bad)
        # 子资源只靠 Cookie 里的能力(隔离 origin 下浏览器会带 Cookie)
        self.assertEqual(self._get("/app.js", host=host, headers={"Cookie": f"sbx_token={ok}"}).status, 200)
        # 非浏览器客户端可在头里带集群 token
        self.assertEqual(self._get("/", host=host, headers={"X-Sbx-Token": "sekret"}).status, 200)

    def test_authenticated_preview_rejected_when_not_isolated(self):
        """EXPOSE_TOKEN + 共享 origin / 未断言 PSL 的独立域名 → 明确 403,不再半可用地返回 HTML 后让子资源 401。"""
        self.app.EXPOSE_TOKEN = "sekret"
        cap = self._cap()
        for domain in ("", "preview.test"):
            self.app.PREVIEW_DOMAIN = domain
            get = (lambda **kw: self._get("/x", host="hx1-80.preview.test", **kw)) if domain else \
                  (lambda **kw: self._get(f"/s/hx1/80/?token={cap}", **kw))
            for kw in ({}, {"headers": {"X-Sbx-Token": "sekret"}},
                       {"headers": {"Cookie": f"sbx_token={cap}"}}):
                r = get(**kw)
                self.assertEqual(r.status, 403, (domain, kw))
                body = json.loads(r.body)
                self.assertEqual(body["error"], "preview_auth_requires_isolated_origin")
                self.assertIn("PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX=1", body["hint"])
            self.assertEqual(self.resolved, [])   # 不触达/唤醒 guest
            # 旧的共享 origin /s/ 路径(HTTP 与 WS)在配置了 PREVIEW_DOMAIN 时也先 403,不先 308
            for hdrs in ({}, {"X-Sbx-Token": "sekret"}):
                r = self._get(f"/s/hx1/80/?token={cap}", headers=hdrs)
                self.assertEqual(r.status, 403, (domain, hdrs))
                self.assertIsNone(r.getheader("Location"))
            r = self._ws("/s/hx1/80/ws", extra="Origin: null\r\n")
            self.assertEqual(_status(r), 403)
            self.assertEqual(self.resolved, [])
            # 浏览器 WebSocket 同样拒绝
            r = self._ws("/ws" if domain else "/s/hx1/80/ws",
                         host="hx1-80.preview.test" if domain else "x",
                         extra="Origin: null\r\n")
            self.assertEqual(_status(r), 403)
        # 未启用鉴权的公开预览在 CSP sandbox 下继续可用
        self.app.EXPOSE_TOKEN = ""
        self.app.PREVIEW_DOMAIN = ""
        self.upstream = f"127.0.0.1:{self.guest.server_address[1]}"   # _ws 把上游切到了 WS guest
        self.assertEqual(self._get("/s/hx1/80/").status, 200)

    @mock_aws
    def test_preview_url_endpoint_issues_scoped_capability(self):
        _create_tables()
        from sandbox_api import db as _db
        _db.put({"id": "pv1", "tenant_id": "t1", "state": "running", "driver": "firecracker",
                 "updated_at": _db._utcnow()})
        self.app.EXPOSE_TOKEN = "sekret"
        # 共享 origin + 鉴权:不签发,返回 409 与配置提示
        code, body = self.app.preview_url("pv1", "8080", "t1")
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "preview_auth_requires_isolated_origin")
        self.assertIn("PREVIEW_DOMAIN", body["hint"])
        self.app.PREVIEW_DOMAIN = "preview.test"        # 未断言 PSL 同样拒绝
        self.assertEqual(self.app.preview_url("pv1", "8080", "t1")[0], 409)
        self._isolated()
        code, body = self.app.preview_url("pv1", "8080", "t1")
        self.assertEqual(code, 200)
        self.assertTrue(body["isolated"])
        self.assertIsNotNone(self.app.verify_preview_cap(body["token"], "pv1", 8080))
        self.assertIsNone(self.app.verify_preview_cap(body["token"], "pv1", 80))
        self.assertEqual(body["url"], f"https://pv1-8080.preview.test/?token={body['token']}")
        self.assertNotIn("sekret", json.dumps(body))
        self.assertEqual(self.app.preview_url("pv1", "8080", "t2")[0], 404 if
                         self.app._check_tenant_access({"tenant_id": "t1"}, "t2")[0] == 404 else 403)
        self.assertEqual(self.app.preview_url("pv1", "0", "t1")[0], 400)
        self.assertEqual(self.app.preview_url("pv1", "x", "t1")[0], 400)
        # 公开预览(无 EXPOSE_TOKEN):共享 origin 返回 /s/ 路径,isolated=false,无 token
        self.app.EXPOSE_TOKEN = ""
        self.app.PREVIEW_DOMAIN = ""
        code, body = self.app.preview_url("pv1", "8080", "t1")
        self.assertEqual((code, body["isolated"], body["token"]), (200, False, ""))
        self.assertTrue(body["url"].endswith("/s/pv1/8080/"))

    def test_admin_cluster_fields(self):
        self.app.EXPOSE_TOKEN = "sekret"
        self._isolated()
        _, body = self.app.admin_cluster()
        self.assertEqual(body["preview_url_template"], "https://{sid}-{port}.preview.test/")
        self.assertTrue(body["preview_isolated"])
        self.assertTrue(body["expose_auth"])
        self.assertNotIn("sekret", json.dumps(body))   # 集群 token 不再下发
        self.app.PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX = False
        self.assertFalse(self.app.admin_cluster()[1]["preview_isolated"])
        self.app.PREVIEW_DOMAIN = ""
        self.assertEqual(self.app.admin_cluster()[1]["preview_url_template"], "")

    # ---------- 独立 origin 路由 ----------

    def test_per_sandbox_origin_routing(self):
        self._isolated()
        r = self._get("/s/hx1/80/a/b?token=t&q=1")
        self.assertEqual(r.status, 308)
        self.assertEqual(r.getheader("Location"), "https://hx1-80.preview.test/a/b?token=t&q=1")
        self.assertIn('"storage"', r.getheader("Clear-Site-Data"))   # 迁移:清旧 origin 状态
        self.assertNotIn('"cookies"', r.getheader("Clear-Site-Data"))  # 不误伤同可注册域的 Cookie
        # 非法 sid 不能被拼进 Location(开放重定向)
        self.assertEqual(self._get("/s/evil.com%23/80/").status, 404)
        self.assertEqual(self._get("/hello", host="hx1-80.preview.test:443").status, 200)
        # 预览域名上绝不服务控制面 API
        self.assertEqual(self._get("/admin/cluster", host="preview.test").status, 404)
        self.assertEqual(self._get("/admin/cluster", host="bad.preview.test").status, 404)
        self.assertEqual(self._get("/sandboxes", host="x.y-80.preview.test").status, 404)
        self.assertEqual(self.app._preview_host_target("hx1-80.preview.test.:8443"), ("hx1", 80))
        self.assertEqual(self._get("/admin/cluster", host="preview.test.:8443").status, 404)

    def test_valid_preview_hosts_never_serve_api(self):
        self._isolated()
        _HostileGuest.seen.clear()
        for host in ("aaa-80.preview.test", "bbb-8080.preview.test"):
            for path in ("/admin/cluster", "/sandboxes", "/livez", "/metrics"):
                r = self._get(path, host=host, headers={"Authorization": "Bearer x"})
                self.assertEqual(r.body, b"<h1>guest</h1>", (host, path))   # 只走反代
        self.assertEqual(len(_HostileGuest.seen), 8)

    def test_service_worker_scripts_refused_unless_isolated(self):
        r = self._get("/s/hx1/80/sw.js", headers={"Service-Worker": "script"})
        self.assertEqual(r.status, 404)
        self.assertEqual(r.getheader("Clear-Site-Data"), '"storage"')
        self.assertEqual(self.resolved, [])   # 不触达 guest
        self._isolated()
        self.assertEqual(self._get("/sw.js", host="hx1-80.preview.test",
                                   headers={"Service-Worker": "script"}).status, 200)

    # ---------- WebSocket ----------

    def test_ws_cross_origin_rejected_when_isolated(self):
        self._isolated()
        h = "hx1-80.preview.test"
        for bad in ("https://evil-80.preview.test", "https://hx1-81.preview.test", "http://" + h,
                    "https://[x", "null", f"https://{h}:8443", f"https://{h}.",
                    "https://HX1-80.preview.test:abc"):
            self.resolved.clear()
            r = self._ws("/ws", host=h, extra=f"Origin: {bad}\r\n")
            self.assertEqual(_status(r), 403, bad)
            self.assertEqual(self.resolved, [], bad)   # 被拒的握手不唤醒/不触达 guest
        self.assertEqual(_status(self._ws("/ws", host=h, extra=f"Origin: https://{h}\r\n")), 101)
        self.assertEqual(_status(self._ws("/ws", host=f"{h}:443",
                                          extra=f"Origin: https://{h}:443\r\n")), 101)

    def test_opaque_origin_browser_ws_has_no_ambient_credentials(self):
        # 公开预览(无 EXPOSE_TOKEN)的 opaque origin:浏览器握手不转发 Cookie / Authorization
        for domain in ("", "preview.test"):          # 共享 origin,及独立域名但未断言 PSL
            self.app.PREVIEW_DOMAIN = domain
            path, host = ("/ws", "hx1-80.preview.test") if domain else ("/s/hx1/80/ws", "x")
            amb = "Cookie: sbx.hx1.80.sess=A; sess=A\r\nAuthorization: Basic eDp5\r\n"
            _WS_SEEN.clear()
            r = self._ws(path, host=host, extra="Origin: null\r\n" + amb)
            self.assertEqual(_status(r), 101, domain)
            self.assertNotIn(b"cookie:", _WS_SEEN[-1].lower())
            self.assertNotIn(b"authorization:", _WS_SEEN[-1].lower())
        # 非浏览器客户端(无 Origin)只拿到本沙盒命名空间的 Cookie
        self.app.PREVIEW_DOMAIN = ""
        _WS_SEEN.clear()
        r = self._ws("/s/hx1/80/ws", extra="Cookie: sbx.hx1.80.sess=A; other=1\r\n")
        self.assertEqual(_status(r), 101)
        self.assertIn(b"Cookie: sess=A\r\n", _WS_SEEN[-1])

    # ---------- 网关凭证头不转发给 guest(Continuum 复测:Authorization 泄露) ----------

    _GW_CREDS = {"Authorization": "Bearer admin-key-LEAK", "Proxy-Authorization": "Basic cHJveHk6eA==",
                 "X-Sbx-Token": "gw-token-LEAK"}

    def _assert_http_creds_stripped(self, path, host=None, extra=None):
        _HostileGuest.hdrs_seen.clear()
        r = self._get(path, host=host, headers={**self._GW_CREDS, "X-Custom": "keep", **(extra or {})})
        self.assertEqual(r.status, 200)
        seen = _HostileGuest.hdrs_seen[-1]
        for h in ("authorization", "proxy-authorization", "x-sbx-token"):
            self.assertNotIn(h, seen, h)
        self.assertNotIn("LEAK", repr(seen))
        self.assertEqual(seen.get("x-custom"), "keep")   # 其余头照常转发

    def test_gateway_credentials_never_forwarded_over_http(self):
        # 共享 origin、未启用 EXPOSE_TOKEN(复测里的泄露场景)
        self._assert_http_creds_stripped("/s/hx1/80/")
        # 独立 origin(含未断言 PSL),启用/未启用 EXPOSE_TOKEN
        self.app.PREVIEW_DOMAIN = "preview.test"
        self._assert_http_creds_stripped("/", host="hx1-80.preview.test")
        self._isolated()
        self._assert_http_creds_stripped("/", host="hx1-80.preview.test")
        self.app.EXPOSE_TOKEN = "gw-token-LEAK"
        self._assert_http_creds_stripped("/", host="hx1-80.preview.test")

    def test_gateway_credentials_never_forwarded_over_websocket(self):
        raw = ("Authorization: Bearer admin-key-LEAK\r\nProxy-Authorization: Basic cHJveHk6eA==\r\n"
               "X-Sbx-Token: gw-token-LEAK\r\nX-Custom: keep\r\n")
        cases = [("/s/hx1/80/ws", "x", ""), ("/s/hx1/80/ws", "x", "Origin: null\r\n"),
                 ("/ws", "hx1-80.preview.test", "")]
        for domain, iso, token in (("", False, ""), ("preview.test", False, ""),
                                   ("preview.test", True, ""), ("preview.test", True, "gw-token-LEAK")):
            self.app.PREVIEW_DOMAIN, self.app.EXPOSE_TOKEN = domain, token
            self.app.PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX = iso
            self.app.PREVIEW_SCHEME = "https"
            for path, host, origin in cases:
                if (path == "/ws") != bool(domain):
                    continue
                if token:   # 预览鉴权:非浏览器握手带绑定本沙盒端口的能力
                    path += f"?token={self._cap()}"
                _WS_SEEN.clear()
                r = self._ws(path, host=host, extra=raw + origin)
                self.assertEqual(_status(r), 101, (domain, iso, token, path, origin))
                head = _WS_SEEN[-1].lower()
                for h in (b"authorization:", b"proxy-authorization:", b"x-sbx-token:"):
                    self.assertNotIn(h, head, (domain, iso, token, path, origin, h))
                self.assertNotIn(b"leak", head)
                self.assertIn(b"x-custom: keep", head)

    def test_ws_interim_1xx_not_relayed(self):
        # 1xx 临时响应不是 101:不进隧道、不透传其后的任何 guest 头块(Continuum #9 的握手校验)
        data = self._ws("/s/hx1/80/cont")
        self.assertEqual(_status(data), 502)
        self.assertNotIn(b"evil.example", data)
        self.assertNotIn(b"X-A", data)

    def test_ws_non_101_not_relayed(self):
        data = self._ws("/s/hx1/80/deny")
        self.assertEqual(_status(data), 502)
        self.assertNotIn(b"x=1", data)
        body = json.loads(data.partition(b"\r\n\r\n")[2])   # 网关自己的错误体,不是 guest 内容
        self.assertEqual(body["status"], 403)

    def test_ws_handshake_headers_filtered(self):
        data = self._ws("/s/hx1/80/ws")
        head, _, rest = data.partition(b"\r\n\r\n")
        text = head.decode()
        self.assertTrue(text.startswith("HTTP/1.1 101"))
        self.assertIn("Sec-WebSocket-Accept: ", text)
        self.assertIn("Set-Cookie: sbx.hx1.80.ws=1; Path=/s/hx1/80/", text)
        self.assertNotIn("evil.example", text)
        self.assertNotIn("X-Evil", text)
        # 裸 LF 夹带的"头"随所在的头一起丢弃(值里含换行一律不转发)
        self.assertNotIn("smuggled", text)
        self.assertIn("Cross-Origin-Opener-Policy: same-origin", text)
        self.assertEqual(rest, b"FRAME")

    def test_ws_101_recorded_as_101(self):
        statuses = []
        orig = self.app.record_http

        def rec(method, path, status, duration):
            statuses.append(status)
            return orig(method, path, status, duration)
        with patch.object(self.app, "record_http", rec):
            self._ws("/s/hx1/80/ws")
            deadline = time.monotonic() + 10
            while 101 not in statuses and time.monotonic() < deadline:
                time.sleep(0.05)  # nosemgrep: arbitrary-sleep -- 测试:等 handler 线程收尾记指标
        self.assertIn(101, statuses)

    def test_preview_host_metrics_route_bounded(self):
        self.app.PREVIEW_DOMAIN = "preview.test"
        h = type("H", (), {"headers": {"Host": "hx1-80.preview.test"}, "path": "/rand/abc123"})()
        self.assertEqual(self.app.Handler._route_path(h), "/s/{id}/{port}/")
        self.app.PREVIEW_DOMAIN = ""
        self.assertEqual(self.app.Handler._route_path(h), "/rand/abc123")


class TestCustomImage(unittest.TestCase):
    """自定义镜像:image → rootfs 模板名归一化 + /admin/images。"""

    def test_normalize_image(self):
        from sandbox_api.drivers.firecracker import normalize_image
        self.assertEqual(normalize_image(""), "min")
        self.assertEqual(normalize_image("default"), "min")
        self.assertEqual(normalize_image("min"), "min")
        self.assertEqual(normalize_image("web"), "web")
        self.assertEqual(normalize_image("web:latest"), "web")
        # 带 registry 前缀 + tag → 取末段去 tag
        self.assertEqual(normalize_image("123.dkr.ecr.us-east-1.amazonaws.com/sbx-web:v2"), "sbx-web")
        # 非法字符(空格/分号/斜杠残留)→ 回退 min(安全:结果会拼进文件路径)
        self.assertEqual(normalize_image("a b"), "min")
        self.assertEqual(normalize_image("a;b"), "min")
        self.assertEqual(normalize_image("a/b c"), "min")      # 末段 "b c" 含空格非法
        # 只取末段:末段合法即返回该名(不存在的模板 node-agent 会回退 min);
        # 关键:末段永远不含 / . 等路径字符(正则限定 [A-Za-z0-9_-]),故无路径注入。
        self.assertEqual(normalize_image("../../etc/passwd"), "passwd")
        self.assertEqual(normalize_image("web/../x"), "x")
        configured = "123.dkr.ecr.us-east-1.amazonaws.com/claude-sbx:poc"
        with patch.dict(os.environ, {"SANDBOX_IMAGE": configured}):
            self.assertEqual(normalize_image(configured), "min")

    @mock_aws
    def test_admin_images(self):
        _create_tables()
        import sandbox_api.app as app_module
        srv, port = TestAdminAggregates()._start_api()
        try:
            code, body = TestAdminAggregates()._call(port, "GET", "/admin/images")
            self.assertEqual(code, 200)
            names = [i["name"] for i in body["images"]]
            self.assertIn("min", names)
            self.assertIn("web", names)   # 默认 SANDBOX_IMAGES=min,web
        finally:
            srv.shutdown()


class TestPortExposure(unittest.TestCase):
    """端口暴露反代解析 resolve_proxy_target(含多沙盒同端口)。"""

    @mock_aws
    def test_resolve_running_declared_port(self):
        _create_tables()
        from sandbox_api import db, app
        db.put({"id": "px1", "tenant_id": "t", "state": "running",
                "driver": "firecracker", "node": "10.0.1.5",
                "services": [{"port": 8080}], "updated_at": db._utcnow()})
        code, host, prefix = app.resolve_proxy_target("px1", 8080)
        self.assertEqual(code, 200)
        # 自动补 NODE_AGENT_PORT(测试环境该值被设为 stub agent 端口)
        self.assertEqual(host, f"10.0.1.5:{app.NODE_AGENT_PORT}")
        self.assertEqual(prefix, "/proxy/px1/8080")

    @mock_aws
    def test_resolve_any_port_when_allow_all(self):
        """ALLOW_ALL_PORTS(默认)→ 未声明端口也放行。"""
        _create_tables()
        from sandbox_api import db, app
        db.put({"id": "px2", "tenant_id": "t", "state": "running",
                "driver": "firecracker", "node": "10.0.1.5",
                "services": [{"port": 8080}], "updated_at": db._utcnow()})
        old = app.ALLOW_ALL_PORTS
        app.ALLOW_ALL_PORTS = True
        try:
            code, host, prefix = app.resolve_proxy_target("px2", 9999)   # 未声明也放行
            self.assertEqual(code, 200)
            self.assertEqual(prefix, "/proxy/px2/9999")
        finally:
            app.ALLOW_ALL_PORTS = old

    @mock_aws
    def test_resolve_denies_legacy_terminal_port(self):
        """PROXY_DENY_PORTS(默认 7681,旧版无鉴权终端,Continuum #4)→ 403,且不触发唤醒;新终端口 7682 放行。"""
        _create_tables()
        from sandbox_api import db, app
        db.put({"id": "px2c", "tenant_id": "t", "state": "slept", "autostart": True,
                "driver": "firecracker", "node": "10.0.1.5",
                "services": [{"port": 7681}], "updated_at": db._utcnow()})
        self.assertIn(7681, app.PROXY_DENY_PORTS)
        self.assertNotIn(7682, app.PROXY_DENY_PORTS)
        woken = []
        old_wake = app._ensure_awake
        app._ensure_awake = lambda sid, rec: woken.append(sid) or rec
        try:
            code, body = app.resolve_proxy_target("px2c", 7681)   # 即使显式声明为 service 也拒绝
            self.assertEqual(code, 403)
            self.assertEqual(woken, [])
            app.resolve_proxy_target("px2c", 7682)                # 未被拒绝:走到唤醒逻辑
            self.assertEqual(woken, ["px2c"])
        finally:
            app._ensure_awake = old_wake

    def test_deny_ports_parsing_keeps_legacy_terminal_port(self):
        from sandbox_api import app
        self.assertEqual(app._parse_deny_ports(""), frozenset({7681}))
        self.assertEqual(app._parse_deny_ports("22, 8022"), frozenset({7681, 22, 8022}))  # 自定义不能移除 7681
        for bad in ("7681;7682", "abc", "0", "65536", "-1"):
            with self.assertRaises(ValueError, msg=bad):
                app._parse_deny_ports(bad)

    def test_proxy_base_url_validation(self):
        from sandbox_api import app
        self.assertEqual(app._parse_proxy_base(""), "")
        self.assertEqual(app._parse_proxy_base("https://sbx.example.com/"), "https://sbx.example.com")
        self.assertEqual(app._parse_proxy_base("https://sbx.example.com:8443"), "https://sbx.example.com:8443")
        self.assertEqual(app._parse_proxy_base("http://localhost:18000"), "http://localhost:18000")
        for bad in ("http://nlb.example.com", "ftp://x", "https://", "https://a/path", "https://u@a", "nlb.example"):
            with self.assertRaises(ValueError, msg=bad):
                app._parse_proxy_base(bad)

    def test_admin_cluster_prefers_validated_proxy_base(self):
        from sandbox_api import app
        old = (app.PROXY_BASE_URL, app.NLB_HOSTNAME)
        try:
            app.NLB_HOSTNAME = "nlb.example"
            app.PROXY_BASE_URL = ""
            self.assertEqual(app.admin_cluster()[1]["proxy_base"], "http://nlb.example")
            app.PROXY_BASE_URL = "https://sbx.example.com"
            self.assertEqual(app.admin_cluster()[1]["proxy_base"], "https://sbx.example.com")
        finally:
            app.PROXY_BASE_URL, app.NLB_HOSTNAME = old

    @mock_aws
    def test_resolve_undeclared_port_forbidden_when_whitelist(self):
        """关闭 ALLOW_ALL_PORTS → 白名单模式,未声明端口 403。"""
        _create_tables()
        from sandbox_api import db, app
        db.put({"id": "px2b", "tenant_id": "t", "state": "running",
                "driver": "firecracker", "node": "10.0.1.5",
                "services": [{"port": 8080}], "updated_at": db._utcnow()})
        old = app.ALLOW_ALL_PORTS
        app.ALLOW_ALL_PORTS = False
        try:
            code, body = app.resolve_proxy_target("px2b", 9999)
            self.assertEqual(code, 403)
        finally:
            app.ALLOW_ALL_PORTS = old

    @mock_aws
    def test_resolve_not_running(self):
        _create_tables()
        from sandbox_api import db, app
        db.put({"id": "px3", "tenant_id": "t", "state": "suspended",
                "driver": "firecracker", "node": "10.0.1.5",
                "services": [{"port": 80}], "updated_at": db._utcnow()})
        code, body = app.resolve_proxy_target("px3", 80)
        self.assertEqual(code, 409)

    @mock_aws
    def test_resolve_missing(self):
        _create_tables()
        from sandbox_api import app
        code, body = app.resolve_proxy_target("nope", 80)
        self.assertEqual(code, 404)

    @mock_aws
    def test_two_sandboxes_same_port(self):
        """两个沙盒同开 80,且在同一 node —— 路由键是 sid,互不冲突(核心诉求)。"""
        _create_tables()
        from sandbox_api import db, app
        for sid in ("sameA", "sameB"):
            db.put({"id": sid, "tenant_id": "t", "state": "running",
                    "driver": "firecracker", "node": "10.0.1.5",   # 同一台 metal
                    "services": [{"port": 80}], "updated_at": db._utcnow()})
        ca = app.resolve_proxy_target("sameA", 80)
        cb = app.resolve_proxy_target("sameB", 80)
        self.assertEqual((ca[0], cb[0]), (200, 200))
        self.assertEqual(ca[2], "/proxy/sameA/80")
        self.assertEqual(cb[2], "/proxy/sameB/80")
        self.assertNotEqual(ca[2], cb[2])   # 同 node 同端口,靠 sid 区分


class TestFileTransfer(unittest.TestCase):
    """文件上传/下载(base64 over exec)。用 fake exec 模拟 guest 文件系统。"""

    @mock_aws
    def test_upload_download_roundtrip(self):
        _create_tables()
        from sandbox_api import db, app
        import base64
        db.put({"id": "f1", "tenant_id": "t", "state": "running",
                "driver": "firecracker", "node": "10.0.1.5", "updated_at": db._utcnow()})

        # fake guest 文件系统:exec 命令里含 base64 -d > path 视为写;base64 path 视为读
        store = {}
        orig = app._driver

        class _FakeDrv:
            def exec(self, sid, record, cmd):
                import re, shlex
                if "base64 -d >" in cmd:
                    # printf %s <b64> | base64 -d > <path>  (shlex.quote 对纯 b64 不加引号)
                    m = re.search(r"printf %s (\S+) \| base64 -d > (\S+)", cmd)
                    if m:
                        b64s = shlex.split(m.group(1))[0]
                        path = shlex.split(m.group(2))[0]
                        store[path] = base64.b64decode(b64s)
                        return 0, f"OK {len(store[path])}", ""
                    return 1, "", "parse fail"
                if cmd.strip().startswith("test -f") or "base64 " in cmd:
                    # 读:命令含 base64 <path>;取 test -f 后的路径
                    m = re.search(r"test -f (\S+)", cmd)
                    path = shlex.split(m.group(1))[0] if m else ""
                    if path not in store:
                        return 3, "__NOFILE__", ""
                    return 0, base64.b64encode(store[path]).decode(), ""
                return 0, "", ""

        app._driver = _FakeDrv()
        try:
            payload = b"hello \x00\x01 binary \xff world"
            b64 = base64.b64encode(payload).decode()
            code, res = app.upload_file("f1", "/tmp/x.bin", b64)
            self.assertEqual(code, 200)
            self.assertEqual(res["bytes"], len(payload))

            code, res = app.download_file("f1", "/tmp/x.bin")
            self.assertEqual(code, 200)
            self.assertEqual(base64.b64decode(res["content_b64"]), payload)

            # 下载不存在的文件 → 404
            code, res = app.download_file("f1", "/tmp/nope")
            self.assertEqual(code, 404)
        finally:
            app._driver = orig

    @mock_aws
    def test_upload_bad_base64(self):
        _create_tables()
        from sandbox_api import db, app
        db.put({"id": "f2", "tenant_id": "t", "state": "running",
                "driver": "firecracker", "node": "10.0.1.5", "updated_at": db._utcnow()})
        code, res = app.upload_file("f2", "/tmp/x", "!!!not-base64!!!")
        self.assertEqual(code, 400)

    @mock_aws
    def test_file_missing_sandbox(self):
        _create_tables()
        from sandbox_api import app
        code, res = app.download_file("nope", "/tmp/x")
        self.assertEqual(code, 404)


class TestWarmPool(unittest.TestCase):
    """WarmPool replenish + claim 路径。"""

    @mock_aws
    def test_replenish_and_claim(self):
        _create_tables()
        from sandbox_api.warm_pool import WarmPool
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from sandbox_api.driver import SandboxSpec
        from sandbox_api import db

        drv  = FirecrackerDriver()
        pool = WarmPool("firecracker", drv)

        # replenish 应预建 WARM_POOL_SIZE(2) 个暖沙盒
        # 先确认 FC_NODES 已设置
        import os as _os
        self.assertIn("FC_NODES", _os.environ, "FC_NODES not set")
        pool.replenish()
        count = db.count_warm("firecracker", "protected")
        self.assertEqual(count, 2, f"warm count={count}, FC_NODES={_os.environ.get('FC_NODES')}")

        # claim 一个
        spec = SandboxSpec(image="t", cpu=1, mem_mib=256)
        ok = pool.claim("real-sbx-1", spec, pool="protected")
        self.assertTrue(ok)

        # 池子减一
        self.assertEqual(db.count_warm("firecracker", "protected"), 1)

        # claim 第二个
        ok2 = pool.claim("real-sbx-2", spec, pool="protected")
        self.assertTrue(ok2)
        self.assertEqual(db.count_warm("firecracker", "protected"), 0)

        # 池子空了,claim 应返回 False
        ok3 = pool.claim("real-sbx-3", spec, pool="protected")
        self.assertFalse(ok3)

        # protected 暖池不能服务 spot 请求。
        self.assertFalse(pool.claim("real-sbx-4", spec, pool="spot"))

    @mock_aws
    def test_claim_reuses_journaled_warm_source_after_retry(self):
        _create_tables()
        from sandbox_api.warm_pool import WarmPool
        from sandbox_api.driver import SandboxSpec
        from sandbox_api import db

        class Driver:
            def __init__(self):
                self.sources = []

            def resume(self, sid, record, snapshot_id=None):
                self.sources.append(snapshot_id)
                return {
                    "node": record["node"],
                    "tap_idx": record["tap_idx"],
                    "guest_ip": "172.18.9.2",
                }

        db.put({
            "id": "real-retry",
            "tenant_id": "t",
            "state": "creating",
            "driver": "firecracker",
            "pool": "protected",
            "warm_source_id": "warm-retry",
            "updated_at": db._utcnow(),
        })
        db.put({
            "id": "warm-retry",
            "tenant_id": "__pool__",
            "state": "warm",
            "driver": "firecracker",
            "pool_state": "claimed",
            "pool": "protected",
            "node": "10.0.0.10",
            "tap_idx": 9,
            "updated_at": db._utcnow(),
        })
        driver = Driver()
        pool = WarmPool("firecracker", driver)
        spec = SandboxSpec(image="min", cpu=1, mem_mib=256)

        self.assertTrue(
            pool.claim("real-retry", spec, pool="protected")
        )
        self.assertEqual(driver.sources, ["warm-retry"])
        self.assertEqual(db.get("real-retry")["state"], "running")
        self.assertEqual(db.get("real-retry")["warm_source_id"], "")
        self.assertIsNone(db.get("warm-retry"))


    def _seed_warm(self, db, real_id, warm_id):
        db.put({"id": real_id, "tenant_id": "t", "state": "creating",
                "driver": "firecracker", "pool": "protected",
                "updated_at": db._utcnow()})
        db.put({"id": warm_id, "tenant_id": "__pool__", "state": "warm",
                "driver": "firecracker", "pool_state": "warm", "pool": "protected",
                "node": "10.0.0.10", "tap_idx": 9, "updated_at": db._utcnow()})

    class _FailingResume:
        def __init__(self, exc, destroy_exc=None, destroy_fail_ids=None):
            self.exc, self.destroy_exc = exc, destroy_exc
            self.destroy_fail_ids = destroy_fail_ids  # None = 所有 id
            self.destroyed = []
            self.destroy_nodes = []

        def resume(self, sid, record, snapshot_id=None):
            raise self.exc

        def get_runtime_state(self, sid, record):
            return "unknown"

        def destroy_confirmed(self, sid, record):
            self.destroyed.append(sid)
            self.destroy_nodes.append((sid, record.get("node")))
            if self.destroy_exc and (
                self.destroy_fail_ids is None or sid in self.destroy_fail_ids
            ):
                raise self.destroy_exc

    @mock_aws
    def test_claim_retryable_failure_requeues_warm_source(self):
        _create_tables()
        from sandbox_api.warm_pool import WarmPool
        from sandbox_api.driver import GuestAddressConflict, SandboxSpec
        from sandbox_api import db
        self._seed_warm(db, "real-c", "warm-c")
        driver = self._FailingResume(GuestAddressConflict())
        pool = WarmPool("firecracker", driver)
        self.assertFalse(pool.claim("real-c", SandboxSpec(image="min", cpu=1, mem_mib=256),
                                    pool="protected"))
        self.assertEqual(db.get("warm-c")["pool_state"], "warm")  # 放回池子
        self.assertEqual(driver.destroyed, [])
        self.assertEqual(db.get("real-c")["warm_source_id"], "")
        # 持续冲突的条目有次数上限,之后确认销毁再丢弃
        spec = SandboxSpec(image="min", cpu=1, mem_mib=256)
        from sandbox_api import warm_pool as wp
        for i in range(wp.CLAIM_REQUEUE_MAX):
            db.force_update("real-c", {"warm_source_id": ""})
            pool.claim("real-c", spec, pool="protected")
        self.assertIsNone(db.get("warm-c"))
        self.assertIn("warm-c", driver.destroyed)

    @mock_aws
    def test_claim_failure_destroys_before_discarding_record(self):
        _create_tables()
        from sandbox_api.warm_pool import WarmPool
        from sandbox_api.driver import SandboxSpec
        from sandbox_api import db
        spec = SandboxSpec(image="min", cpu=1, mem_mib=256)

        self._seed_warm(db, "real-d", "warm-d")
        driver = self._FailingResume(RuntimeError("snapshot corrupt"))
        self.assertFalse(WarmPool("firecracker", driver).claim("real-d", spec, pool="protected"))
        self.assertEqual(driver.destroyed, ["real-d", "warm-d"])  # 先清 real 半成品再删 warm
        self.assertIsNone(db.get("warm-d"))

        # node-agent 没确认销毁 → 记录保留为 discard_pending,不被领取,replenish 时重试
        self._seed_warm(db, "real-e", "warm-e")
        driver = self._FailingResume(RuntimeError("snapshot corrupt"),
                                     destroy_exc=RuntimeError("stop not confirmed"),
                                     destroy_fail_ids={"warm-e"})
        pool = WarmPool("firecracker", driver)
        self.assertFalse(pool.claim("real-e", spec, pool="protected"))
        self.assertEqual(db.get("warm-e")["pool_state"], "discard_pending")
        self.assertEqual(db.count_warm("firecracker", "protected"), 0)
        driver.destroy_exc = None
        pool._retry_discards()
        self.assertIsNone(db.get("warm-e"))

    @mock_aws
    def test_lost_resume_ack_with_failed_cleanup_fences_cold_create(self):
        """应答丢了 + real_id 清理没确认:不得返回 False 让调用方冷建;journal(目标节点 /
        warm 来源 / tap_idx)原样保留;之后确认清理才放开。"""
        _create_tables()
        from sandbox_api.warm_pool import WarmPool
        from sandbox_api.driver import ClaimUnconfirmed, SandboxSpec
        from sandbox_api import db
        spec = SandboxSpec(image="min", cpu=1, mem_mib=256)
        self._seed_warm(db, "real-f", "warm-f")
        # driver 已把真实目标钉在 10.0.0.77(不是 warm 记录里的原节点 10.0.0.10),然后应答丢失
        db.force_update("real-f", {"resume_target_node": "10.0.0.77"})
        driver = self._FailingResume(TimeoutError("lost ack"),
                                     destroy_exc=RuntimeError("node-agent unreachable"),
                                     destroy_fail_ids={"real-f"})
        pool = WarmPool("firecracker", driver)
        with self.assertRaises(ClaimUnconfirmed):
            pool.claim("real-f", spec, pool="protected")
        rec = db.get("real-f")
        self.assertEqual(rec["warm_source_id"], "warm-f")
        self.assertEqual(rec["resume_target_node"], "10.0.0.77")
        self.assertEqual(int(rec["tap_idx"]), 9)
        self.assertEqual(driver.destroy_nodes, [("real-f", "10.0.0.77")])  # 钉住的节点,不是 warm 原节点
        self.assertIsNotNone(db.get("warm-f"))          # warm 来源也没被丢弃
        self.assertNotEqual(db.get("warm-f")["pool_state"], "discard_pending")

        # 重试:仍然确认不了 → 仍然围栏
        with self.assertRaises(ClaimUnconfirmed):
            pool.claim("real-f", spec, pool="protected")
        # 清理终于确认 → 放开 journal,warm 确认销毁后丢弃,调用方可以冷建
        driver.destroy_exc = None
        self.assertFalse(pool.claim("real-f", spec, pool="protected"))
        rec = db.get("real-f")
        self.assertEqual((rec["warm_source_id"], rec["resume_target_node"]), ("", ""))
        self.assertIsNone(db.get("warm-f"))

    @mock_aws
    def test_claim_retry_adopts_the_pinned_target(self):
        _create_tables()
        from sandbox_api.warm_pool import WarmPool
        from sandbox_api.driver import SandboxSpec
        from sandbox_api import db
        self._seed_warm(db, "real-g", "warm-g")
        db.force_update("real-g", {"warm_source_id": "warm-g", "resume_target_node": "10.0.0.77"})
        seen = []

        class Driver:
            def resume(self, sid, record, snapshot_id=None):
                seen.append((sid, snapshot_id))
                return {"node": "10.0.0.77", "tap_idx": 9, "resume_target_node": "",
                        "guest_ip": "172.18.9.2"}

        pool = WarmPool("firecracker", Driver())
        self.assertTrue(pool.claim("real-g", SandboxSpec(image="min", cpu=1, mem_mib=256),
                                   pool="protected"))
        self.assertEqual(seen, [("real-g", "warm-g")])
        rec = db.get("real-g")
        self.assertEqual((rec["node"], rec["resume_target_node"], rec["state"]),
                         ("10.0.0.77", "", "running"))
        self.assertIsNone(db.get("warm-g"))

    @mock_aws
    def test_api_create_claim_unconfirmed_keeps_placeholder_record(self):
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.driver import ClaimUnconfirmed
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        app._driver = FirecrackerDriver()
        orig_claim, orig_can = app._warm_pool.claim, app._warm_pool.can_claim
        app._warm_pool.can_claim = lambda pool: True
        app._warm_pool.claim = lambda *a, **k: (_ for _ in ()).throw(ClaimUnconfirmed())
        try:
            with patch.object(app._driver, "create") as cold:
                code, body = app.create_sandbox({"image": "min"}, caller_tenant="t1")
        finally:
            app._warm_pool.claim, app._warm_pool.can_claim = orig_claim, orig_can
        self.assertEqual((code, body["reason"]), (409, "warm_claim_unconfirmed"))
        cold.assert_not_called()                         # 冷建被围栏
        self.assertIsNotNone(db.get(body["id"]))         # 占位记录(journal)保留
        self.assertNotEqual(db.get(body["id"])["state"], "failed")


class TestAPIAuth(unittest.TestCase):
    """控制面认证测试。"""

    @mock_aws
    def test_no_auth_when_keys_empty(self):
        """ALLOW_UNAUTHENTICATED=1 时跳过认证（开发模式）。"""
        _create_tables()
        import sandbox_api.app as app_module
        app_module._API_KEYS = set()
        app_module._ALLOW_UNAUTH = True  # 明确开发模式

        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from http.server import ThreadingHTTPServer
        app_module._driver = FirecrackerDriver()
        app_module._warm_pool.claim = lambda *a, **kw: False

        srv = ThreadingHTTPServer(("127.0.0.1", 0), app_module.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        time.sleep(0.1)  # nosemgrep: arbitrary-sleep -- 测试:等后台 HTTP server 线程绑定端口
        try:
            # 不带 key 也能访问
            code, body = self._call(port, "GET", "/")
            self.assertEqual(code, 200)
        finally:
            srv.shutdown()

    @mock_aws
    def test_auth_required_when_keys_set(self):
        """API_KEYS 配置后:无 key → 401;正确 key → 200。"""
        _create_tables()
        import sandbox_api.app as app_module
        # 走真实解析器:API_KEYS 只认 key 部分
        app_module._KEY_TENANT = app_module._parse_api_keys("test-key-abc")
        app_module._API_KEYS = set(app_module._KEY_TENANT)
        app_module._ALLOW_UNAUTH = False   # 关闭开发模式以测试真实鉴权

        from sandbox_api.drivers.firecracker import FirecrackerDriver
        from http.server import ThreadingHTTPServer
        app_module._driver = FirecrackerDriver()
        app_module._warm_pool.claim = lambda *a, **kw: False

        srv = ThreadingHTTPServer(("127.0.0.1", 0), app_module.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        time.sleep(0.1)  # nosemgrep: arbitrary-sleep -- 测试:等后台 HTTP server 线程绑定端口
        try:
            # 无 key → 401
            code, _ = self._call(port, "GET", "/sandboxes")
            self.assertEqual(code, 401)

            # 错误 key → 401
            code, _ = self._call(port, "GET", "/sandboxes", api_key="wrong-key")
            self.assertEqual(code, 401)

            # 正确 key → 200
            code, _ = self._call(port, "GET", "/sandboxes", api_key="test-key-abc")
            self.assertEqual(code, 200)

            # 公开路径不需要 key
            code, _ = self._call(port, "GET", "/")
            self.assertEqual(code, 200)
            code, _ = self._call(port, "GET", "/capabilities")
            self.assertEqual(code, 200)
        finally:
            srv.shutdown()
            app_module._API_KEYS = set()
            app_module._KEY_TENANT = {}
            app_module._ALLOW_UNAUTH = True  # 恢复开发模式

    def _call(self, port, method, path, body=None, api_key=None):
        import urllib.request, urllib.error, json
        url  = f"http://127.0.0.1:{port}{path}"
        data = json.dumps(body).encode() if body else None
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())


# ────────────────────────────────────────────────
# P0:节点注册表 + leader 锁
# ────────────────────────────────────────────────

class TestNodeRegistry(unittest.TestCase):
    """心跳注册 + last_seen TTL 过滤(P0-3)。"""

    @mock_aws
    def test_heartbeat_and_list_active(self):
        _create_tables()
        from sandbox_api import db
        db.heartbeat_node("nodeA", "10.0.1.5", 8000, 2)
        db.heartbeat_node("nodeB", "10.0.1.6", 4000, 1)
        active = db.list_active_nodes(ttl_s=90)
        self.assertEqual({n["node_id"] for n in active}, {"nodeA", "nodeB"})

    @mock_aws
    def test_stale_node_filtered(self):
        _create_tables()
        from sandbox_api import db
        # 手动写一条 last_seen 远超 TTL 的旧心跳
        db._nodes().put_item(Item={
            "node_id": "dead", "ip": "10.0.9.9",
            "free_mem_mib": 0, "vm_count": 0,
            "last_seen": db._utcnow_minus(3600),  # 1 小时前
        })
        db.heartbeat_node("live", "10.0.1.5", 8000, 0)
        active = db.list_active_nodes(ttl_s=90)
        self.assertEqual({n["node_id"] for n in active}, {"live"})


class TestObservability(unittest.TestCase):
    @mock_aws
    def test_readiness_requires_an_active_node(self):
        _create_tables()
        from sandbox_api import app, db

        code, body = app.health_report(require_dependencies=True)
        self.assertEqual(code, 503)
        self.assertEqual(body["checks"]["active_nodes"], 0)

        db.heartbeat_node("nodeA", "10.0.1.5", 8000, 1)
        code, body = app.health_report(require_dependencies=True)
        self.assertEqual(code, 200)
        self.assertEqual(body["checks"]["active_nodes"], 1)

    def test_metric_routes_are_low_cardinality(self):
        from sandbox_api.observability import normalize_route

        self.assertEqual(
            normalize_route("/sandboxes/private-id/resume?token=secret"),
            "/sandboxes/{id}/resume",
        )
        self.assertEqual(
            normalize_route("/s/private-id/8080/path/to/file?token=secret"),
            "/s/{id}/{port}/{path}",
        )


class TestLeaderLock(unittest.TestCase):
    """leader 锁抢占/续租/过期(P1-4)。"""

    @mock_aws
    def test_lock_backend_errors_are_not_reported_as_contention(self):
        _create_tables()
        from botocore.exceptions import ClientError
        from sandbox_api import db

        with patch.object(db, "LOCKS_TABLE", "missing-locks-table"):
            with self.assertRaises(ClientError):
                db.acquire_leader_lock("reconciler", "ownerA", ttl_s=30)

    @mock_aws
    def test_only_one_leader(self):
        _create_tables()
        from sandbox_api import db
        rvn_a = db.acquire_leader_lock("reconciler", "ownerA", ttl_s=30)
        rvn_b = db.acquire_leader_lock("reconciler", "ownerB", ttl_s=30)
        self.assertIsNotNone(rvn_a)
        self.assertIsNone(rvn_b)  # A 未过期,B 抢不到

    @mock_aws
    def test_renew_keeps_leadership(self):
        _create_tables()
        from sandbox_api import db
        rvn1 = db.acquire_leader_lock("reconciler", "ownerA", ttl_s=30)
        rvn2 = db.renew_leader_lock("reconciler", "ownerA", ttl_s=30)
        self.assertIsNotNone(rvn2)
        self.assertGreater(rvn2, rvn1)  # rvn 每次自增(fencing token)

    @mock_aws
    def test_expired_lock_can_be_taken(self):
        _create_tables()
        from sandbox_api import db
        # 写一条已过期的锁(expires 在过去)
        db._locks().put_item(Item={
            "lock_id": "reconciler", "owner": "old",
            "expires": db._utcnow_minus(10), "rvn": 5,
        })
        rvn = db.acquire_leader_lock("reconciler", "newOwner", ttl_s=30)
        self.assertIsNotNone(rvn)  # 过期 → 可被新 owner 抢占


# ────────────────────────────────────────────────
# P0:reconcile 对账
# ────────────────────────────────────────────────

class TestReconcile(unittest.TestCase):
    """状态漂移检测与自动修正(P0-1)。"""

    @mock_aws
    def test_drift_running_marked_orphaned(self):
        _create_tables()
        from sandbox_api import db
        from sandbox_api.reconcile import Reconciler

        # 沙盒记录说 running,落在活节点上,但 runtime 探针返回 unknown
        db.put({"id": "sbx1", "tenant_id": "t1", "state": "running",
                "driver": "firecracker", "node": "10.0.1.5", "tap_idx": 7,
                "updated_at": db._utcnow()})
        db.heartbeat_node("nodeA", "10.0.1.5", 8000, 1)

        class _Drv:
            def capabilities(self):
                from sandbox_api.driver import Capabilities
                return Capabilities(suspend_resume=True, warm_pool=True, migrate=True)
            def get_runtime_state(self, sid, rec):
                return "unknown"  # 节点上已无此 VM → 漂移

        stats = Reconciler(_Drv()).reconcile_once()
        self.assertEqual(stats["orphaned"], 1)
        self.assertEqual(db.get("sbx1")["state"], "orphaned")

    @mock_aws
    def test_dead_node_suspended_marked_needs_reschedule(self):
        _create_tables()
        from sandbox_api import db
        from sandbox_api.reconcile import Reconciler

        # suspended 沙盒落在一个没有心跳的死节点上
        db.put({"id": "sbx2", "tenant_id": "t1", "state": "suspended",
                "driver": "firecracker", "node": "10.0.9.9", "tap_idx": 3,
                "snapshot_s3": "s3://b/sbx2/", "updated_at": db._utcnow()})
        # 不写任何心跳 → 节点视为死

        class _Drv:
            def capabilities(self):
                from sandbox_api.driver import Capabilities
                return Capabilities(suspend_resume=True, warm_pool=True, migrate=True)
            def get_runtime_state(self, sid, rec):
                return "unknown"

        stats = Reconciler(_Drv()).reconcile_once()
        self.assertEqual(stats["needs_reschedule"], 1)
        self.assertEqual(db.get("sbx2")["state"], "needs_reschedule")

    @mock_aws
    def test_healthy_running_left_alone(self):
        _create_tables()
        from sandbox_api import db
        from sandbox_api.reconcile import Reconciler

        db.put({"id": "sbx3", "tenant_id": "t1", "state": "running",
                "driver": "firecracker", "node": "10.0.1.5", "tap_idx": 1,
                "updated_at": db._utcnow()})
        db.heartbeat_node("nodeA", "10.0.1.5", 8000, 1)

        class _Drv:
            def capabilities(self):
                from sandbox_api.driver import Capabilities
                return Capabilities(suspend_resume=True, warm_pool=True, migrate=True)
            def get_runtime_state(self, sid, rec):
                return "running"  # 一致

        stats = Reconciler(_Drv()).reconcile_once()
        self.assertEqual(stats["ok"], 1)
        self.assertEqual(db.get("sbx3")["state"], "running")  # 未被动


# ────────────────────────────────────────────────
# 自动休眠 / 唤醒(auto-sleep / auto-wake)
# ────────────────────────────────────────────────

class TestAutoSleep(unittest.TestCase):
    """空闲自动休眠(slept)+ 网关透明唤醒 + 手动/自动区分。"""

    def _mk_running(self, sid, *, autostop=False, autostart=False,
                    idle_s=0.0, tenant="t1", pool=False):
        """造一条 running 记录,last_active_at 设为 idle_s 秒前。"""
        from sandbox_api import db
        rec = {
            "id": sid, "tenant_id": ("__pool__" if pool else tenant),
            "state": "running", "driver": "firecracker", "node": "10.0.1.5",
            "tap_idx": 1, "updated_at": db._utcnow(),
            "last_active_at": db._utcnow_minus(int(idle_s)) if idle_s else db._utcnow(),
            "services": [{"port": 80, "autostop": autostop, "autostart": autostart}],
        }
        if pool:
            rec["pool_state"] = "warm"
        db.put(rec)
        return rec

    @mock_aws
    def test_idle_seconds_and_optin(self):
        _create_tables()
        from sandbox_api import app, db
        # opt-in 判定
        self.assertTrue(app._autostop_enabled({"services": [{"port": 80, "autostop": True}]}))
        self.assertFalse(app._autostop_enabled({"services": [{"port": 80}]}))
        self.assertTrue(app._autostop_enabled({"meta": {"auto_sleep": True}}))
        self.assertTrue(app._autostart_enabled({"services": [{"port": 80, "autostart": True}]}))
        self.assertFalse(app._autostart_enabled({"services": []}))
        # idle 计算
        rec = {"last_active_at": db._utcnow_minus(120)}
        self.assertGreaterEqual(app._idle_seconds(rec), 119)
        self.assertIsNone(app._idle_seconds({}))

    @mock_aws
    def test_scan_selects_idle_optin_only(self):
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.autosleep import AutoSleeper
        # 造 4 个:①空闲+opt-in(应睡)②空闲但未 opt-in(不睡)③opt-in 但活跃(不睡)④暖池(不睡)
        self._mk_running("idle-optin",   autostop=True,  idle_s=999)
        self._mk_running("idle-noopt",   autostop=False, idle_s=999)
        self._mk_running("active-optin", autostop=True,  idle_s=0)
        self._mk_running("pool-optin",   autostop=True,  idle_s=999, pool=True)

        slept_ids = []
        def _fake_sleep(sid):
            db.force_update(sid, {"state": "slept"})
            slept_ids.append(sid)
            return 200, {"state": "slept"}

        sleeper = AutoSleeper(sleep_fn=_fake_sleep,
                              idle_decision_fn=app._idle_detector.decide,
                              autostop_fn=app._autostop_enabled)
        # detector 默认 300s;idle_s=999 超过,idle_s=0 不超过
        stats = sleeper.scan_once()
        self.assertEqual(slept_ids, ["idle-optin"])
        self.assertEqual(stats["slept"], 1)

    @mock_aws
    def test_auto_sleep_marks_slept_not_suspended(self):
        """auto_sleep_sandbox 把空闲沙盒标 slept(非 suspended),并写 idle 事件。"""
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        app._driver = FirecrackerDriver()
        cf = app._driver.create("as1", __import__("sandbox_api.driver", fromlist=["SandboxSpec"]).SandboxSpec(image="t", cpu=1, mem_mib=256))
        db.put({"id": "as1", "tenant_id": "t1", "state": "running",
                "driver": "firecracker", **cf,
                "last_active_at": db._utcnow_minus(999),
                # autostop=false keeps the background scanner out; this test invokes
                # auto_sleep_sandbox directly to verify its state transition.
                "services": [{"port": 80, "autostop": False, "autostart": True}],
                "updated_at": db._utcnow()})
        code, body = app.auto_sleep_sandbox("as1")
        self.assertEqual(code, 200)
        self.assertEqual(db.get("as1")["state"], "slept")   # 关键:slept 而非 suspended
        evs = db.list_events("as1")
        self.assertTrue(any(e["event"] == "slept" and e.get("detail", {}).get("reason") == "idle" for e in evs))

    @mock_aws
    def test_active_connection_blocks_sleep_and_refreshes_signal(self):
        _create_tables()
        from sandbox_api import app, db

        self._mk_running("ws-active", autostop=True, idle_s=999)
        with app._idle_detector.connection("ws-active"):
            rec = db.get("ws-active")
            decision = app._idle_detector.decide(rec)
            self.assertFalse(decision.idle)
            self.assertEqual(decision.active_connections, 1)
            self.assertIn("active_connection", decision.blockers)
            self.assertLess(decision.signal_age_seconds, 2)

        self.assertEqual(app._idle_detector.active_connections("ws-active"), 0)

    def test_missing_activity_signal_is_conservative(self):
        from sandbox_api.idle_detection import IdleDetector

        detector = IdleDetector(lambda _sid: None, idle_s=1)
        decision = detector.decide({"id": "missing"})
        self.assertFalse(decision.idle)
        self.assertIn("activity_signal_missing", decision.blockers)

    @mock_aws
    def test_auto_sleep_skips_recently_active(self):
        """二次校验:加锁后发现不再空闲 → 放弃,不误睡。"""
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        app._driver = FirecrackerDriver()
        cf = app._driver.create("as2", __import__("sandbox_api.driver", fromlist=["SandboxSpec"]).SandboxSpec(image="t", cpu=1, mem_mib=256))
        db.put({"id": "as2", "tenant_id": "t1", "state": "running",
                "driver": "firecracker", **cf,
                "last_active_at": db._utcnow(),   # 刚活跃
                "services": [{"port": 80, "autostop": True}],
                "updated_at": db._utcnow()})
        code, body = app.auto_sleep_sandbox("as2")
        self.assertEqual(code, 200)
        self.assertIn("skipped", body)
        self.assertEqual(db.get("as2")["state"], "running")  # 未被睡

    @mock_aws
    def test_resume_accepts_slept(self):
        """resume_sandbox 能从 slept 恢复(网关唤醒共用此路径)。"""
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        app._driver = FirecrackerDriver()
        cf = app._driver.create("as3", __import__("sandbox_api.driver", fromlist=["SandboxSpec"]).SandboxSpec(image="t", cpu=1, mem_mib=256))
        db.put({"id": "as3", "tenant_id": "t1", "state": "slept",
                "driver": "firecracker", **cf,
                "services": [{"port": 80, "autostart": True}],
                "updated_at": db._utcnow()})
        code, body = app.resume_sandbox("as3")
        self.assertEqual(code, 200)
        self.assertEqual(db.get("as3")["state"], "running")

    @mock_aws
    def test_gateway_wakes_slept_not_suspended(self):
        """网关:slept+autostart 透明唤醒;手动 suspended 不唤醒(维持 409)。核心区分验证。"""
        _create_tables()
        from sandbox_api import app, db
        from sandbox_api.drivers.firecracker import FirecrackerDriver
        app._driver = FirecrackerDriver()

        # ① slept + autostart → 网关解析时被唤醒,返回 200 转发目标
        cf = app._driver.create("wk1", __import__("sandbox_api.driver", fromlist=["SandboxSpec"]).SandboxSpec(image="t", cpu=1, mem_mib=256))
        db.put({"id": "wk1", "tenant_id": "t1", "state": "slept",
                "driver": "firecracker", **cf,
                "services": [{"port": 80, "autostart": True}],
                "updated_at": db._utcnow()})
        res = app.resolve_proxy_target("wk1", 80)
        self.assertEqual(res[0], 200)                      # 唤醒成功 → 可转发
        self.assertEqual(db.get("wk1")["state"], "running")

        # ② 手动 suspended → 网关不唤醒,维持 409
        db.put({"id": "wk2", "tenant_id": "t1", "state": "suspended",
                "driver": "firecracker", "node": "10.0.1.5",
                "services": [{"port": 80, "autostart": True}],  # 即使声明 autostart,手动挂起也不被唤醒
                "updated_at": db._utcnow()})
        res2 = app.resolve_proxy_target("wk2", 80)
        self.assertEqual(res2[0], 409)
        self.assertEqual(db.get("wk2")["state"], "suspended")  # 未被唤醒

        # ③ slept 但未 opt-in autostart → 不唤醒,409
        db.put({"id": "wk3", "tenant_id": "t1", "state": "slept",
                "driver": "firecracker", "node": "10.0.1.5",
                "services": [{"port": 80}],   # 无 autostart
                "updated_at": db._utcnow()})
        res3 = app.resolve_proxy_target("wk3", 80)
        self.assertEqual(res3[0], 409)


# ────────────────────────────────────────────────
# Runner
# ────────────────────────────────────────────────

def _load_node_agent_proxy_tests():
    """加载 node-agent/proxy_response_test(连带 node-agent/main.py),复用其原始 socket 测试工具,
    并用真实 node-agent Handler 做两跳测试。两边 observability 用同名 Prometheus 指标,
    加载期间临时清空默认 registry,结束后原样恢复(只影响测试进程)。"""
    import importlib.util
    from prometheus_client import REGISTRY
    na_dir = os.path.join(_ROOT, "node-agent")
    saved = (dict(REGISTRY._collector_to_names), dict(REGISTRY._names_to_collectors))
    REGISTRY._collector_to_names.clear()
    REGISTRY._names_to_collectors.clear()
    sys.path.insert(0, na_dir)
    try:
        spec = importlib.util.spec_from_file_location(
            "node_agent_proxy_response_test", os.path.join(na_dir, "proxy_response_test.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(na_dir)
        REGISTRY._collector_to_names.clear()
        REGISTRY._names_to_collectors.clear()
        REGISTRY._collector_to_names.update(saved[0])
        REGISTRY._names_to_collectors.update(saved[1])


class TestProxyResponseStreaming(unittest.TestCase):
    """/s/ 网关反代响应:流式转发、大小上限、总时限(含向客户端写)、WS 握手校验,
    以及 控制面 → 真实 node-agent Handler → guest 两跳(Continuum #9, CWE-770)。
    resolve_proxy_target 直接打桩,不依赖 DB / reconcile。"""

    @classmethod
    def setUpClass(cls):
        cls.na = _load_node_agent_proxy_tests()

    def setUp(self):
        from http.server import ThreadingHTTPServer
        from sandbox_api import app as app_module
        self.app = app_module
        self.targets: dict[str, str] = {}
        self._patches = [patch.object(
            app_module, "resolve_proxy_target",
            lambda sid, port: (200, self.targets[sid], f"/proxy/{sid}/{port}")
            if sid in self.targets else (404, {"error": "not found"}))]
        for p in self._patches:
            p.start()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), app_module.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self._closers = [self.srv.server_close]

    def tearDown(self):
        self.srv.shutdown()
        for c in self._closers:
            c()
        for p in self._patches:
            p.stop()

    def target(self, sid: str, handler) -> str:
        """sid 直连一个原始上游(扮演 node-agent);返回 /s/ 路径。"""
        up = self.na.start_raw_upstream(handler)
        self._closers.append(up.close)
        self.targets[sid] = f"127.0.0.1:{up.getsockname()[1]}"
        return f"/s/{sid}/80/x"

    def two_hop(self, sid: str, guest_handler, signed: bool = False) -> str:
        """sid → 真实 node-agent Handler → 原始 guest 上游;返回 /s/ 路径。
        signed=False:node-agent 鉴权打桩;True:真实 HMAC 校验(与控制面同一把密钥)+ 来源白名单。"""
        from http.server import ThreadingHTTPServer
        agent = self.na.agent
        guest = self.na.start_raw_upstream(guest_handler)
        self._closers.append(guest.close)
        if signed:
            auth = (patch.object(agent, "_AUTH", agent.agent_auth.Verifier(
                        os.environ["NODE_AGENT_AUTH_KEY"].encode())),
                    patch.object(agent, "ALLOWED_CALLER_CIDR", "127.0.0.1/32"))
        else:
            auth = (patch.object(agent.Handler, "_authorize", lambda h: True),
                    patch.object(agent.agent_auth, "body_matches", lambda raw, sha: True))
        for p in (*auth,
                  patch.object(agent, "_guest_target_for", lambda s: ("127.0.0.1", "fctap0")),
                  patch.object(agent, "_connect_guest",
                               lambda ip, port, tap, timeout: socket.create_connection(
                                   (ip, port), timeout=timeout))):
            p.start()
            self._patches.append(p)
        node = ThreadingHTTPServer(("127.0.0.1", 0), agent.Handler)
        threading.Thread(target=node.serve_forever, daemon=True).start()
        self._closers.extend([node.shutdown, node.server_close])
        self.targets[sid] = f"127.0.0.1:{node.server_address[1]}"
        return f"/s/{sid}/{guest.getsockname()[1]}/x"

    def test_small_response_passthrough(self):
        path = self.target("st-small", lambda c, _: c.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nCache-Control: no-store\r\nX-A: b\r\n\r\nhello"))
        r = self.na.http_get(self.port, path)
        self.assertEqual((r["status"], r["body"], r["complete"]), (200, b"hello", True))
        self.assertEqual(r["headers"]["cache-control"], "no-store")
        self.assertNotIn("x-a", r["headers"])   # 非白名单 guest 头不透传(Continuum #7)

    def test_declared_oversize_rejected_with_502(self):
        def h(c, _):
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 900000000\r\n\r\n")
            for _ in range(64):
                c.sendall(b"x" * 65536)

        path = self.target("st-declared", h)
        with patch.object(self.app, "MAX_PROXY_RESPONSE_BYTES", 256 * 1024):
            r = self.na.http_get(self.port, path)
        self.assertEqual(r["status"], 502)
        self.assertLess(len(r["body"]), 4096)

    def test_endless_chunked_cut_at_cap(self):
        path = self.target("st-endless", self.na.chunked_endless())
        with patch.object(self.app, "MAX_PROXY_RESPONSE_BYTES", 256 * 1024):
            r = self.na.http_get(self.port, path)
        self.assertEqual(r["status"], 200)
        self.assertLessEqual(len(r["body"]), 256 * 1024)
        self.assertFalse(r["complete"])
        self.assertNotEqual(r["end"], "timeout", "gateway must actually close the connection")
        self.assertLess(r["elapsed"], 4)

    def test_slow_drip_cut_at_total_deadline(self):
        path = self.target("st-drip", self.na.chunked_drip())
        with patch.object(self.app, "PROXY_RESPONSE_DEADLINE_S", 1.5):
            r = self.na.http_get(self.port, path)
        self.assertEqual(r["status"], 200)
        self.assertFalse(r["complete"])
        self.assertNotEqual(r["end"], "timeout")
        self.assertLess(r["elapsed"], 4)

    def test_slow_drip_headers_cut_at_total_deadline(self):
        path = self.target("st-hdrip", self.na.header_drip())
        with patch.object(self.app, "PROXY_RESPONSE_DEADLINE_S", 1.5):
            r = self.na.http_get(self.port, path)
        self.assertEqual(r["status"], 502)
        self.assertLess(r["elapsed"], 4)

    def test_downstream_write_bounded_by_deadline(self):
        """客户端不读:控制面向客户端的阻塞写必须在总时限内结束(控制面 Handler 无 socket 超时)。"""
        done: list[float] = []
        orig = self.app.Handler._maybe_proxy

        def wrapped(handler):
            try:
                return orig(handler)
            finally:
                done.append(time.monotonic())

        path = self.target("st-stall", self.na.chunked_endless(max_chunks=4000))
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        with patch.object(self.app, "PROXY_RESPONSE_DEADLINE_S", 1.5), \
             patch.object(self.app.Handler, "_maybe_proxy", wrapped):
            s.connect(("127.0.0.1", self.port))
            t0 = time.monotonic()
            s.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            while not done and time.monotonic() - t0 < 8:
                time.sleep(0.05)  # nosemgrep: arbitrary-sleep -- 测试:故意不读,等待 handler 结束
        s.close()
        self.assertTrue(done, "gateway handler still blocked writing to a non-reading client")
        self.assertLess(done[0] - t0, 4)

    def _ws_expect_502(self, sid, handler):
        buf, sock = self.na.ws_connect(self.port, self.target(sid, handler))
        sock.close()
        self.assertTrue(buf.startswith(b"HTTP/1.0 502"), buf[:80])
        self.assertLess(len(buf), 4096)

    def test_ws_non_101_reply_not_tunneled(self):
        def h(c, _):
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 900000000\r\n\r\n")
            for _ in range(64):
                c.sendall(b"x" * 65536)
        self._ws_expect_502("st-ws", h)

    def test_ws_status_only_101_rejected(self):
        self._ws_expect_502("st-ws101", lambda c, _: c.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\n\r\n"))

    def test_ws_tunnel_write_to_non_reading_client_is_bounded(self):
        done: list[float] = []
        orig = self.app.Handler._tunnel_ws

        def wrapped(handler, *a):
            try:
                return orig(handler, *a)
            finally:
                done.append(time.monotonic())

        def guest(c, _):
            c.sendall(self.na.ws_101())
            for _ in range(4000):
                c.sendall(b"x" * 65536)

        path = self.target("st-wsstall", guest)
        with patch.object(self.app, "WS_TUNNEL_WRITE_TIMEOUT_S", 1.0), \
             patch.object(self.app.Handler, "_tunnel_ws", wrapped):
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            s.connect(("127.0.0.1", self.port))
            t0 = time.monotonic()
            s.sendall((f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\n"
                       f"Upgrade: websocket\r\nSec-WebSocket-Key: {self.na.WS_KEY}\r\n\r\n").encode())
            while not done and time.monotonic() - t0 < 8:
                time.sleep(0.05)  # nosemgrep: arbitrary-sleep -- 测试:故意不读,等待 handler 结束
            s.close()
        self.assertTrue(done, "gateway ws tunnel still blocked writing to a non-reading client")
        self.assertLess(done[0] - t0, 5)

    def test_http10_unknown_length_spooled_or_502(self):
        path = self.target("st-h10", lambda c, _: c.sendall(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n"))
        r = self.na.http_get(self.port, path, version="HTTP/1.0")
        self.assertEqual((r["status"], r["body"], r["headers"].get("content-length")), (200, b"abc", "3"))
        path = self.target("st-h10cap", self.na.chunked_endless())
        with patch.object(self.app, "PROXY_HTTP10_SPOOL_BYTES", 256 * 1024):
            r = self.na.http_get(self.port, path, version="HTTP/1.0")
        self.assertEqual(r["status"], 502)
        path = self.target("st-h10drip", self.na.chunked_drip())
        with patch.object(self.app, "PROXY_RESPONSE_DEADLINE_S", 1.5):
            r = self.na.http_get(self.port, path, version="HTTP/1.0")
        self.assertEqual(r["status"], 502)
        self.assertLess(r["elapsed"], 4)

    def test_two_hop_signed_strips_credentials_and_auth_challenges(self):
        """client → 控制面 → 真实 node-agent(真实签名校验)→ guest:网关凭证头两跳都不到达 guest,
        guest 的 WWW-Authenticate / Proxy-Authenticate 质询(无法满足)也不回给客户端。"""
        seen: list[bytes] = []

        def guest(c, head):
            seen.append(head.lower())
            c.sendall(b"HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm=\"guest\"\r\n"
                      b"Proxy-Authenticate: Basic realm=\"p\"\r\nContent-Length: 4\r\n\r\nnope")

        path = self.two_hop("th-cred", guest, signed=True)
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer admin-key-LEAK\r\n"
                   "Proxy-Authorization: Basic cHJveHk6eA==\r\nX-Sbx-Token: gw-token-LEAK\r\n"
                   "X-Custom: keep\r\nConnection: close\r\n\r\n").encode())
        buf = b""
        while d := s.recv(65536):
            buf += d
        s.close()
        self.assertTrue(buf.startswith(b"HTTP/1.1 401") or buf.startswith(b"HTTP/1.0 401"), buf[:80])
        head = buf.partition(b"\r\n\r\n")[0].lower()
        self.assertNotIn(b"www-authenticate", head)
        self.assertNotIn(b"proxy-authenticate", head)
        self.assertEqual(len(seen), 1)          # 签名校验通过,确实到达 guest
        for needle in (b"authorization:", b"x-sbx-token:", b"leak"):
            self.assertNotIn(needle, seen[0])
        for h in self.app.node_agent_auth.AUTH_HEADERS:   # 控制面的签名头也不泄露给 guest
            self.assertNotIn(h.encode() + b":", seen[0])
        self.assertIn(b"x-custom: keep", seen[0])

    def test_signed_node_agent_ws_101_has_no_guest_auth_challenge(self):
        """直接检查签名调用 node-agent /proxy/ 的 101 响应:guest 质询头不回给调用方,握手头与帧原样。"""
        from sandbox_api import node_agent_auth

        def guest(c, _):
            c.sendall(self.na.ws_101()[:-2] + b"WWW-Authenticate: Basic realm=\"g\"\r\n"
                      b"Proxy-Authenticate: Basic\r\n\r\nFRAME")
        gw_path = self.two_hop("th-ws-chal", guest, signed=True)
        node_host = self.targets["th-ws-chal"]
        up_path = "/proxy/th-ws-chal/" + gw_path.split("/")[3] + "/x"
        signed = node_agent_auth.signed_headers("GET", up_path)
        host, _, port = node_host.partition(":")
        s = socket.create_connection((host, int(port)), timeout=10)
        s.sendall((f"GET {up_path} HTTP/1.1\r\nHost: {node_host}\r\nConnection: Upgrade\r\n"
                   f"Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
                   f"Sec-WebSocket-Key: {self.na.WS_KEY}\r\n"
                   + "".join(f"{k}: {v}\r\n" for k, v in signed.items()) + "\r\n").encode())
        buf = b""
        try:
            while not buf.endswith(b"FRAME"):
                d = s.recv(4096)
                if not d:
                    break
                buf += d
        finally:
            s.close()
        head, _, rest = buf.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 101"), buf[:120])
        self.assertNotIn(b"authenticate", head.lower())
        self.assertIn(b"Sec-WebSocket-Accept: " + self.na.WS_ACCEPT.encode(), head)
        self.assertEqual(rest, b"FRAME")

    def test_gateway_drops_guest_auth_challenge_on_http_and_ws(self):
        """单跳(上游直接回给网关):401 的质询头、101 握手里的质询头都不透传。"""
        path = self.target("st-chal", lambda c, _: c.sendall(
            b"HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Bearer realm=\"g\"\r\n"
            b"Content-Length: 0\r\n\r\n"))
        r = self.na.http_get(self.port, path)
        self.assertEqual(r["status"], 401)
        self.assertNotIn("www-authenticate", r["headers"])

        def ws_guest(c, _):
            c.sendall(self.na.ws_101()[:-2] + b"WWW-Authenticate: Basic realm=\"g\"\r\n\r\n")
        buf, sock = self.na.ws_connect(self.port, self.target("st-wschal", ws_guest))
        sock.close()
        self.assertTrue(buf.startswith(b"HTTP/1.1 101"), buf[:80])
        self.assertNotIn(b"www-authenticate", buf.lower())

    def test_two_hop_websocket_handshake_and_echo(self):
        """client → 控制面 → 真实 node-agent → guest:合法 101 握手两跳都校验通过并能双向透传。"""
        path = self.two_hop("th-ws", self.na.ws_echo_guest)
        buf, sock = self.na.ws_connect(self.port, path)
        try:
            self.assertTrue(buf.startswith(b"HTTP/1.1 101"), buf[:80])
            self.assertIn(b"Sec-WebSocket-Accept: " + self.na.WS_ACCEPT.encode(), buf)
            self.assertIn(b"echo:ping", self.na.ws_ping(sock, buf))
        finally:
            sock.close()

    def test_two_hop_streams_first_chunk_before_upstream_eof(self):
        """两跳都不缓冲:guest 发出首块后挂起,客户端必须在 guest 结束前就收到首块。"""
        released = threading.Event()
        released_by_client = []

        def guest(c, _):
            c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nfirst\r\n")
            released_by_client.append(released.wait(5))
            c.sendall(b"4\r\nlast\r\n0\r\n\r\n")

        path = self.two_hop("th-stream", guest)
        r = self.na.http_get(self.port, path,
                             on_data=lambda buf: b"first" in buf and released.set())
        self.assertEqual(released_by_client, [True], "first chunk only arrived after upstream EOF")
        self.assertEqual((r["status"], r["body"], r["complete"]), (200, b"firstlast", True))

    def test_two_hop_truncation_is_visible_to_client(self):
        """guest 发一块后不发结束块就断开:两跳都中止,客户端看到不完整的 chunked 响应。"""
        path = self.two_hop("th-trunc", lambda c, _: c.sendall(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n"))
        r = self.na.http_get(self.port, path)
        self.assertEqual(r["status"], 200)
        self.assertFalse(r["complete"])
        self.assertNotEqual(r["end"], "timeout")
        self.assertLess(r["elapsed"], 4)

    def test_two_hop_node_cap_truncates(self):
        path = self.two_hop("th-cap", self.na.chunked_endless())
        with patch.object(self.na.agent, "MAX_PROXY_RESPONSE_BYTES", 256 * 1024):
            r = self.na.http_get(self.port, path)
        self.assertEqual(r["status"], 200)
        self.assertLessEqual(len(r["body"]), 256 * 1024)
        self.assertFalse(r["complete"])
        self.assertNotEqual(r["end"], "timeout")


if __name__ == "__main__":
    loader = unittest.TestLoader()
    suite  = unittest.TestSuite()

    for cls in [TestDB, TestFirecrackerDriver,
                TestAPIEndToEnd, TestAdminAggregates, TestPreviewIsolation, TestCustomImage, TestPortExposure,
                TestFileTransfer, TestWarmPool, TestAPIAuth,
                TestNodeRegistry, TestObservability, TestLeaderLock,
                TestReconcile, TestAutoSleep, TestProxyResponseStreaming]:
        suite.addTests(loader.loadTestsFromTestCase(cls))

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
