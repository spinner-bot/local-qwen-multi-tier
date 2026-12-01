import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


class HistoryNavigation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        accounts = Accounts(Path(temp.name))
        token = accounts.issue("甲")
        self.auth = {"Authorization":"Bearer "+token}
        self.other = {"Authorization":"Bearer "+accounts.issue("乙")}
        self.store = accounts.workspace(accounts.lookup(token))
        self.sid = self.store.create_session("l1", "试验")
        self.path = "/api/sessions/"+self.sid+"/history"
        self.engine = FakeBackend()
        self.client = TestClient(create_app(accounts, self.engine))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def page(self, **params):
        response = self.client.get(self.path, headers=self.auth, params=params)
        response.raise_for_status()
        return response.json()

    def test_latest_and_two_directions_under_interleaved_ids_and_new_writes(self):
        other_sid = self.store.create_session("l1")
        for i in range(7):
            self.store.append_turn(self.sid, f"问{i}", f"答{i}")
            self.store.append_turn(other_sid, "另一问题", "另一回答")
        all_rows = self.store.messages_after(self.sid, 0, 100)
        tail = self.page(limit=4)
        self.assertEqual(tail["messages"], all_rows[-4:])
        self.assertTrue(tail["has_older"])
        self.assertFalse(tail["has_newer"])
        self.store.append_turn(self.sid, "另一终端新增", "新答")
        older = self.page(before=tail["messages"][0]["id"], limit=4)
        self.assertEqual(older["messages"], all_rows[-8:-4])
        self.assertTrue(older["has_newer"])
        newer = self.page(after=older["messages"][-1]["id"], limit=4)
        self.assertEqual(newer["messages"], tail["messages"])
        self.assertTrue(newer["has_newer"])
        first = self.page(before=all_rows[1]["id"], limit=4)
        self.assertEqual(first["messages"], all_rows[:1])
        self.assertFalse(first["has_older"])
        self.assertEqual(self.page(before=all_rows[0]["id"])["messages"], [])
        self.assertEqual(self.page(limit=1)["messages"][0]["content"], "新答")
        self.assertEqual(self.engine.starts, [])

    def test_search_anchor_hits_actual_body_and_checks_owner_and_session(self):
        self.store.append_turn(self.sid, "标题", "旧版本 A%_<测站>")
        self.store.append_turn(self.sid, "下一轮", "已完成")
        hit, = self.client.get("/api/sessions", params={"q":"a%_<测站>"}, headers=self.auth).json()
        anchor = hit["match_id"]
        page = self.page(through=anchor)
        self.assertEqual([row["content"] for row in page["messages"]], ["标题", "旧版本 A%_<测站>"])
        self.assertTrue(page["has_newer"])
        self.assertFalse(page["has_older"])
        other_sid = self.store.create_session("l2")
        for kind in ("before", "after", "through"):
            self.assertEqual(self.client.get("/api/sessions/"+other_sid+"/history", headers=self.auth,
                                             params={kind:anchor}).status_code, 404)
        self.assertEqual(self.client.get(self.path, headers=self.other, params={"through":anchor}).status_code, 404)
        self.assertEqual(self.client.get(self.path).status_code, 401)
        self.assertEqual(self.client.get(self.path, headers=self.auth, params={"through":99999}).status_code, 404)

    def test_history_page_uses_existing_session_and_id_index(self):
        self.store.append_turn(self.sid, "问", "答")
        anchor = self.store.messages_after(self.sid, 0, 1)[0]["id"]
        connect = sqlite3.connect
        for kwargs in ({}, {"before":anchor}, {"after":anchor}, {"through":anchor}):
            statements = []
            def traced(path):
                db = connect(path)
                db.set_trace_callback(statements.append)
                return db
            with patch("local_qwen.store.sqlite3.connect", traced):
                self.store.history_page(self.sid, 40, **kwargs)
            query, = [s for s in statements if s.startswith("SELECT id,role,content,created_at")]
            with connect(self.store.path) as db:
                steps = [row[-1] for row in db.execute("EXPLAIN QUERY PLAN "+query)]
            self.assertTrue(any("SEARCH messages USING INDEX messages_by_session" in step for step in steps), steps)
            self.assertFalse(any("TEMP B-TREE" in step for step in steps), steps)

    def test_empty_edges_size_and_ambiguous_or_overflowing_cursors(self):
        page = self.page()
        self.assertEqual(page["messages"], [])
        self.assertFalse(page["has_older"] or page["has_newer"])
        for params in ({"limit":0}, {"limit":201}, {"after":0}, {"before":2**63}, {"through":-1},
                       {"before":1,"after":2}, {"through":1,"before":1}):
            with self.subTest(params=params):
                self.assertEqual(self.client.get(self.path, params=params, headers=self.auth).status_code, 422)
        self.store.append_turn(self.sid, "问", "答")
        only = self.page(limit=2)
        self.assertFalse(only["has_older"] or only["has_newer"])
        self.assertEqual(self.page(after=only["messages"][-1]["id"])["messages"], [])
        self.assertEqual(self.engine.starts, [])
