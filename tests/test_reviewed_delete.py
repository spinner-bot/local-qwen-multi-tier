import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from local_qwen.store import ConversationStore, SessionChanged, session_head
from test_scheduler import FakeBackend


class ReviewedDeleteAPI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.accounts = Accounts(Path(tmp.name))
        token = self.accounts.issue("林")
        self.auth = {"Authorization":"Bearer "+self.accounts.issue_device("林","平板")}
        self.foreign = {"Authorization":"Bearer "+self.accounts.issue("周")}
        self.store = self.accounts.workspace(self.accounts.lookup(token))
        self.sid = self.store.create_session("l1","交接")
        self.path = "/api/sessions/"+self.sid
        self.engine = FakeBackend()
        self.api = self.enterContext(TestClient(create_app(self.accounts,self.engine)))

    def review(self):
        head = self.api.get("/api/status",params={"session_id":self.sid},headers=self.auth).json()["session"]
        return {"title":head["title"],"latest_id":head["latest_id"]}

    def remove(self, body):
        return self.api.post(self.path+"/delete",headers=self.auth,json=body)

    def test_append_and_rename_each_invalidate_review_without_touching_saved_work(self):
        empty = self.review()
        self.assertEqual(empty,{"title":"","latest_id":0})
        self.store.append_turn(self.sid,"旧标题","回答",request_key="old",fingerprint="fp")
        first = self.review()
        self.store.append_turn(self.sid,"新交接","新回答")
        newer = self.review()
        self.store.rename_session(self.sid,"复核 🧭 <已阅>","旧标题")
        current = self.review()
        self.store.remember("代号","青竹","交接")
        fork, _ = self.store.fork_session(self.sid,"l2")
        original = self.api.get(self.path+"/export?format=json",headers=self.auth).content
        for stale in (empty, first, newer, {**current,"latest_id":first["latest_id"]}):
            conflict = self.remove(stale)
            self.assertEqual(conflict.status_code,412)
            self.assertEqual(conflict.json()["code"],"session_changed")
            self.assertEqual(conflict.json()["current"],{"id":self.sid,**current})
            self.assertEqual(conflict.headers["Cache-Control"],"private, no-store")
            self.assertEqual(self.api.get(self.path+"/export?format=json",headers=self.auth).content,original)
            self.assertEqual(self.store.receipt(self.sid,"old")["fingerprint"],"fp")
        self.accounts.configure("林",models="none")
        gone = self.remove(current)
        self.assertEqual((gone.status_code,gone.content),(204,b""))
        self.assertIsNone(self.store.receipt(self.sid,"old"))
        self.assertEqual(self.remove(current).status_code,404)
        self.assertEqual(len(self.store.history(fork["id"])),4)
        self.assertEqual(self.store.memories("交接"),[{"key":"代号","value":"青竹"}])
        self.assertEqual(self.engine.starts,[])

    def test_owner_isolation_and_invalid_conditions_never_delete(self):
        review = self.review()
        self.assertEqual(self.api.post(self.path+"/delete",json=review).status_code,401)
        unknown = self.api.post("/api/sessions/missing/delete",headers=self.foreign,json=review)
        hidden = self.api.post(self.path+"/delete",headers=self.foreign,json=review)
        self.assertEqual((hidden.status_code,hidden.json()),(404,unknown.json()))
        for bad in ({}, {"title":""}, {"latest_id":0}, {**review,"extra":1}, {**review,"title":None},
                    *({**review,"latest_id":n} for n in (-1,2**63,False,"0",0.5))):
            self.assertEqual(self.remove(bad).status_code,422,bad)
        self.assertEqual(self.review(),review)
        self.assertEqual(self.remove(review).status_code,204)


class ReviewedDeleteStorage(unittest.TestCase):
    def test_review_is_checked_after_an_already_locked_writer_finishes(self):
        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=1) as pool:
            store = ConversationStore(Path(tmp)/"work.sqlite")
            for commit in (True,False):
                with self.subTest(commit=commit), closing(sqlite3.connect(store.path)) as writer:
                    sid = store.create_session("l1")
                    writer.execute("BEGIN IMMEDIATE")
                    writer.executemany("INSERT INTO messages(session_id,role,content,created_at) VALUES (?,?,?,'now')",
                                       [(sid,"user","桌面新增"),(sid,"assistant","已保存")])
                    attempted = threading.Event()
                    connect = store._connect
                    @contextmanager
                    def traced():
                        with connect() as db:
                            db.set_trace_callback(lambda sql: attempted.set() if sql=="BEGIN IMMEDIATE" else None)
                            yield db
                    with patch.object(store,"_connect",traced):
                        job = pool.submit(store.delete_session,sid,("",0))
                        self.assertTrue(attempted.wait(3))
                        if commit:
                            writer.commit()
                            with self.assertRaises(SessionChanged) as conflict:
                                job.result(5)
                            self.assertEqual(conflict.exception.head,session_head(store.path,sid))
                            self.assertEqual(len(store.history(sid)),2)
                        else:
                            writer.rollback()
                            self.assertTrue(job.result(5))
                            self.assertIsNone(store.session(sid))
