#!/usr/bin/env python3
"""Route A unit/integration tests without a real Kubernetes cluster."""
from __future__ import annotations

import copy
import os
import sys
import threading
import time
import unittest
from datetime import datetime, timezone

import boto3
from moto import mock_aws

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _ROOT)

os.environ.update({
    "AWS_DEFAULT_REGION": "us-east-1",
    "AWS_REGION":         "us-east-1",
    "AWS_ACCESS_KEY_ID": "test",
    "AWS_SECRET_ACCESS_KEY": "test",
    "DYNAMODB_TABLE": "sandboxes",
    "DYNAMODB_EVENTS_TABLE": "sandbox_events",
    "DYNAMODB_TAPIDX_TABLE": "sandbox_tap_idx",
    "DYNAMODB_NODES_TABLE": "sandbox_nodes",
    "DYNAMODB_LOCKS_TABLE": "sandbox_locks",
    "ALLOW_UNAUTHENTICATED": "1",
    "CRD_CONTROL_ENABLED": "1",
    "AUTO_SNAPSHOT_BASE": "0",
    "WARM_POOL_SIZE": "0",
})

from sandbox_api import db
from sandbox_api.crd import (
    CRDCreateOutcomeUnknown,
    FINALIZER,
    FirecrackerSandboxStore,
    object_from_record,
)
from sandbox_api.fc_operator import FirecrackerSandboxOperator


