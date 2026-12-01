import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


class SessionSyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.accounts = Accounts(Path(temp.name))
        alice = self.accounts.issue("alice")
        bob = self.accounts.issue("bob")
        self.alice = self.accounts.lookup(alice)
        self.bob = self.accounts.lookup(bob)
        self.auth = {"Authorization": "Bearer " + alice}
        self.peer = {"Authorization": "Bearer " + bob}
        self.store = self.accounts.workspace(self.alice)
        self.sid = self.store.create_session("l1")
        self.backend = FakeBackend()
        self.client = TestClient(create_app(self.accounts, self.backend))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def status(self, headers):
        return self.client.get("/api/status", params={"session_id":self.sid}, headers=headers)

    def test_status_only_reads_selected_account_and_preserves_original_response(self):
        self.assertNotIn("session", self.client.get("/api/status", headers=self.auth).json())
        self.assertEqual(self.status(self.auth).json()["session"], {"id":self.sid, "title":"", "latest_id":0})
        self.store.append_turn(self.sid, "标题", "私有正文")
        response = self.status(self.auth)
        latest = self.store.messages_after(self.sid, 0, 2)[-1]["id"]
        self.assertEqual(response.json()["session"], {"id":self.sid, "title":"标题", "latest_id":latest})
        self.assertNotIn("私有正文", response.text)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertIsNone(self.status(self.peer).json()["session"])
        self.assertFalse(self.accounts.workspace_path(self.bob).exists())
        self.assertEqual(self.status({}).status_code, 401)
        self.assertTrue(self.store.delete_session(self.sid))
        self.assertIsNone(self.status(self.auth).json()["session"])
        self.assertEqual(self.backend.starts, [])

    def test_writer_does_not_block_status_or_publish_uncommitted_rows(self):
        self.store.append_turn(self.sid, "问", "答")
        url = "/api/sessions/"+self.sid
        previous = self.status(self.auth).json()["session"]
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("INSERT INTO messages(session_id,role,content,created_at) VALUES(?,?,?,?)",
                           [(self.sid, "user", "追加", "now"), (self.sid, "assistant", "新答", "now")])
            self.assertEqual(self.status(self.auth).json()["session"], previous)
            db.commit()
        current = self.status(self.auth).json()["session"]
        self.assertGreater(current["latest_id"], previous["latest_id"])
        added = self.client.get(url, params={"after":previous["latest_id"]}, headers=self.auth).json()
        self.assertEqual([r["content"] for r in added["messages"]], ["追加", "新答"])
        self.assertEqual(added["messages"][-1]["id"], current["latest_id"])
        self.assertFalse(added["has_more"])
        self.assertEqual(self.backend.starts, [])
