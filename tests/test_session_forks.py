import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from local_qwen.store import ConversationStore
from test_scheduler import FakeBackend


class StoreForkTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = ConversationStore(Path(folder.name) / "personal.sqlite")
        self.sid = self.store.create_session("l1", "项目甲")
        self.store.append_turn(self.sid, "车次", "K12", request_key="turn", fingerprint="hash")

    def test_snapshot_and_receipts_are_independent_after_copy_and_delete(self):
        st = self.store
        child, created = st.fork_session(self.sid, "l2", "same")
        self.assertTrue(created)
        self.assertEqual((child["tier"], child["title"], child["project"]), ("l2", "车次", "项目甲"))
        before = st.messages_after(self.sid, 0, 100)
        copied = st.messages_after(child["id"], 0, 100)
        self.assertEqual([r["created_at"] for r in before], [r["created_at"] for r in copied])
        self.assertFalse({r["id"] for r in before} & {r["id"] for r in copied})
        self.assertIsNone(st.receipt(child["id"], "turn"))
        st.append_turn(self.sid, "原会话", "只在源中")
        st.append_turn(child["id"], "新问题", "只在分支", request_key="turn", fingerprint="new")
        again, created = st.fork_session(self.sid, "l2", "same")
        self.assertFalse(created)
        self.assertEqual(again["id"], child["id"])
        st.delete_session(self.sid)
        self.assertEqual([m["content"] for m in st.history(child["id"])], ["车次","K12","新问题","只在分支"])
        self.assertEqual(st.receipt(child["id"], "turn")["fingerprint"], "new")
        self.assertIsNone(st.fork_session(self.sid, "l2", "same"))

    def test_nested_forks_keep_each_assistants_original_tier_after_ancestor_deletion(self):
        first, _ = self.store.fork_session(self.sid, "l2")
        self.store.append_turn(first["id"], "再想想", "另一条意见")
        second, _ = self.store.fork_session(first["id"], "l3")
        self.store.delete_session(self.sid)
        self.store.delete_session(first["id"])
        self.store.append_turn(second["id"], "最后结论", "最终意见")
        with self.store.transcript(second["id"]) as (meta, rows):
            self.assertEqual(meta["tier"], "l3")
            labels = [(r["role"], r.get("origin_tier")) for r in rows]
        self.assertEqual(labels, [("user", None), ("assistant", "l1"), ("user", None),
                                  ("assistant", "l2"), ("user", None), ("assistant", None)])
        rows = self.store.messages_after(second["id"], 0, 10)
        self.assertEqual(self.store.history_page(second["id"], 10)["messages"], rows)
        self.assertEqual([r.get("origin_tier") for r in rows], [tier for _, tier in labels])
        self.assertNotIn("origin_tier", self.store.history(second["id"])[1])

    def test_concurrent_same_request_creates_one_branch(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.store.fork_session(self.sid, "l2", "duplicate"), range(12)))
        self.assertEqual(len({row["id"] for row, _ in results}), 1)
        self.assertEqual(sum(created for _, created in results), 1)
        self.assertEqual(len(self.store.list_sessions()), 2)

    def test_copy_failure_rolls_back_header_messages_and_receipt(self):
        with sqlite3.connect(self.store.path) as db:
            db.execute("""CREATE TRIGGER fail_copy BEFORE INSERT ON messages WHEN NEW.role='assistant'
                          BEGIN SELECT RAISE(ABORT,'write interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.fork_session(self.sid, "l2", "retry")
        self.assertEqual([s["id"] for s in self.store.list_sessions()], [self.sid])
        with sqlite3.connect(self.store.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM fork_receipts").fetchone()[0], 0)
            db.execute("DROP TRIGGER fail_copy")
        self.assertTrue(self.store.fork_session(self.sid, "l2", "retry")[1])

    def test_preexisting_database_without_receipt_schema(self):
        path = self.store.path.with_name("older.sqlite")
        with sqlite3.connect(path) as db:
            db.executescript("""
                CREATE TABLE sessions(id TEXT PRIMARY KEY,tier TEXT,title TEXT,created_at TEXT,updated_at TEXT);
                CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,created_at TEXT);
                INSERT INTO sessions VALUES ('old','l1','原始标题','created','updated');
                INSERT INTO messages VALUES (41,'old','user','原始问','before');
                INSERT INTO messages VALUES (42,'old','assistant','原始答','after');
            """)
        reopened = ConversationStore(path)
        child, _ = reopened.fork_session("old", "l3")
        self.assertEqual(reopened.history(child["id"]), reopened.history("old"))
        self.assertEqual(reopened.messages_after("old", 0, 10)[1],
                         {"id":42, "role":"assistant", "content":"原始答", "created_at":"after"})
        self.assertEqual(reopened.messages_after(child["id"], 0, 10)[1]["origin_tier"], "l1")


class ApiForkTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.accounts = Accounts(Path(folder.name))
        self.alice = {"Authorization":"Bearer " + self.accounts.issue("alice")}
        self.bob = {"Authorization":"Bearer " + self.accounts.issue("bob")}
        self.backend = FakeBackend()
        self.prompts = []
        def answer(request):
            self.prompts.append(json.loads(request.content))
            return httpx.Response(200, json={"choices":[{"message":{"content":"confirmed"}}]})
        app = create_app(self.accounts, self.backend, transport=httpx.MockTransport(answer))
        self.client = self.enterContext(TestClient(app))
        self.source = self.client.post("/api/sessions", headers=self.alice,
                                       json={"model":"l1", "project":"天气"}).json()["id"]
        self.url = "/api/sessions/" + self.source + "/fork"

    def fork(self, model="l2", key="fork-key", auth=None):
        return self.client.post(self.url, headers={**(auth or self.alice), "Idempotency-Key":key},
                                json={"model":model})

    def test_readable_history_can_fork_only_into_currently_permitted_model(self):
        self.accounts.configure("alice", models="l2")
        self.assertEqual(self.fork(auth=self.bob).status_code, 404)
        self.assertEqual(self.fork("l1").status_code, 403)
        self.assertEqual(self.fork("unknown").status_code, 404)
        self.assertEqual(self.client.post(self.url, json={"model":"l2"}).status_code, 401)
        response = self.fork()
        self.assertEqual(response.status_code, 201)
        self.assertIn("no-store", response.headers["Cache-Control"])
        child = response.json()["id"]
        self.assertEqual(self.fork().status_code, 200)
        self.accounts.configure("alice", models="none")
        self.assertEqual(self.fork().status_code, 403)
        self.assertFalse(self.backend.starts)
        self.assertTrue(self.client.get("/api/sessions/" + child, headers=self.alice).is_success)
        self.assertEqual(self.client.get("/api/sessions/" + child, headers=self.bob).status_code, 404)

    def test_key_scope_conflict_deleted_target_and_independent_new_request(self):
        child = self.fork().json()["id"]
        self.assertEqual(self.fork("l1").status_code, 409)
        self.assertEqual(self.client.delete("/api/sessions/" + child, headers=self.alice).status_code, 204)
        self.assertEqual(self.fork().status_code, 410)
        self.assertEqual(len(self.client.get("/api/sessions", headers=self.alice).json()), 1)
        new = self.fork(key="fresh")
        self.assertEqual(new.status_code, 201)
        self.assertNotEqual(new.json()["id"], child)
        self.assertEqual(self.fork(key="invalid space").status_code, 422)
        other_project = self.client.post(self.url, headers=self.alice, json={"model":"l2","project":"其他"})
        self.assertEqual(other_project.status_code, 422)

    def test_branch_inference_uses_destination_model_inherited_history_and_live_project_memory(self):
        source = "/api/sessions/" + self.source
        self.client.post(source + "/turns", headers=self.alice, json={"content":"初稿"}).raise_for_status()
        child = self.fork().json()["id"]
        self.assertEqual(self.backend.starts, ["l1"])
        exported = self.client.get("/api/sessions/" + child + "/export", headers=self.alice)
        self.assertIn("[助手 · L1 · ", exported.text)
        for headers, project, value in ((self.alice, "天气", "当前天气"), (self.alice, "音乐", "别的项目"),
                                        (self.bob, "天气", "别的用户")):
            self.client.put("/api/memories", headers=headers,
                            json={"project":project, "key":"资料", "value":value}).raise_for_status()
        self.client.post("/api/sessions/" + child + "/turns", headers=self.alice,
                         json={"content":"请复核"}).raise_for_status()
        prompt = self.prompts[-1]
        self.assertEqual(prompt["model"], "l2")
        self.assertEqual([m["content"] for m in prompt["messages"][1:]], ["初稿", "confirmed", "请复核"])
        self.assertIn("当前天气", prompt["messages"][0]["content"])
        self.assertNotIn("别的", prompt["messages"][0]["content"])
        self.assertEqual(len(self.client.get(source, headers=self.alice).json()["messages"]), 2)
