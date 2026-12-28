#!/usr/bin/env python3
"""控制面 API key → tenant 绑定与跨租户隔离回归测试。

关键:API_KEYS 在 import app **之前**经环境变量注入,走真实的启动解析路径,
不直接改 _API_KEYS / _KEY_TENANT 内部变量 —— 这样才能覆盖"解析器把原始
key:tenant 条目当成合法 token"这类启动期缺陷。

运行(项目根):python3 sandbox-api/tenant_auth_test.py
"""
from __future__ import annotations

import http.client
import http.server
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

_TEST_ENV = {
    "AWS_DEFAULT_REGION":    "us-east-1",
    "AWS_REGION":            "us-east-1",
    "AWS_ACCESS_KEY_ID":     "test",
    "AWS_SECRET_ACCESS_KEY": "test",
    "DYNAMODB_TABLE":        "sandboxes",
    "DYNAMODB_EVENTS_TABLE": "sandbox_events",
    "DYNAMODB_TAPIDX_TABLE": "sandbox_tap_idx",
    "DYNAMODB_NODES_TABLE":  "sandbox_nodes",
    "DYNAMODB_LOCKS_TABLE":  "sandbox_locks",
    "SANDBOX_DRIVER":        "firecracker",
    "FC_NODES":              "127.0.0.1:1",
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
    # 本 fixture 只用假 driver + Moto:显式关闭 CRD 控制,绝不走真实 CRD store / kubeconfig。
    "CRD_CONTROL_ENABLED":   "0",
}

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402
from unittest import mock  # noqa: E402

# 以下全局在 setUpModule 中赋值、tearDownModule 中清理;导入本模块不产生任何副作用
# (不改环境变量、不启动 Moto、不导入/替换 app、不启动后台线程或 server)。
app = None
db = None
Capabilities = None
_MOCK = None
_STATE: dict = {}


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



class _CRDGuardError(AssertionError):
    pass


def _forbid_k8s(*_a, **_kw):
    raise _CRDGuardError("tenant_auth_test must never load Kubernetes configuration")


def setUpModule() -> None:
    import importlib

    import sandbox_api

    _STATE["env"] = dict(os.environ)
    _STATE["app_mod"] = sys.modules.get("sandbox_api.app")
    _STATE["app_attr"] = sandbox_api.__dict__.get("app")
    try:
        os.environ.update(_TEST_ENV)
        os.environ.pop("ALLOW_UNAUTHENTICATED", None)
        os.environ.pop("NODE_AGENT_AUTH_KEY_FILE", None)  # 只用上面的内联 key

        global _MOCK, app, db, Capabilities
        _MOCK = mock_aws()
        _MOCK.start()
        _create_tables()

        # 任何 Kubernetes 配置加载都视为测试缺陷;后台循环(reconcile / warm pool)不启动。
        from kubernetes import config as k8s_config
        from sandbox_api.reconcile import Reconciler
        from sandbox_api.warm_pool import WarmPool
        from sandbox_api import node_agent_auth
        # 签名密钥缓存是独立模块级状态:本 fixture 期间用自己的 key(None → 重新从 env 加载),
        # 结束后 mock 自动还原原值,不污染后续套件。
        patches = [
            mock.patch.object(node_agent_auth, "_KEY_CACHE", None),
            mock.patch.object(k8s_config, "load_incluster_config", _forbid_k8s),
            mock.patch.object(k8s_config, "load_kube_config", _forbid_k8s),
            mock.patch.object(Reconciler, "start_loop", lambda self: None),
            mock.patch.object(WarmPool, "start_replenish_loop", lambda self, *a, **k: None),
        ]
        for p in patches:
            p.start()
        _STATE["patches"] = patches

        # 丢弃缓存模块**以及**包上缓存的 app 属性,以便在上面的 env 下重新执行启动解析。
        sys.modules.pop("sandbox_api.app", None)
        if "app" in sandbox_api.__dict__:
            delattr(sandbox_api, "app")
        app = importlib.import_module("sandbox_api.app")
        from sandbox_api import db as _db
        from sandbox_api.driver import Capabilities as _Caps
        db, Capabilities = _db, _Caps

        assert db.REGION == "us-east-1", f"db region {db.REGION!r} does not match the mock tables"
        _assert_crd_off()
    except BaseException:
        tearDownModule()
        raise


