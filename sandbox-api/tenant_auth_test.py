#!/usr/bin/env python3
"""控制面 API key → tenant 绑定与跨租户隔离回归测试。

关键:API_KEYS 在 import app **之前**经环境变量注入,走真实的启动解析路径,
不直接改 _API_KEYS / _KEY_TENANT 内部变量 —— 这样才能覆盖"解析器把原始
key:tenant 条目当成合法 token"这类启动期缺陷。

运行(项目根):python3 sandbox-api/tenant_auth_test.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

ALICE_KEY = "k1-alice-secret"
BOB_KEY = "k2-bob-secret"
ADMIN_KEY = "adm-secret"

os.environ.update({
    "AWS_DEFAULT_REGION":    "us-east-1",
    "AWS_ACCESS_KEY_ID":     "test",
    "AWS_SECRET_ACCESS_KEY": "test",
    "DYNAMODB_TABLE":        "sandboxes",
    "DYNAMODB_EVENTS_TABLE": "sandbox_events",
    "DYNAMODB_TAPIDX_TABLE": "sandbox_tap_idx",
    "DYNAMODB_NODES_TABLE":  "sandbox_nodes",
    "DYNAMODB_LOCKS_TABLE":  "sandbox_locks",
    "SANDBOX_DRIVER":        "firecracker",
    "FC_NODES":              "127.0.0.1:1",
    "WARM_POOL_SIZE":        "0",
    "WARM_POOL_REFILL_S":    "9999",
    "RECONCILE_EVERY_S":     "9999",
    "AUTO_SLEEP_ENABLED":    "0",
    "AUTO_SNAPSHOT_BASE":    "0",
    "NODE_AGENT_AUTH_KEY":   "tenant-auth-test-node-agent-key-0123456789",
    # 生产形态:key:tenant 绑定 + 一个裸 key(= default 租户 = admin),
    # 混入空白/空条目/非法条目,验证解析器只接受合法 key 部分。
    "API_KEYS": (
        f" {ALICE_KEY}:alice , {BOB_KEY} : bob ,, {ADMIN_KEY} ,"
        " :orphan-tenant , dangling-key: "
    ),
})
os.environ.pop("ALLOW_UNAUTHENTICATED", None)

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

_MOCK = mock_aws()
_MOCK.start()


def _create_tables() -> None:
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    ddb.create_table(
        TableName="sandboxes", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": n, "AttributeType": "S"}
            for n in ("id", "tenant_id", "updated_at", "idempotency_key",
                      "pool_state", "driver")
        ],
        GlobalSecondaryIndexes=[
            {"IndexName": "tenant_id-updated_at-index",
             "KeySchema": [{"AttributeName": "tenant_id", "KeyType": "HASH"},
                           {"AttributeName": "updated_at", "KeyType": "RANGE"}],
             "Projection": {"ProjectionType": "ALL"}},
            {"IndexName": "idempotency_key-index",
             "KeySchema": [{"AttributeName": "idempotency_key", "KeyType": "HASH"}],
             "Projection": {"ProjectionType": "ALL"}},
            {"IndexName": "pool_state-driver-index",
             "KeySchema": [{"AttributeName": "pool_state", "KeyType": "HASH"},
                           {"AttributeName": "driver", "KeyType": "RANGE"}],
             "Projection": {"ProjectionType": "ALL"}},
        ],
    )
    ddb.create_table(
        TableName="sandbox_events", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"},
                   {"AttributeName": "ts", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"},
                              {"AttributeName": "ts", "AttributeType": "S"}],
    )
    ddb.create_table(
        TableName="sandbox_tap_idx", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "node", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "node", "AttributeType": "S"}],
    )
    ddb.Table("sandbox_tap_idx").put_item(Item={"node": "global", "next_idx": 0})
    for name, key in (("sandbox_nodes", "node_id"), ("sandbox_locks", "lock_id")):
        ddb.create_table(
            TableName=name, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
        )


_create_tables()

# 必须在 env 设置之后才 import app;若同进程已被其他测试 import 过(env 不同),
# 丢弃缓存模块以重新执行启动解析。
sys.modules.pop("sandbox_api.app", None)
from sandbox_api import app  # noqa: E402
from sandbox_api import db  # noqa: E402


class _FakeDriver:
    """记录调用;任何跨租户请求都不应到达这里。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def capabilities(self):
        return app._driver.capabilities()

    def create(self, sid, spec, pool=None):
        self.calls.append(("create", sid))
        return {"node": "127.0.0.1", "guest_ip": "172.18.0.2"}

    def exec(self, sid, record, cmd):
        self.calls.append(("exec", sid))
        return 0, "b2s=", ""

    def destroy(self, sid, record):
        self.calls.append(("destroy", sid))

    def suspend(self, sid, record):
        self.calls.append(("suspend", sid))
        return {"snapshot_type": "Full"}

    def resume(self, sid, record):
        self.calls.append(("resume", sid))
        return {"node": "127.0.0.1"}

    def get_runtime_state(self, sid, record):
        self.calls.append(("locate", sid))
        return "running"


