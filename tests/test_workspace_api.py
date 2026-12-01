import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from local_qwen.store import ConversationStore
from test_scheduler import FakeBackend


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.accounts = Accounts(Path(tmp.name))
        self.a, self.b = [{"Authorization":"Bearer " + self.accounts.issue(name)} for name in ("alice","bob")]
        self.prompts = []
        self.mode = "ok"
        self.started = threading.Event()
        self.resume = threading.Event()
        async def reply(req):
            self.prompts.append(json.loads(req.content)["messages"])
            if self.mode == "fail":
                return httpx.Response(503)
            if self.mode == "wait":
                self.started.set()
                for _ in range(300):
                    if self.resume.is_set():
                        break
                    await asyncio.sleep(.01)
            return httpx.Response(200, json={"choices":[{"message":{"content":"answer"}}]})
        self.app = create_app(self.accounts, FakeBackend(), transport=httpx.MockTransport(reply))
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__,None,None,None)
        self.path = "/api/sessions/"+self.client.post("/api/sessions",headers=self.a,
            json={"model":"l1","project":"研发"}).json()["id"]

    def ask(self, text):
        return self.client.post(self.path+"/turns",headers=self.a,json={"content":text})

    def test_cross_terminal_restore_and_pagination(self):
        self.assertEqual(self.ask("first").status_code,200)
        self.assertEqual(self.ask("second").status_code,200)
        self.assertEqual(self.prompts[1][1:3],self.prompts[0][1:]+[{"role":"assistant","content":"answer"}])
        other = TestClient(self.app)
        self.addCleanup(other.close)
        first = other.get(self.path,params={"limit":2},headers=self.a).json()
        self.assertTrue(first["has_more"])
        last = other.get(self.path,params={"after":first["messages"][-1]["id"]},headers=self.a).json()
        self.assertFalse(last["has_more"])
        self.assertEqual([m["content"] for m in last["messages"]],["second","answer"])

    def test_access_boundaries_and_scope(self):
        for headers, project, key, val in [(self.a,"","个人","shared"),(self.a,"研发","术语","red"),
                (self.a,"采购","采购","blue"),(self.b,"研发","同名项目","other")]:
            self.assertEqual(self.client.put("/api/memories",headers=headers,
                json={"key":key,"value":val,"project":project}).status_code,200)
        self.assertEqual(self.ask("query").status_code,200)
        context = self.prompts[-1][0]["content"]
        self.assertIn("shared",context)
        self.assertIn("red",context)
        self.assertNotIn("blue",context)
        self.assertNotIn("other",context)
        self.assertEqual(self.client.get("/api/sessions",headers=self.b).json(),[])
        self.assertEqual(self.client.get(self.path,headers=self.b).status_code,404)
        self.assertEqual(self.client.post(self.path+"/turns",headers=self.b,json={"content":"a"}).status_code,404)
        self.assertEqual(self.client.delete(self.path,headers=self.b).status_code,404)
        self.assertEqual(self.client.delete("/api/memories",params={"key":"术语","project":"研发"},headers=self.b).status_code,404)
        self.assertEqual(self.client.delete(self.path,headers=self.a).status_code,204)

    def test_parallel_turn_and_failure_leave_history_consistent(self):
        self.mode = "fail"
        self.assertEqual(self.ask("bad").status_code,503)
        self.assertEqual(self.client.get(self.path,headers=self.a).json()["messages"],[])
        self.mode = "wait"
        responses = []
        worker = threading.Thread(target=lambda:responses.append(self.ask("one")))
        worker.start()
        try:
            self.assertTrue(self.started.wait(2))
            self.assertEqual(self.ask("two").status_code,409)
            self.assertEqual(self.client.delete(self.path,headers=self.a).status_code,409)
            snapshot = self.client.get(self.path+"/export?format=json", headers=self.a)
            self.assertEqual(snapshot.status_code, 200)
            self.assertEqual(snapshot.json()["messages"], [])
            fork = self.client.post(self.path+"/fork", headers=self.a, json={"model":"l2"})
            self.assertEqual(fork.status_code, 201)
            child_path = "/api/sessions/" + fork.json()["id"]
        finally:
            self.resume.set()
            worker.join(5)
        self.assertEqual(responses[0].status_code,200)
        self.assertEqual(len(self.client.get(self.path,headers=self.a).json()["messages"]),2)
        self.assertEqual(self.client.get(child_path, headers=self.a).json()["messages"], [])
        snapshot = self.client.get(self.path+"/export?format=json", headers=self.a).json()
        self.assertEqual([item["content"] for item in snapshot["messages"]], ["one", "answer"])


class MigrationTests(unittest.TestCase):
    def test_legacy_database_opens_without_losing_a_conversation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"old.sqlite"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY,tier TEXT,title TEXT,created_at TEXT,updated_at TEXT)")
                db.execute("INSERT INTO sessions VALUES ('original','l1','title','yesterday','yesterday')")
            store = ConversationStore(path)
            self.assertEqual(store.session("original")["project"],"")
            store.append_turn("original","before","after")
            self.assertEqual(len(ConversationStore(path).history("original")),2)
            with store.transcript("original") as (meta, messages):
                self.assertEqual((meta["title"], meta["project"]), ("title", ""))
                self.assertEqual([m["content"] for m in messages], ["before", "after"])