def _create_tables() -> None:
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    ddb.create_table(
        TableName="sandboxes",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "id", "AttributeType": "S"},
            {"AttributeName": "tenant_id", "AttributeType": "S"},
            {"AttributeName": "updated_at", "AttributeType": "S"},
            {"AttributeName": "idempotency_key", "AttributeType": "S"},
            {"AttributeName": "pool_state", "AttributeType": "S"},
            {"AttributeName": "driver", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "tenant_id-updated_at-index",
                "KeySchema": [
                    {"AttributeName": "tenant_id", "KeyType": "HASH"},
                    {"AttributeName": "updated_at", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": "idempotency_key-index",
                "KeySchema": [{
                    "AttributeName": "idempotency_key",
                    "KeyType": "HASH",
                }],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": "pool_state-driver-index",
                "KeySchema": [
                    {"AttributeName": "pool_state", "KeyType": "HASH"},
                    {"AttributeName": "driver", "KeyType": "RANGE"},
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
    for table_name, key in (
        ("sandbox_tap_idx", "node"),
        ("sandbox_nodes", "node_id"),
        ("sandbox_locks", "lock_id"),
    ):
        ddb.create_table(
            TableName=table_name,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": key, "AttributeType": "S"}
            ],
        )


def _record(sid: str, state: str = "creating") -> dict:
    now = db._utcnow()
    return {
        "id": sid,
        "tenant_id": "tenant-a",
        "state": state,
        "driver": "firecracker",
        "image": "min",
        "cpu": 2,
        "mem_mib": 512,
        "env": {"A": "B"},
        "services": [{
            "port": 8080,
            "protocol": "tcp",
            "autostop": True,
            "autostart": True,
        }],
        "meta": {"auto_sleep": True, "auto_wake": True},
        "pool": "",
        "created_at": now,
        "updated_at": now,
        "last_active_at": now,
    }


class FakeStore:
    def __init__(self):
        self.resources: dict[str, dict] = {}
        self.on_change = None

    def ready(self):
        return True

    def create(self, record):
        resource = object_from_record(record)
        resource["metadata"]["generation"] = 1
        resource["metadata"]["creationTimestamp"] = datetime.now(
            timezone.utc
        ).isoformat()
        self.resources[record["id"]] = resource
        if self.on_change:
            self.on_change(resource)
        return copy.deepcopy(resource)

    def create_confirmed(self, record):
        return self.create(record)

    def ensure(self, record):
        current = self.resources.get(record["id"])
        if current:
            return copy.deepcopy(current), False
        return self.create(record), True

    def get(self, sid):
        resource = self.resources.get(sid)
        return copy.deepcopy(resource) if resource else None

    def list(self, limit=None):
        values = list(self.resources.values())
        if limit is not None:
            values = values[:limit]
        return copy.deepcopy(values)

    def request_state(
        self,
        sid,
        desired_state,
        operation_id,
        *,
        suspend_reason="",
        resource_version="",
    ):
        resource = self.resources[sid]
        resource["spec"]["desiredState"] = desired_state
        resource["spec"]["operationId"] = operation_id
        resource["metadata"]["generation"] += 1
        if suspend_reason:
            resource["spec"]["suspendReason"] = suspend_reason
        else:
            resource["spec"].pop("suspendReason", None)
        if self.on_change:
            self.on_change(copy.deepcopy(resource))
        return copy.deepcopy(resource)

    def patch_status(
        self,
        sid,
        record,
        *,
        observed_generation=None,
        observed_operation_id=None,
        conditions=None,
    ):
        from sandbox_api.crd import status_from_record
        self.resources[sid]["status"] = status_from_record(
            record,
            observed_generation=observed_generation,
            observed_operation_id=observed_operation_id,
            conditions=conditions,
        )
        return copy.deepcopy(self.resources[sid])

    def delete(self, sid):
        resource = self.resources.get(sid)
        if not resource:
            return
        resource["metadata"]["deletionTimestamp"] = db._utcnow()
        if self.on_change:
            self.on_change(copy.deepcopy(resource))

    def remove_finalizer(self, sid, resource):
        current = self.resources.get(sid)
        if not current:
            return
        current["metadata"]["finalizers"] = []
        if current["metadata"].get("deletionTimestamp"):
            self.resources.pop(sid, None)

    def ensure_finalizer(self, sid, resource):
        current = self.resources[sid]
        finalizers = current["metadata"].setdefault("finalizers", [])
        if FINALIZER not in finalizers:
            finalizers.append(FINALIZER)


class FakeDriver:
    def __init__(self):
        self.running: dict[str, bool] = {}
        self.calls: list[tuple] = []
        self._next_tap = 10

    def create(self, sid, spec, pool=None):
        self.calls.append(("create", sid, pool))
        self.running[sid] = True
        self._next_tap += 1
        return {
            "node": "10.0.0.10",
            "tap_idx": self._next_tap,
            "guest_ip": f"172.18.{self._next_tap}.2",
        }

    def suspend(self, sid, record):
        self.calls.append(("suspend", sid))
        self.running[sid] = False
        return {
            "snapshot_type": "diff",
            "snapshot_size_bytes": 1024,
            "snapshot_actual_bytes": 256,
            "snapshot_s3": f"s3://bucket/sbx/{sid}/",
        }

    def resume(self, sid, record, snapshot_id=None):
        self.calls.append(("resume", sid, snapshot_id))
        self.running[sid] = True
        return {
            "node": "10.0.0.10",
            "guest_ip": record.get("guest_ip", "172.18.11.2"),
            "restore_mode": "local",
            "restore_time_s": 0.01,
        }

    def destroy(self, sid, record):
        self.calls.append(("destroy", sid))
        self.running.pop(sid, None)

    def get_runtime_state(self, sid, record):
        return "running" if self.running.get(sid) else "stopped"


class ConflictOnceResumeDriver(FakeDriver):
    def __init__(self):
        super().__init__()
        self.conflicts = 1

    def resume(self, sid, record, snapshot_id=None):
        if self.conflicts:
            self.conflicts -= 1
            self.calls.append(("resume-conflict", sid, snapshot_id))
            from sandbox_api.driver import GuestAddressConflict
            raise GuestAddressConflict()
        return super().resume(sid, record, snapshot_id)


class FailingSuspendDriver(FakeDriver):
    def suspend(self, sid, record):
        self.calls.append(("suspend", sid))
        raise RuntimeError("snapshot failed")


class FinalizerRaceStore(FakeStore):
    def remove_finalizer(self, sid, resource):
        self.resources.pop(sid, None)
        raise RuntimeError("another replica already removed the finalizer")


class DelayedDeleteStore(FakeStore):
    def delete(self, sid):
        resource = self.resources.get(sid)
        if not resource:
            return
        resource["metadata"]["deletionTimestamp"] = db._utcnow()
        if self.on_change:
            snapshot = copy.deepcopy(resource)
            threading.Timer(
                0.05, self.on_change, args=(snapshot,)
            ).start()


class UnknownCreateStore(FakeStore):
    def create_confirmed(self, record):
        raise CRDCreateOutcomeUnknown(
            "CRD create outcome could not be confirmed"
        )


class TestCRDMapping(unittest.TestCase):
    def test_crd_preserves_public_spec_and_finalizer(self):
        resource = object_from_record(_record("abc12345"))
        self.assertEqual(resource["kind"], "FirecrackerSandbox")
        self.assertEqual(resource["spec"]["desiredState"], "Running")
        self.assertEqual(resource["spec"]["memoryMiB"], 512)
        self.assertEqual(resource["spec"]["env"], {"A": "B"})
        self.assertEqual(resource["metadata"]["finalizers"], [FINALIZER])

    def test_delete_uses_background_propagation(self):
        class CaptureApi:
            body = None

            def delete_namespaced_custom_object(
                self, _group, _version, _namespace, _plural, _sid, *, body
            ):
                self.body = body

        api = CaptureApi()
        FirecrackerSandboxStore(api).delete("abc12345")
        self.assertEqual(api.body.propagation_policy, "Background")

    def test_create_confirms_object_after_response_is_lost(self):
        class ResponseLostApi:
            resource = None

            def create_namespaced_custom_object(
                self, _group, _version, _namespace, _plural, body
            ):
                self.resource = copy.deepcopy(body)
                raise ConnectionError("response lost")

            def get_namespaced_custom_object(
                self, _group, _version, _namespace, _plural, _sid
            ):
                return copy.deepcopy(self.resource)

        record = _record("lostresp")
        created = FirecrackerSandboxStore(
            ResponseLostApi()
        ).create_confirmed(record)
        self.assertEqual(created["metadata"]["name"], "lostresp")

    def test_create_unknown_outcome_has_distinct_error(self):
        class UnreachableApi:
            def create_namespaced_custom_object(self, *_args, **_kwargs):
                raise ConnectionError("write unavailable")

            def get_namespaced_custom_object(self, *_args, **_kwargs):
                raise ConnectionError("read unavailable")

        with self.assertRaises(CRDCreateOutcomeUnknown):
            FirecrackerSandboxStore(
                UnreachableApi()
            ).create_confirmed(_record("unknown1"))


class TestOperatorLifecycle(unittest.TestCase):
    @mock_aws
    def test_full_lifecycle_and_manual_idle_distinction(self):
        _create_tables()
        store = FakeStore()
        driver = FakeDriver()
        operator = FirecrackerSandboxOperator(store, driver)
        operator.warm_pool.claim = lambda *_args, **_kwargs: False

        record = _record("routea01")
        db.put(record)
        resource = store.create(record)
        operator.reconcile(resource)
        self.assertEqual(db.get("routea01")["state"], "running")
        self.assertEqual(store.get("routea01")["status"]["phase"], "running")

        store.request_state(
            "routea01", "Suspended", "manual-op",
            suspend_reason="manual",
        )
        operator.reconcile(store.get("routea01"))
        self.assertEqual(db.get("routea01")["state"], "suspended")

        store.request_state("routea01", "Running", "resume-op")
        operator.reconcile(store.get("routea01"))
        self.assertEqual(db.get("routea01")["state"], "running")

        db.force_update(
            "routea01", {"last_active_at": "2000-01-01T00:00:00+00:00"}
        )
        store.request_state(
            "routea01", "Suspended", "idle-op",
            suspend_reason="idle",
        )
        operator.reconcile(store.get("routea01"))
        self.assertEqual(db.get("routea01")["state"], "slept")

        store.delete("routea01")
        operator.reconcile(store.get("routea01"))
        self.assertIsNone(db.get("routea01"))
        self.assertIsNone(store.get("routea01"))
        self.assertEqual(
            [call[0] for call in driver.calls],
            ["create", "suspend", "resume", "suspend", "destroy"],
        )

    @mock_aws
    def test_resume_address_conflict_keeps_sandbox_resumable(self):
        _create_tables()
        store = FakeStore()
        driver = ConflictOnceResumeDriver()
        operator = FirecrackerSandboxOperator(store, driver)
        operator.warm_pool.claim = lambda *_args, **_kwargs: False
        record = _record("conflict1")
        db.put(record)
        store.create(record)
        operator.reconcile(store.get("conflict1"))
        store.request_state("conflict1", "Suspended", "s-op", suspend_reason="manual")
        operator.reconcile(store.get("conflict1"))
        self.assertEqual(db.get("conflict1")["state"], "suspended")

        store.request_state("conflict1", "Running", "r-op")
        operator.reconcile(store.get("conflict1"))
        rec = db.get("conflict1")
        self.assertEqual(rec["state"], "suspended")          # 不是 failed
        self.assertNotIn("reserved by", rec.get("error", ""))  # 不泄露占用方
        self.assertEqual(rec["retry_reason"], "tap_address_conflict")
        self.assertEqual(rec["retry_operation_id"], "r-op")
        calls = len(driver.calls)
        # 退避期内(watch 事件触发的)reconcile 不动作,不形成热循环
        for _ in range(3):
            operator.reconcile(store.get("conflict1"))
        self.assertEqual(len(driver.calls), calls)
        self.assertEqual(db.get("conflict1")["state"], "suspended")
        # API 对这个操作拿到类型化 409,而不是等到 504
        from sandbox_api import app
        code, body = app._crd_transition_result(
            "conflict1", {"running"}, timeout_s=5, operation_id="r-op")
        self.assertEqual((code, body["reason"]), (409, "tap_address_conflict"))
        # 退避到期后再次 reconcile 即可恢复,并清掉重试标记
        db.force_update("conflict1", {"retry_not_before": "0"})
        operator.reconcile(store.get("conflict1"))
        rec = db.get("conflict1")
        self.assertEqual(rec["state"], "running")
        self.assertEqual(rec.get("retry_operation_id"), "")

    @mock_aws
    def test_delete_with_unconfirmed_stop_keeps_sandbox_and_retries(self):
        _create_tables()
        from sandbox_api.driver import VmmStopUnconfirmed

        class StopFlaky(FakeDriver):
            def __init__(self):
                super().__init__()
                self.unconfirmed = True

            def destroy_confirmed(self, sid, record):
                self.calls.append(("destroy", sid))
                if self.unconfirmed:
                    raise VmmStopUnconfirmed()
                self.running.pop(sid, None)

        store = FakeStore()
        driver = StopFlaky()
        operator = FirecrackerSandboxOperator(store, driver)
        db.put(_record("del-r", "running"))
        store.create(_record("del-r", "running"))
        store.delete("del-r")
        operator.reconcile(store.get("del-r"))
        rec = db.get("del-r")
        self.assertIsNotNone(rec)                      # 记录 / finalizer 保留
        self.assertNotEqual(rec["state"], "failed")
        self.assertEqual(rec["delete_retry_reason"], "vmm_stop_unconfirmed")
        self.assertIsNotNone(store.get("del-r"))
        # API 把它当成可重试的 409,而不是 500
        from sandbox_api import app
        old_enabled, old_store = app._CRD_CONTROL_ENABLED, app._crd_store
        app._CRD_CONTROL_ENABLED, app._crd_store = True, store
        store.on_change = operator.reconcile        # 模拟 watch:DELETE 触发 Operator
        try:
            code, body = app.destroy_sandbox("del-r")
        finally:
            app._CRD_CONTROL_ENABLED, app._crd_store = old_enabled, old_store
        self.assertEqual((code, body["reason"]), (409, "vmm_stop_unconfirmed"))
        driver.unconfirmed = False
        operator.reconcile(store.get("del-r"))
        self.assertIsNone(db.get("del-r"))

    @mock_aws
    def test_suspend_with_unconfirmed_stop_stays_running_and_retries(self):
        _create_tables()
        from sandbox_api.driver import VmmStopUnconfirmed

        class StopFlaky(FakeDriver):
            unconfirmed = True

            def suspend(self, sid, record):
                self.calls.append(("suspend", sid))
                if self.unconfirmed:
                    raise VmmStopUnconfirmed()
                return super().suspend(sid, record)

        store = FakeStore()
        driver = StopFlaky()
        operator = FirecrackerSandboxOperator(store, driver)
        db.put(_record("susp-r", "running"))
        store.create(_record("susp-r", "running"))
        store.request_state("susp-r", "Suspended", "s1", suspend_reason="manual")
        operator.reconcile(store.get("susp-r"))
        rec = db.get("susp-r")
        self.assertEqual(rec["state"], "running")             # VM 可能还在跑
        self.assertEqual(rec["retry_reason"], "vmm_stop_unconfirmed")
        self.assertEqual(rec.get("failed_operation_id", ""), "")   # 不是终态失败
        calls = len(driver.calls)
        operator.reconcile(store.get("susp-r"))                # 退避期内不重复动作
        self.assertEqual(len(driver.calls), calls)
        driver.unconfirmed = False
        db.force_update("susp-r", {"retry_not_before": "0"})
        operator.reconcile(store.get("susp-r"))
        self.assertEqual(db.get("susp-r")["state"], "suspended")

    @mock_aws
    def test_resuming_adoption_probes_and_clears_the_pinned_target(self):
        _create_tables()
        probed = []

        class Driver(FakeDriver):
            def get_runtime_state(self, sid, record):
                probed.append(record["node"])
                return "running"

        store = FakeStore()
        operator = FirecrackerSandboxOperator(store, Driver())
        rec = _record("adopt1", "resuming")
        rec["node"] = "old-node"
        rec["resume_target_node"] = "pinned-node"
        db.put(rec)
        store.create(rec)
        operator.reconcile(store.get("adopt1"))
        self.assertEqual(probed, ["pinned-node"])
        got = db.get("adopt1")
        self.assertEqual((got["state"], got["node"], got["resume_target_node"]),
                         ("running", "pinned-node", ""))

    @mock_aws
    def test_retry_backoff_grows_per_operation(self):
        _create_tables()
        from sandbox_api import fc_operator
        from sandbox_api.driver import NodeInventoryUnavailable
        store = FakeStore()
        operator = FirecrackerSandboxOperator(store, FakeDriver())
        db.put(_record("bo1", "suspended"))
        store.create(_record("bo1", "suspended"))
        delays = []
        for _ in range(4):
            before = time.time()
            operator._retry_later("bo1", 1, "op-x", NodeInventoryUnavailable(), "suspended")
            delays.append(float(db.get("bo1")["retry_not_before"]) - before)
        self.assertEqual(int(db.get("bo1")["retry_count"]), 4)
        self.assertTrue(all(b > a for a, b in zip(delays, delays[1:])))
        self.assertLessEqual(delays[-1], fc_operator.RETRY_MAX_S + 1)
        db.force_update("bo1", {"retry_count": 5000})  # 指数有上限,不会溢出
        operator._retry_later("bo1", 1, "op-x", NodeInventoryUnavailable(), "suspended")
        self.assertLessEqual(float(db.get("bo1")["retry_not_before"]) - time.time(),
                             fc_operator.RETRY_MAX_S + 1)
        operator._retry_later("bo1", 1, "op-y", NodeInventoryUnavailable(), "suspended")
        self.assertEqual(int(db.get("bo1")["retry_count"]), 1)  # 新操作重新计数

    @mock_aws
    def test_suspend_recovery_waits_for_active_operation_lease(self):
        _create_tables()
        store = FakeStore()
        driver = FakeDriver()
        driver.running["lease-suspend"] = False
        record = _record("lease-suspend", "suspending")
        db.put(record)
        resource = store.create(record)
        store.request_state(
            "lease-suspend",
            "Suspended",
            "manual-op",
            suspend_reason="manual",
        )
        operator = FirecrackerSandboxOperator(store, driver)

        active_lease = db.acquire_lease(
            "lease-suspend",
            duration_s=300,
        )
        operator.reconcile(store.get("lease-suspend"))
        self.assertEqual(db.get("lease-suspend")["state"], "suspending")

        db.release_lease("lease-suspend", active_lease)
        operator.reconcile(store.get("lease-suspend"))
        self.assertEqual(db.get("lease-suspend")["state"], "suspended")
        self.assertEqual(
            store.get("lease-suspend")["status"]["phase"],
            "suspended",
        )

    @mock_aws
    def test_delete_finalizer_race_does_not_recreate_projection(self):
        _create_tables()
        store = FinalizerRaceStore()
        driver = FakeDriver()
        record = _record("delete-race", "running")
        db.put(record)
        resource = store.create(record)
        store.delete("delete-race")
        operator = FirecrackerSandboxOperator(store, driver)

        operator.reconcile(store.get("delete-race"))

        self.assertIsNone(db.get("delete-race"))
        self.assertIsNone(store.get("delete-race"))
        self.assertEqual(driver.calls, [("destroy", "delete-race")])

    @mock_aws
    def test_adopts_existing_runtime_without_recreating_it(self):
        _create_tables()
        store = FakeStore()
        driver = FakeDriver()
        driver.running["legacy01"] = True
        db.put(_record("legacy01", "running"))

        operator = FirecrackerSandboxOperator(store, driver)
        stats = operator.adopt_legacy_records()

        self.assertEqual(stats["created"], 1)
        self.assertEqual(store.get("legacy01")["status"]["phase"], "running")
        self.assertNotIn("create", [call[0] for call in driver.calls])

    @mock_aws
    def test_stale_running_snapshot_is_not_auto_restored(self):
        _create_tables()
        store = FakeStore()
        driver = FakeDriver()
        record = {
            **_record("stale001", "running"),
            "node": "10.0.0.99",
            "tap_idx": 42,
            "snapshot_s3": "s3://bucket/old-checkpoint/",
        }
        db.put(record)
        resource = store.create(record)
        operator = FirecrackerSandboxOperator(store, driver)
        operator.reconcile(resource)

        self.assertEqual(db.get("stale001")["state"], "orphaned")
        self.assertNotIn("resume", [call[0] for call in driver.calls])

    @mock_aws
    def test_renew_lease_keeps_long_operation_fenced(self):
        _create_tables()
        db.put(_record("lease001"))
        lease = db.acquire_lease("lease001", duration_s=1)
        self.assertTrue(db.renew_lease("lease001", lease, duration_s=30))
        with self.assertRaises(Exception):
            db.acquire_lease("lease001")
        db.release_lease("lease001", lease)
        self.assertTrue(db.acquire_lease("lease001"))

    @mock_aws
    def test_acquire_lease_never_recreates_deleted_projection(self):
        _create_tables()
        with self.assertRaises(Exception):
            db.acquire_lease("already-deleted")
        self.assertIsNone(db.get("already-deleted"))

    @mock_aws
    def test_idle_suspend_is_cancelled_when_activity_arrives(self):
        _create_tables()
        store = FakeStore()
        driver = FakeDriver()
        driver.running["active01"] = True
        record = {
            **_record("active01", "running"),
            "node": "10.0.0.10",
            "tap_idx": 11,
            "guest_ip": "172.18.11.2",
        }
        db.put(record)
        store.create(record)
        store.request_state(
            "active01", "Suspended", "idle-race",
            suspend_reason="idle",
        )

        operator = FirecrackerSandboxOperator(store, driver)
        operator.reconcile(store.get("active01"))

        self.assertEqual(db.get("active01")["state"], "running")
        self.assertEqual(
            store.get("active01")["spec"]["desiredState"], "Running"
        )
        self.assertNotIn("suspend", [call[0] for call in driver.calls])


class TestAPIBridge(unittest.TestCase):
    @mock_aws
    def test_create_retryable_error_backs_off_and_api_returns_202(self):
        _create_tables()
        from sandbox_api import app
        from sandbox_api.driver import GuestAddressConflict

        class ConflictCreate(FakeDriver):
            def __init__(self):
                super().__init__()
                self.fail = True

            def create(self, sid, spec, pool=None):
                self.calls.append(("create", sid, pool))
                if self.fail:
                    raise GuestAddressConflict()
                return super().create(sid, spec, pool)

        store = FakeStore()
        driver = ConflictCreate()
        operator = FirecrackerSandboxOperator(store, driver)
        operator.warm_pool.claim = lambda *_args, **_kwargs: False
        store.on_change = operator.reconcile  # 状态更新立即触发 reconcile(模拟 watch)
        old_enabled, old_store = app._CRD_CONTROL_ENABLED, app._crd_store
        app._CRD_CONTROL_ENABLED = True
        app._crd_store = store
        try:
            code, body = app.create_sandbox({
                "tenant_id": "tenant-a", "image": "min", "cpu": 2, "mem_mib": 512,
            })
        finally:
            app._CRD_CONTROL_ENABLED, app._crd_store = old_enabled, old_store
        self.assertEqual(code, 202)
        self.assertTrue(body["retrying"])
        self.assertEqual(body["reason"], "tap_address_conflict")
        sid = body["id"]
        self.assertEqual(len(driver.calls), 1)  # 退避期内 watch 事件不再重试(无热循环)
        self.assertNotEqual(db.get(sid)["state"], "failed")
        driver.fail = False
        db.force_update(sid, {"retry_not_before": "0"})
        operator.reconcile(store.get(sid))
        self.assertEqual(db.get(sid)["state"], "running")

    @mock_aws
    def test_existing_api_contract_is_served_through_operator(self):
        _create_tables()
        from sandbox_api import app

        store = FakeStore()
        driver = FakeDriver()
        operator = FirecrackerSandboxOperator(store, driver)
        operator.warm_pool.claim = lambda *_args, **_kwargs: False
        store.on_change = operator.reconcile

        old_enabled, old_store = app._CRD_CONTROL_ENABLED, app._crd_store
        app._CRD_CONTROL_ENABLED = True
        app._crd_store = store
        try:
            code, created = app.create_sandbox({
                "tenant_id": "tenant-a",
                "image": "min",
                "cpu": 2,
                "mem_mib": 512,
                "services": [{"port": 8080}],
            })
            self.assertEqual(code, 201)
            self.assertEqual(created["state"], "running")
            sid = created["id"]

            code, suspended = app.suspend_sandbox(sid)
            self.assertEqual((code, suspended["state"]), (200, "suspended"))

            code, resumed = app.resume_sandbox(sid)
            self.assertEqual((code, resumed["state"]), (200, "running"))

            code, deleted = app.destroy_sandbox(sid)
            self.assertEqual(code, 200)
            self.assertTrue(deleted["deleted"])
            self.assertIsNone(db.get(sid))
        finally:
            app._CRD_CONTROL_ENABLED = old_enabled
            app._crd_store = old_store

    @mock_aws
    def test_suspend_failure_returns_without_waiting_full_timeout(self):
        _create_tables()
        from sandbox_api import app

        store = FakeStore()
        driver = FailingSuspendDriver()
        operator = FirecrackerSandboxOperator(store, driver)
        operator.warm_pool.claim = lambda *_args, **_kwargs: False
        store.on_change = operator.reconcile

        record = {
            **_record("fail0001", "running"),
            "node": "10.0.0.10",
            "tap_idx": 11,
            "guest_ip": "172.18.11.2",
        }
        db.put(record)
        driver.running["fail0001"] = True
        store.create(record)

        old_enabled, old_store = app._CRD_CONTROL_ENABLED, app._crd_store
        app._CRD_CONTROL_ENABLED = True
        app._crd_store = store
        try:
            code, result = app.suspend_sandbox("fail0001")
            self.assertEqual(code, 500)
            self.assertEqual(result["state"], "running")
            self.assertEqual(
                result["failed_operation_id"],
                store.get("fail0001")["spec"]["operationId"],
            )
        finally:
            app._CRD_CONTROL_ENABLED = old_enabled
            app._crd_store = old_store

    @mock_aws
    def test_unknown_crd_create_outcome_preserves_projection(self):
        _create_tables()
        from sandbox_api import app

        store = UnknownCreateStore()
        old_enabled, old_store = app._CRD_CONTROL_ENABLED, app._crd_store
        app._CRD_CONTROL_ENABLED = True
        app._crd_store = store
        try:
            code, result = app.create_sandbox({
                "tenant_id": "tenant-a",
                "idempotency_key": "unknown-create",
            })
            self.assertEqual(code, 503)
            self.assertTrue(result["retryable"])
            self.assertIsNotNone(db.get(result["id"]))
            self.assertEqual(
                db.get_by_idempotency_key("unknown-create")["id"],
                result["id"],
            )
        finally:
            app._CRD_CONTROL_ENABLED = old_enabled
            app._crd_store = old_store

    @mock_aws
    def test_delete_waits_when_sandbox_was_already_failed(self):
        _create_tables()
        from sandbox_api import app

        store = DelayedDeleteStore()
        driver = FakeDriver()
        operator = FirecrackerSandboxOperator(store, driver)
        record = {
            **_record("failed-delete", "failed"),
            "error": "earlier resume failed",
        }
        db.put(record)
        store.create(record)
        store.on_change = operator.reconcile

        old_enabled, old_store = app._CRD_CONTROL_ENABLED, app._crd_store
        app._CRD_CONTROL_ENABLED = True
        app._crd_store = store
        try:
            code, result = app.destroy_sandbox("failed-delete")
            self.assertEqual(code, 200)
            self.assertTrue(result["deleted"])
            self.assertIsNone(db.get("failed-delete"))
        finally:
            app._CRD_CONTROL_ENABLED = old_enabled
            app._crd_store = old_store


if __name__ == "__main__":
    unittest.main(verbosity=2)