def _seed(sid: str, tenant: str) -> None:
    now = db._utcnow()
    db.put({"id": sid, "tenant_id": tenant, "state": "running",
            "driver": "firecracker", "node": "127.0.0.1",
            "created_at": now, "updated_at": now, "last_active_at": now})


class TenantAuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.driver = _FakeDriver()
        app._driver = cls.driver
        app._warm_pool.can_claim = lambda *a, **kw: False
        cls.srv = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()

    def setUp(self) -> None:
        for sid in ("sbx-alice", "sbx-bob"):
            db.delete(sid)
        _seed("sbx-alice", "alice")
        _seed("sbx-bob", "bob")
        self.driver.calls.clear()

    def call(self, method, path, body=None, token=None, raw_auth=None):
        headers = {"Content-Type": "application/json"}
        if raw_auth is not None:
            headers["Authorization"] = raw_auth
        elif token is not None:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data,
            headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    # ---------- 启动解析 ----------

    def test_startup_parse_seeds_only_key_part(self):
        self.assertFalse(app._ALLOW_UNAUTH)
        self.assertEqual(app._KEY_TENANT, {
            ALICE_KEY: "alice", BOB_KEY: "bob", ADMIN_KEY: "default"})
        self.assertEqual(app._API_KEYS, {ALICE_KEY, BOB_KEY, ADMIN_KEY})
        for raw in (f"{ALICE_KEY}:alice", f"{BOB_KEY}:bob", f"{BOB_KEY} : bob",
                    ":orphan-tenant", "dangling-key", "dangling-key:", ""):
            self.assertNotIn(raw, app._API_KEYS)
            self.assertNotIn(raw, app._KEY_TENANT)

    def test_parse_api_keys_edge_cases(self):
        self.assertEqual(app._parse_api_keys(""), {})
        self.assertEqual(app._parse_api_keys(" a : t1 ,b,, :x, y: ,c:d:e"),
                         {"a": "t1", "b": "default", "c": "d:e"})
        # 同一 key 绑定到不同租户 → 视为配置错误,整个 key 失效(fail closed)
        self.assertEqual(app._parse_api_keys("a:t1,a:t2,b:t3"), {"b": "t3"})

    # ---------- 原始 key:tenant 条目不再是有效 token ----------

    def test_raw_key_tenant_entry_rejected(self):
        for tok in (f"{ALICE_KEY}:alice", f"{ALICE_KEY}:bob",
                    f"{ALICE_KEY}:default", ":orphan-tenant", "dangling-key"):
            with self.subTest(tok=tok):
                for method, path, body in (
                    ("GET", "/sandboxes", None),
                    ("GET", "/sandboxes/sbx-bob", None),
                    ("POST", "/sandboxes/sbx-bob/exec", {"cmd": "id"}),
                    ("DELETE", "/sandboxes/sbx-bob", None),
                    ("GET", "/admin/sandboxes", None),
                ):
                    code, _ = self.call(method, path, body, token=tok)
                    self.assertEqual(code, 401, (tok, method, path))
        self.assertEqual(self.driver.calls, [])
        self.assertIsNotNone(db.get("sbx-bob"))

    def test_missing_or_malformed_auth_rejected(self):
        self.assertEqual(self.call("GET", "/sandboxes")[0], 401)
        self.assertEqual(self.call("GET", "/sandboxes", token="nope")[0], 401)
        self.assertEqual(self.call("GET", "/sandboxes", raw_auth=ALICE_KEY)[0], 401)
        self.assertEqual(self.call("GET", "/sandboxes", raw_auth="Bearer ")[0], 401)
        # 公开路径仍可匿名访问
        self.assertEqual(self.call("GET", "/")[0], 200)

    # ---------- 租户 key 只能看/操作自己的沙盒 ----------

    def test_list_is_bound_to_caller_tenant(self):
        for path in ("/sandboxes", "/sandboxes?tenant_id=alice"):
            code, body = self.call("GET", path, token=ALICE_KEY)
            self.assertEqual(code, 200)
            self.assertIn("sbx-alice", {s["id"] for s in body["sandboxes"]})
            self.assertEqual({s["tenant_id"] for s in body["sandboxes"]}, {"alice"})
        code, _ = self.call("GET", "/sandboxes?tenant_id=bob", token=ALICE_KEY)
        self.assertEqual(code, 403)

    def test_own_sandbox_allowed(self):
        self.assertEqual(self.call("GET", "/sandboxes/sbx-alice", token=ALICE_KEY)[0], 200)
        self.assertEqual(self.call("GET", "/sandboxes/sbx-alice/locate", token=ALICE_KEY)[0], 200)
        self.assertEqual(self.call("GET", "/sandboxes/sbx-alice/wait?timeout=1",
                                   token=ALICE_KEY)[0], 200)
        self.assertEqual(self.call("POST", "/sandboxes/sbx-alice/exec", {"cmd": "id"},
                                   token=ALICE_KEY)[0], 200)
        self.assertEqual(self.call("DELETE", "/sandboxes/sbx-alice", token=ALICE_KEY)[0], 200)
        self.assertIsNone(db.get("sbx-alice"))

    def test_cross_tenant_access_forbidden(self):
        cases = [
            ("GET", "/sandboxes/sbx-bob", None),
            ("GET", "/sandboxes/sbx-bob/locate", None),
            ("GET", "/sandboxes/sbx-bob/wait?state=running&timeout=1", None),
            ("GET", "/sandboxes/sbx-bob/files?path=/etc/hostname", None),
            ("PUT", "/sandboxes/sbx-bob/files?path=/tmp/x", {"content_b64": "eA=="}),
            ("POST", "/sandboxes/sbx-bob/exec", {"cmd": "id"}),
            ("POST", "/sandboxes/sbx-bob/suspend", None),
            ("POST", "/sandboxes/sbx-bob/resume", None),
            ("DELETE", "/sandboxes/sbx-bob", None),
        ]
        for method, path, body in cases:
            with self.subTest(method=method, path=path):
                code, resp = self.call(method, path, body, token=ALICE_KEY)
                self.assertEqual(code, 403, resp)
                self.assertNotIn("tenant_id", resp)
        self.assertEqual(self.driver.calls, [])
        self.assertEqual(db.get("sbx-bob")["state"], "running")

    # ---------- create 强制使用调用方租户 ----------

    def test_create_forces_caller_tenant(self):
        code, rec = self.call("POST", "/sandboxes", {"cpu": 1, "mem_mib": 256},
                              token=ALICE_KEY)
        self.assertEqual(code, 201, rec)
        self.assertEqual(rec["tenant_id"], "alice")
        code, rec = self.call("POST", "/sandboxes",
                              {"cpu": 1, "mem_mib": 256, "tenant_id": "alice"},
                              token=ALICE_KEY)
        self.assertEqual(code, 201, rec)
        self.assertEqual(rec["tenant_id"], "alice")
        n = len(self.driver.calls)
        code, _ = self.call("POST", "/sandboxes",
                            {"cpu": 1, "mem_mib": 256, "tenant_id": "bob"},
                            token=ALICE_KEY)
        self.assertEqual(code, 403)
        self.assertEqual(len(self.driver.calls), n)

    def test_idempotency_key_not_shared_across_tenants(self):
        code, bob_rec = self.call("POST", "/sandboxes",
                                  {"cpu": 1, "mem_mib": 256, "idempotency_key": "idem-x"},
                                  token=BOB_KEY)
        self.assertEqual(code, 201)
        code, resp = self.call("POST", "/sandboxes",
                               {"cpu": 1, "mem_mib": 256, "idempotency_key": "idem-x"},
                               token=ALICE_KEY)
        self.assertEqual(code, 409)
        self.assertNotIn("id", resp)
        # 同租户重放仍返回原记录
        code, again = self.call("POST", "/sandboxes",
                                {"cpu": 1, "mem_mib": 256, "idempotency_key": "idem-x"},
                                token=BOB_KEY)
        self.assertEqual(code, 200)
        self.assertEqual(again["id"], bob_rec["id"])

    # ---------- admin ----------

    def test_admin_endpoints_require_admin_key(self):
        for path in ("/admin/sandboxes", "/admin/nodes", "/admin/stats",
                     "/admin/events", "/admin/images"):
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path, token=ALICE_KEY)[0], 403)
                self.assertEqual(self.call("GET", path, token=BOB_KEY)[0], 403)
        code, body = self.call("GET", "/admin/sandboxes", token=ADMIN_KEY)
        self.assertEqual(code, 200)
        self.assertTrue({"sbx-alice", "sbx-bob"} <= {s["id"] for s in body["sandboxes"]})

    def test_admin_key_cross_tenant(self):
        self.assertEqual(self.call("GET", "/sandboxes/sbx-bob", token=ADMIN_KEY)[0], 200)
        code, body = self.call("GET", "/sandboxes?tenant_id=bob", token=ADMIN_KEY)
        self.assertEqual(code, 200)
        self.assertIn("sbx-bob", {s["id"] for s in body["sandboxes"]})
        self.assertEqual({s["tenant_id"] for s in body["sandboxes"]}, {"bob"})
        code, rec = self.call("POST", "/sandboxes",
                              {"cpu": 1, "mem_mib": 256, "tenant_id": "bob"},
                              token=ADMIN_KEY)
        self.assertEqual(code, 201)
        self.assertEqual(rec["tenant_id"], "bob")

    # ---------- 无租户路径 fail closed ----------

    def test_no_tenant_fails_closed_unless_allow_unauth(self):
        rec = {"id": "x", "tenant_id": "bob"}
        self.assertIsNotNone(app._check_tenant_access(rec, None))
        self.assertFalse(app._caller_is_admin(None))
        orig = app._ALLOW_UNAUTH
        try:
            app._ALLOW_UNAUTH = True
            self.assertIsNone(app._check_tenant_access(rec, None))
            self.assertTrue(app._caller_is_admin(None))
        finally:
            app._ALLOW_UNAUTH = orig


if __name__ == "__main__":
    unittest.main(verbosity=2)
