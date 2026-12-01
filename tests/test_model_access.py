import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


class ModelAccessTest(unittest.TestCase):
    def test_change_applies_to_catalog_chat_and_session_but_preserves_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts = Accounts(Path(tmp))
            token = accounts.issue("alice")
            auth = {"Authorization":"Bearer "+token}
            engine = FakeBackend()
            reply = httpx.MockTransport(lambda _:httpx.Response(200,json={"choices":[{"message":{"content":"ok"}}]}))
            with TestClient(create_app(accounts,engine,transport=reply)) as client:
                sid = client.post("/api/sessions",headers=auth,json={"model":"l2"}).json()["id"]
                accounts.configure("alice",models="l1",limit=2)
                names = client.get("/v1/models",headers=auth).json()["data"]
                self.assertEqual([r["id"] for r in names],["l1"])
                body={"model":"l2","messages":[{"role":"user","content":"hi"}]}
                self.assertEqual(client.post("/v1/chat/completions",headers=auth,json=body).status_code,403)
                self.assertEqual(client.post("/api/sessions",headers=auth,json={"model":"l2"}).status_code,403)
                path = "/api/sessions/"+sid
                self.assertEqual(client.post(path+"/turns",headers=auth,json={"content":"test"}).status_code,403)
                self.assertEqual(client.get(path,headers=auth).status_code,200)
                self.assertEqual(engine.starts,[])
                accounts.configure("alice",models="none")
                self.assertEqual(client.get("/v1/models",headers=auth).json()["data"],[])
                accounts.configure("alice",models="all")
                self.assertEqual(client.post(path+"/turns",headers=auth,json={"content":"test"}).status_code,200)
            new_token = accounts.issue("alice",rotate=True)
            self.assertEqual(accounts.lookup(new_token).concurrency,2)
            self.assertNotIn(new_token,json.dumps(accounts.list_users()))
            for options in ({"models":"unknown"},{"limit":0},{"limit":33}):
                with self.assertRaises(ValueError):
                    accounts.configure("alice",**options)
            self.assertEqual(accounts.lookup(new_token).concurrency,2)

    def test_actual_http_quota_is_per_identity(self):
        entered, release = threading.Event(), threading.Event()
        async def reply(request):
            if json.loads(request.content)["messages"][0]["content"] == "wait":
                entered.set()
                for _ in range(600):
                    if release.is_set():
                        break
                    await asyncio.sleep(.01)
            return httpx.Response(200,json={"choices":[{"message":{"content":"ok"}}]})
        with tempfile.TemporaryDirectory() as tmp:
            accounts = Accounts(Path(tmp))
            auths = [{"Authorization":"Bearer "+accounts.issue(n)} for n in ("a","b")]
            accounts.configure("a",limit=1)
            with TestClient(create_app(accounts,FakeBackend(),transport=httpx.MockTransport(reply))) as c:
                def ask(user,text):
                    return c.post("/v1/chat/completions",headers=auths[user],
                                  json={"model":"l1","messages":[{"role":"user","content":text}]})
                result=[]
                worker=threading.Thread(target=lambda:result.append(ask(0,"wait")))
                worker.start()
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(ask(0,"next").status_code,429)
                    self.assertEqual(ask(1,"next").status_code,200)
                finally:
                    release.set()
                    worker.join(8)
                self.assertEqual(result[0].status_code,200)
                self.assertEqual(ask(0,"next").status_code,200)