def _assert_crd_off() -> None:
    assert app._CRD_CONTROL_ENABLED is False, "CRD control must be off in this fixture"
    assert app._crd_store is None, "fixture must not have a real CRD store"


def tearDownModule() -> None:
    import sandbox_api

    for p in reversed(_STATE.pop("patches", [])):
        p.stop()
    global _MOCK, app, db, Capabilities
    if _MOCK is not None:
        _MOCK.stop()
        _MOCK = None
    sys.modules.pop("sandbox_api.app", None)
    if "app" in sandbox_api.__dict__:
        delattr(sandbox_api, "app")
    if _STATE.get("app_mod") is not None:
        sys.modules["sandbox_api.app"] = _STATE["app_mod"]
    if _STATE.get("app_attr") is not None:
        sandbox_api.app = _STATE["app_attr"]
    if "env" in _STATE:
        os.environ.clear()
        os.environ.update(_STATE.pop("env"))
    _STATE.pop("app_mod", None)
    _STATE.pop("app_attr", None)
    app = db = Capabilities = None



class _FakeDriver:
    """记录调用;任何跨租户请求都不应到达这里。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def capabilities(self):
        return Capabilities(suspend_resume=True, warm_pool=False, migrate=False)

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


def _seed(sid: str, tenant: str, **extra) -> None:
    now = db._utcnow()
    db.put({"id": sid, "tenant_id": tenant, "state": "running",
            "driver": "firecracker", "node": "127.0.0.1",
            "created_at": now, "updated_at": now, "last_active_at": now, **extra})


class _Headers:
    """最小化 handler 替身:只带 headers,用于直接测 _bearer_token。"""

    def __init__(self, *values: str) -> None:
        self.headers = http.client.HTTPMessage()
        for v in values:
            self.headers["Authorization"] = v


class _CaptureUpstream(http.server.BaseHTTPRequestHandler):
    """假 node-agent:记录收到的路径与请求头。"""
    seen: list[tuple[str, dict]] = []

    def do_GET(self):
        _CaptureUpstream.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class TenantAuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        _assert_crd_off()
        cls._orig_driver = app._driver
        cls._orig_can_claim = app._warm_pool.__dict__.get("can_claim")
        cls.driver = _FakeDriver()
        app._driver = cls.driver
        app._warm_pool.can_claim = lambda *a, **kw: False
        cls.srv = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.port = cls.srv.server_address[1]
        cls._srv_thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls._srv_thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()
        cls._srv_thread.join(timeout=5)
        app._driver = cls._orig_driver
        if cls._orig_can_claim is None:
            app._warm_pool.__dict__.pop("can_claim", None)
        else:
            app._warm_pool.can_claim = cls._orig_can_claim

    def setUp(self) -> None:
        _assert_crd_off()
        for sid in ("sbx-alice", "sbx-bob", "sbx-bob-slept", "sbx-bob-px"):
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

    # ---------- wait:任何 timeout 都不向非属主泄露状态 ----------

    def test_wait_foreign_sandbox_any_timeout_forbidden(self):
        for t in ("0", "1"):
            with self.subTest(timeout=t):
                code, resp = self.call(
                    "GET", f"/sandboxes/sbx-bob/wait?state=suspended&timeout={t}",
                    token=ALICE_KEY)
                self.assertEqual(code, 403, resp)
                self.assertNotIn("current_state", resp)
                self.assertNotIn("state", resp)
        # 负数在轮询前即被拒绝,同样不带任何状态
        code, resp = self.call(
            "GET", "/sandboxes/sbx-bob/wait?state=suspended&timeout=-1", token=ALICE_KEY)
        self.assertEqual(code, 400, resp)
        self.assertNotIn("current_state", resp)
        # 直接调用(绕过 HTTP 校验)同样不放过非属主
        for t in (0, -1):
            code, resp = app.wait_sandbox("sbx-bob", "suspended", t, "alice")
            self.assertIn(code, (400, 403), resp)
            self.assertNotIn("current_state", resp)

    def test_wait_final_read_after_deadline_checks_owner(self):
        """截止后的最后一次读取同样校验归属(期间归属变化 → 403 而非 408)。"""
        from unittest import mock
        own = {"id": "sbx-alice", "tenant_id": "alice", "state": "running"}
        foreign = {"id": "sbx-alice", "tenant_id": "bob", "state": "running"}
        reads = iter([own])
        with mock.patch.object(app.db, "get",
                               side_effect=lambda sid: next(reads, foreign)):
            code, resp = app.wait_sandbox("sbx-alice", "suspended", 1, "alice")
        self.assertEqual(code, 403, resp)
        self.assertNotIn("current_state", resp)
        # 属主自己超时仍拿到 408 + 当前状态
        code, resp = self.call("GET", "/sandboxes/sbx-alice/wait?state=suspended&timeout=0",
                               token=ALICE_KEY)
        self.assertEqual(code, 408, resp)
        self.assertEqual(resp["current_state"], "running")

    def test_wait_invalid_timeout_rejected(self):
        for t in ("abc", "1.5", "%20", "-5", "1e3", "", "1_0", "+5", "%D9%A1", "0x10",
                  str(app.WAIT_MAX_TIMEOUT_S + 1)):
            for sid in ("sbx-alice", "sbx-bob"):
                with self.subTest(timeout=t, sid=sid):
                    code, resp = self.call(
                        "GET", f"/sandboxes/{sid}/wait?timeout={t}", token=ALICE_KEY)
                    self.assertEqual(code, 400, resp)
                    self.assertNotIn("current_state", resp)

    # ---------- 网关自动唤醒在鉴权开启时仍可用 ----------

    def test_gateway_auto_wake_with_auth_enabled(self):
        self.assertFalse(app._ALLOW_UNAUTH)
        _seed("sbx-bob-slept", "bob", state="slept",
              services=[{"port": 80, "autostart": True}])
        orig = app.AUTO_WAKE_TIMEOUT_S
        app.AUTO_WAKE_TIMEOUT_S = 3
        try:
            res = app.resolve_proxy_target("sbx-bob-slept", 80)
        finally:
            app.AUTO_WAKE_TIMEOUT_S = orig
        self.assertEqual(res[0], 200, res)
        self.assertIn(("resume", "sbx-bob-slept"), self.driver.calls)
        self.assertEqual(db.get("sbx-bob-slept")["state"], "running")

    def test_rejected_preview_does_not_wake(self):
        """端口策略拒绝的预览请求不得触发唤醒。"""
        _seed("sbx-bob-slept", "bob", state="slept",
              services=[{"port": 80, "autostart": True}])
        orig = app.ALLOW_ALL_PORTS
        app.ALLOW_ALL_PORTS = False
        try:
            self.assertEqual(app.resolve_proxy_target("sbx-bob-slept", 9999)[0], 403)
            self.assertEqual(app.resolve_proxy_target("sbx-bob-slept", 0)[0], 400)
        finally:
            app.ALLOW_ALL_PORTS = orig
        self.assertEqual(self.driver.calls, [])
        self.assertEqual(db.get("sbx-bob-slept")["state"], "slept")

    def test_resume_without_caller_still_denied(self):
        _seed("sbx-bob-slept", "bob", state="slept",
              services=[{"port": 80, "autostart": True}])
        code, _ = app.resume_sandbox("sbx-bob-slept")
        self.assertEqual(code, 401)
        code, _ = app.resume_sandbox("sbx-bob-slept", None)
        self.assertEqual(code, 401)
        # 与内部身份同名的字符串不是内部身份
        code, _ = app.resume_sandbox("sbx-bob-slept", "gateway-auto-wake")
        self.assertEqual(code, 403)
        code, _ = self.call("POST", "/sandboxes/sbx-bob-slept/resume")
        self.assertEqual(code, 401)
        self.assertEqual(self.driver.calls, [])
        self.assertEqual(db.get("sbx-bob-slept")["state"], "slept")

    # ---------- admin 幂等重放也按目标租户匹配 ----------

    def test_admin_idempotent_replay_matches_target_tenant(self):
        code, alice_rec = self.call("POST", "/sandboxes",
                                    {"cpu": 1, "mem_mib": 256, "idempotency_key": "idem-adm"},
                                    token=ALICE_KEY)
        self.assertEqual(code, 201)
        code, resp = self.call("POST", "/sandboxes",
                               {"cpu": 1, "mem_mib": 256, "tenant_id": "bob",
                                "idempotency_key": "idem-adm"}, token=ADMIN_KEY)
        self.assertEqual(code, 409, resp)
        self.assertNotIn("id", resp)
        self.assertNotIn("tenant_id", resp)
        code, resp = self.call("POST", "/sandboxes",
                               {"cpu": 1, "mem_mib": 256, "idempotency_key": "idem-adm"},
                               token=ADMIN_KEY)  # 缺省目标 = default ≠ alice
        self.assertEqual(code, 409, resp)
        code, again = self.call("POST", "/sandboxes",
                                {"cpu": 1, "mem_mib": 256, "tenant_id": "alice",
                                 "idempotency_key": "idem-adm"}, token=ADMIN_KEY)
        self.assertEqual(code, 200)
        self.assertEqual(again["id"], alice_rec["id"])

    # ---------- Authorization 头解析 ----------

    def test_duplicate_authorization_headers_rejected(self):
        for second in ("garbage", f"Bearer {ALICE_KEY}", f"Bearer {ADMIN_KEY}"):
            with self.subTest(second=second):
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
                conn.putrequest("GET", "/sandboxes")
                conn.putheader("Authorization", f"Bearer {ALICE_KEY}")
                conn.putheader("Authorization", second)
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                conn.close()
                self.assertEqual(resp.status, 401)

    def test_bearer_token_grammar(self):
        bt = app._bearer_token
        self.assertEqual(bt(_Headers(f"Bearer {ALICE_KEY}")), ALICE_KEY)
        self.assertEqual(bt(_Headers(f"bearer   {ALICE_KEY}")), ALICE_KEY)
        self.assertEqual(bt(_Headers(f"Bearer {ALICE_KEY} \t")), ALICE_KEY)
        for bad in (f"Bearer\t{ALICE_KEY}", f"Bearer {ALICE_KEY}\x0b",
                    f"Bearer {ALICE_KEY}\x0c", f"Bearer {ALICE_KEY}\u00a0",
                    f"Bearer k1-alice\x00secret", "Bearer k1-alice secret",
                    "Bearer k1-alice\tsecret", f"Basic {ALICE_KEY}", ALICE_KEY,
                    "Bearer", "Bearer "):
            with self.subTest(bad=bad):
                self.assertEqual(bt(_Headers(bad)), "")
        self.assertEqual(bt(_Headers(f"Bearer {ALICE_KEY}", f"Bearer {ALICE_KEY}")), "")
        self.assertEqual(bt(_Headers()), "")
        # 含空白/控制字符的 key 在启动解析时即被丢弃
        self.assertEqual(app._parse_api_keys("a b:t1,c\x01:t2,ok:t3"), {"ok": "t3"})

    # ---------- admin / 未配置 / 公开路径 ----------

    def test_admin_cluster_requires_admin(self):
        self.assertEqual(self.call("GET", "/admin/cluster", token=ALICE_KEY)[0], 403)
        self.assertEqual(self.call("GET", "/admin/cluster")[0], 401)
        code, body = self.call("GET", "/admin/cluster", token=ADMIN_KEY)
        self.assertEqual(code, 200)
        self.assertIn("allow_all_ports", body)

    def test_missing_api_keys_returns_503(self):
        orig_keys, orig_map = app._API_KEYS, app._KEY_TENANT
        app._API_KEYS, app._KEY_TENANT = set(), {}
        try:
            for token in (None, ALICE_KEY, ADMIN_KEY):
                with self.subTest(token=token):
                    code, _ = self.call("GET", "/sandboxes", token=token)
                    self.assertEqual(code, 503)
            self.assertEqual(self.call("GET", "/")[0], 200)
        finally:
            app._API_KEYS, app._KEY_TENANT = orig_keys, orig_map
        self.assertEqual(self.driver.calls, [])

    def test_capabilities_public(self):
        code, body = self.call("GET", "/capabilities")
        self.assertEqual(code, 200)
        self.assertTrue(body["suspend_resume"])

    # ---------- 预览反代 ----------

    def test_allowlist_mode_denies_when_no_services_declared(self):
        orig = app.ALLOW_ALL_PORTS
        app.ALLOW_ALL_PORTS = False
        try:
            _seed("sbx-bob-px", "bob")                      # 无 services
            self.assertEqual(app.resolve_proxy_target("sbx-bob-px", 8080)[0], 403)
            db.delete("sbx-bob-px")
            _seed("sbx-bob-px", "bob", services=[{"port": 8080}])
            self.assertEqual(app.resolve_proxy_target("sbx-bob-px", 8080)[0], 200)
            self.assertEqual(app.resolve_proxy_target("sbx-bob-px", 9090)[0], 403)
        finally:
            app.ALLOW_ALL_PORTS = orig

    def _proxy_get(self, path, headers, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = dict(headers)
        if host:
            h["Host"] = host
        conn.request("GET", path, headers=h)
        resp = conn.getresponse()
        resp.read()
        conn.close()
        return resp.status

    def test_proxy_strips_preview_credentials(self):
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CaptureUpstream)
        up_thread = threading.Thread(target=up.serve_forever, daemon=True)
        up_thread.start()
        # 先注册清理(LIFO:shutdown → join → 关闭监听 socket),保证 seed 失败时也不泄漏
        self.addCleanup(up.server_close)
        self.addCleanup(up_thread.join, 5)
        self.addCleanup(up.shutdown)
        _CaptureUpstream.seen.clear()
        _seed("sbx-bob-px", "bob", node=f"127.0.0.1:{up.server_address[1]}",
              services=[{"port": 80}])
        saved = (app.EXPOSE_TOKEN, app.PREVIEW_DOMAIN, app.PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX)
        try:
            app.EXPOSE_TOKEN = "pv-secret"
            # 预览鉴权只在完全隔离的预览 origin 上受支持(Continuum #7);共享 origin 一律拒绝
            self.assertEqual(self._proxy_get("/s/sbx-bob-px/80/x", {}), 403)
            app.PREVIEW_DOMAIN, app.PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX = "preview.test", True
            host = "sbx-bob-px-80.preview.test"
            # URL 里只接受绑定 (sid, port) 的预览能力,不接受集群 token
            cap = app.issue_preview_cap("sbx-bob-px", 80)[0]
            self.assertEqual(self._proxy_get("/x?token=pv-secret", {}, host), 401)
            status = self._proxy_get(
                f"/x?token={cap}&a=1",
                {"Cookie": "sbx_token=pv-secret; keep=1",
                 "X-Sbx-Token": "pv-secret",
                 "Referer": f"http://gw/?token={cap}&b=2"}, host)
            self.assertEqual(status, 200)
            path, hdrs = _CaptureUpstream.seen[-1]
            self.assertEqual(path, "/proxy/sbx-bob-px/80/x?a=1")
            self.assertNotIn("x-sbx-token", hdrs)
            self.assertEqual(hdrs.get("cookie"), "keep=1")
            self.assertEqual(hdrs.get("referer"), "http://gw/?b=2")
            self.assertNotIn("pv-secret", repr(hdrs))
            self.assertNotIn(cap, repr(hdrs))
            # 编码过的参数名同样被剥离
            status = self._proxy_get(f"/z?tok%65n={cap}&c=3", {}, host)
            self.assertEqual(status, 200)
            path, _ = _CaptureUpstream.seen[-1]
            self.assertEqual(path, "/proxy/sbx-bob-px/80/z?c=3")
            # 仅凭 header 通过时,header 也不被转发;cookie 只剩预览凭证 → 整个丢弃
            status = self._proxy_get("/", {"X-Sbx-Token": "pv-secret",
                                           "Cookie": "sbx_token=pv-secret"}, host)
            self.assertEqual(status, 200)
            path, hdrs = _CaptureUpstream.seen[-1]
            self.assertNotIn("x-sbx-token", hdrs)
            self.assertNotIn("cookie", hdrs)
            app.PREVIEW_DOMAIN, app.PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX = saved[1], saved[2]
            # 未启用 EXPOSE_TOKEN:token/sbx_token 属于应用自身,原样透传
            app.EXPOSE_TOKEN = ""
            status = self._proxy_get("/s/sbx-bob-px/80/y?token=app-own",
                                     {"Cookie": "sbx.sbx-bob-px.80.sbx_token=app-own"})
            self.assertEqual(status, 200)
            path, hdrs = _CaptureUpstream.seen[-1]
            self.assertEqual(path, "/proxy/sbx-bob-px/80/y?token=app-own")
            self.assertEqual(hdrs.get("cookie"), "sbx_token=app-own")
        finally:
            app.EXPOSE_TOKEN, app.PREVIEW_DOMAIN, app.PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)
