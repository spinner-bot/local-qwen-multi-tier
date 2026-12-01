import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from local_qwen.store import ConversationStore
from test_scheduler import FakeBackend


class SessionSearchTests(unittest.TestCase):
    def test_literal_substrings_in_history_and_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConversationStore(Path(tmp) / "test.sqlite")
            older = store.create_session("l1", "第1组")
            store.append_turn(older, "开会", "这次 Alpha 版本专用")
            store.append_turn(older, "还有一项", "前" * 90 + "alpha%_词" + "后" * 100)
            project = store.create_session("l2", "测试 ALPHA")
            store.append_turn(project, "整理记录", "结束")
            recent = store.create_session("l2", "")
            store.append_turn(recent, "问题有 ALPHA 标记", "回答")
            rows = store.search_sessions("  Alpha  ", 10, 0)
            self.assertEqual([row["id"] for row in rows], [recent, project, older])
            self.assertIsNone(rows[1]["match_excerpt"])
            self.assertIn("alpha%_词", rows[2]["match_excerpt"])
            self.assertLessEqual(len(rows[2]["match_excerpt"]), 65)
            self.assertEqual(rows[2]["message_count"], 4)
            self.assertEqual(store.search_sessions("%_", 2, 0)[0]["id"], older)
            self.assertEqual(store.search_sessions("alpha", 1, 1), rows[1:2])
            self.assertEqual(store.search_sessions("开会", 1, 0)[0]["id"], older)
            self.assertEqual(store.search_sessions("结束", 1, 0)[0]["id"], project)
            self.assertEqual(store.search_sessions("   ", 1, 0), store.list_sessions(1, 0))
            self.assertEqual(store.search_sessions("不存在", 10, 0), [])
            store.delete_session(older)
            self.assertEqual(store.search_sessions("%_", 2, 0), [])

    def test_old_database_searches_existing_rows_after_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY,tier TEXT,title TEXT,created_at TEXT,updated_at TEXT)")
                db.execute("INSERT INTO sessions VALUES ('original','l1','旧标题','a','b')")
            store = ConversationStore(path)
            result = store.search_sessions("旧标", 1, 0)[0]
            self.assertEqual(result["id"], "original")
            self.assertEqual(result["message_count"], 0)
            self.assertIsNone(result["match_excerpt"])

    def test_api_paginates_only_current_owner_without_loading_a_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts = Accounts(Path(tmp))
            alice, bob = accounts.issue("alice"), accounts.issue("bob")
            auth = {"Authorization": "Bearer " + alice}
            store = accounts.workspace(accounts.lookup(alice))
            other = accounts.workspace(accounts.lookup(bob))
            hidden = other.create_session("l2", "共享名称")
            other.append_turn(hidden, "只属于另一账号", "共享名称")
            ids = [store.create_session("l1", "共享名称") for _ in range(33)]
            accounts.configure("alice", models="none")
            engine = FakeBackend()
            with TestClient(create_app(accounts, engine)) as client:
                def search(query, offset=0):
                    return client.get("/api/sessions", headers=auth,
                                      params={"q": query, "limit": 30, "offset": offset})
                first, last = search("共享名称").json(), search("共享名称", 30).json()
                self.assertEqual([r["id"] for r in first + last], list(reversed(ids)))
                self.assertEqual(search("只属于另一账号").json(), [])
                self.assertEqual(client.get("/api/sessions", params={"q": "共享名称"}).status_code, 401)
                self.assertEqual(search("长" * 129).status_code, 422)
                self.assertEqual(engine.starts, [])
