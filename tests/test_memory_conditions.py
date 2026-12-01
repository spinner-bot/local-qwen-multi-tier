import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


class MemoryConditions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        accounts = Accounts(Path(temp.name))
        self.alice = {"Authorization":"Bearer "+accounts.issue("甲")}
        self.bob = {"Authorization":"Bearer "+accounts.issue("乙")}
        self.engine = FakeBackend()
        self.c = TestClient(create_app(accounts, self.engine))
        self.c.__enter__()
        self.addCleanup(self.c.__exit__, None, None, None)

    def put(self, key, value, expected=None, project="", auth=None):
        headers = dict(auth or self.alice)
        if expected is not None:
            headers["X-Memory-Revision"] = expected
        return self.c.put("/api/memories", headers=headers, json={"key":key,"value":value,"project":project})

    def delete(self, key, expected=None, project=""):
        headers = dict(self.alice)
        if expected is not None:
            headers["X-Memory-Revision"] = expected
        return self.c.delete("/api/memories", headers=headers, params={"key":key,"project":project})

    def test_scope_isolation_normalization_and_legacy_writes(self):
        original = self.put("测站", "  北站  ", "absent")
        self.assertEqual(original.status_code, 200)
        version = original.json()["revision"]
        self.assertEqual(len(version), 64)
        items = self.c.get("/api/memories", headers=self.alice).json()
        self.assertEqual(items, [{"key":"测站","value":"北站","revision":version}])
        self.assertEqual(self.put("测站", "新值", "absent").status_code, 412)
        self.assertEqual(self.put("测站", "项目值", version, project="日记").status_code, 412)
        self.assertEqual(self.put("测站", "项目值", "absent", project="日记").status_code, 200)
        self.assertEqual(self.put("测站", "另一账号", version, auth=self.bob).status_code, 412)
        self.assertEqual(self.put("测站", "另一账号", "absent", auth=self.bob).status_code, 200)
        self.assertEqual(self.put("测站", "失败", "bad").status_code, 422)
        self.assertEqual(self.put("测站", "南站").status_code, 200)
        self.assertEqual(self.delete("测站", version).status_code, 412)
        self.assertEqual(self.delete("测站").status_code, 204)
        self.assertEqual(self.put("测站", "恢复", version).status_code, 412)
        self.assertEqual(self.delete("测站").status_code, 404)
        self.assertEqual(self.engine.starts, [])

    def test_two_devices_can_commit_only_one_edit_from_same_value(self):
        for project in ("", "共享项目"):
            initial = self.put("单位", "米", "absent", project).json()["revision"]
            barrier = threading.Barrier(2)
            def save(value):
                barrier.wait(5)
                return self.put("单位", value, initial, project)
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(save, ["厘米", "公里"]))
            self.assertEqual(sorted(r.status_code for r in results), [200, 412])
            winner = next(r.json() for r in results if r.is_success)
            rows = self.c.get("/api/memories", headers=self.alice, params={"project":project}).json()
            self.assertEqual(rows[0]["value"], winner["value"])
            self.assertEqual(self.delete("单位", initial, project).status_code, 412)
            self.assertEqual(self.delete("单位", winner["revision"], project).status_code, 204)

    def test_atomic_capacity_at_last_slot_allows_later_updates(self):
        for i in range(31):
            self.assertEqual(self.put(f"条目{i}", str(i), project="项目").status_code, 200)
        barrier = threading.Barrier(2)
        def create(key):
            barrier.wait(5)
            return self.put(key, "值", "absent", project="项目")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, ["甲", "乙"]))
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])
        rows = self.c.get("/api/memories", headers=self.alice, params={"project":"项目"}).json()
        self.assertEqual(len(rows), 32)
        row = rows[0]
        self.assertEqual(self.put(row["key"], "新值", row["revision"], "项目").status_code, 200)
        self.assertEqual(self.put("甲", "个人值", "absent").status_code, 200)
