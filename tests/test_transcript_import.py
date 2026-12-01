"""Exercise the actual export and import routes against isolated on-disk workspaces."""
import asyncio
import copy
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


class ImportTests(unittest.TestCase):
    path = "/api/sessions/import"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.accounts = Accounts(Path(tmp.name))
        alice, bob = [self.accounts.issue(name) for name in ("甲", "乙")]
        self.a, self.b = [{"Authorization":"Bearer "+t, "Content-Type":"application/json"} for t in (alice,bob)]
        self.store, self.other = [self.accounts.workspace(self.accounts.lookup(t)) for t in (alice,bob)]
        self.sid = self.store.create_session("l1", "工作")
        self.store.append_turn(self.sid, "问题🙂", '原文\r\n"答"\\', request_key="old", fingerprint="only-source",
                               finish_reason="length", history_context={"total_turns":3,"included_turns":1})
        self.engine = FakeBackend()
        self.prompts = []
        def answer(request):
            self.prompts.append(json.loads(request.content)["messages"])
            return httpx.Response(200, json={"choices":[{"message":{"content":"继续"}}]})
        self.app = create_app(self.accounts, self.engine, import_max_mib=2, transport=httpx.MockTransport(answer))
        self.http = self.enterContext(TestClient(self.app, raise_server_exceptions=False))
        self.raw = self.export(self.sid, self.a).content
        self.data = json.loads(self.raw)

    def export(self, sid, auth):
        return self.http.get("/api/sessions/"+sid+"/export?format=json", headers=auth)

    def post(self, body=None, *, auth=None, key=None, model=None):
        headers = dict(self.b if auth is None else auth)
        if key is not None:
            headers["Idempotency-Key"] = key
        return self.http.post(self.path, headers=headers, params={} if model is None else {"model":model},
                              content=self.raw if body is None else body)

    def test_restore_preserves_source_scope_metadata_and_fresh_ids(self):
        self.store.remember("测站", "甲站", project="工作")
        self.other.remember("测站", "乙站", project="工作")
        self.accounts.configure("乙",models="l2")
        self.assertEqual(self.post().status_code,403)
        self.assertEqual(self.post(model="missing").status_code,404)
        own = self.post(auth=self.a)
        self.assertEqual(own.status_code,201)
        own_rows = self.export(own.json()["id"], self.a).json()["messages"]
        self.assertGreater(own_rows[0]["id"],self.data["messages"][-1]["id"])
        response = self.post(model="l2", key="device-1")
        self.assertEqual(response.status_code,201)
        self.assertIn("no-store",response.headers["cache-control"])
        sid = response.json()["id"]
        self.assertEqual(response.json(),{**self.data["session"],"id":sid,"tier":"l2"})
        restored = self.export(sid, self.b).json()
        self.assertEqual(len(restored["messages"]),2)
        for source, row in zip(self.data["messages"], restored["messages"]):
            expected = {**source,"id":row["id"]}
            if row["role"]=="assistant":
                expected["origin_tier"] = "l1"
            self.assertEqual(row,expected)
        self.assertEqual(self.export(sid,self.a).status_code,404)
        self.assertEqual(self.export(self.sid,self.b).status_code,404)
        self.assertEqual(self.export(self.sid,self.a).content,self.raw)
        self.assertIsNone(self.other.receipt(sid,"old"))
        self.assertEqual([r["value"] for r in self.other.memories("工作")],["乙站"])
        back = self.post(self.export(sid,self.b).content, auth=self.a, model="l3")
        self.assertEqual(back.status_code,201)
        self.assertEqual(self.export(back.json()["id"],self.a).json()["messages"][-1]["origin_tier"],"l1")
        self.assertFalse(self.engine.starts)

    def test_historical_text_larger_than_inference_limit_roundtrips_and_can_continue(self):
        for long_answer in ("末"*200001, "🙂"*200001, "\x00"+"a"*200000):
            with self.subTest(bytes=len(long_answer.encode())):
                source = self.store.create_session("l1","工作")
                self.store.append_turn(source,"最早的问题","过去")
                self.store.append_turn(source,"旧超长答复",long_answer)
                self.store.append_turn(source,"最近的问题","之后的完整问答")
                self.store.remember("甲","源账号资料",project="工作")
                self.other.remember("乙","当前项目资料",project="工作")
                raw = self.export(source,self.a).content
                response = self.post(raw)
                self.assertEqual(response.status_code,201,response.text)
                sid = response.json()["id"]
                self.assertEqual(self.export(sid,self.b).json()["messages"][3]["content"],long_answer)
                answer = self.http.post("/api/sessions/"+sid+"/turns",headers=self.b,json={"content":"下一题"})
                self.assertEqual(answer.status_code,200,answer.text)
                self.assertEqual(answer.json()["history_context"],{"total_turns":3,"included_turns":1})
                prompt = self.prompts[-1]
                self.assertIn("当前项目资料",prompt[0]["content"])
                self.assertNotIn("源账号资料",prompt[0]["content"])
                self.assertEqual([m["content"] for m in prompt[1:]],["最近的问题","之后的完整问答","下一题"])

    def test_parallel_duplicate_replays_conflicts_and_deleted_receipts(self):
        def restore(_):
            response = self.post(key="shared")
            return response.status_code, response.json()["id"]
        with ThreadPoolExecutor(8) as pool:
            attempts = list(pool.map(restore, range(16)))
        self.assertEqual(sorted(code for code,_ in attempts),[200]*15+[201])
        self.assertEqual(len({sid for _,sid in attempts}),1)
        sid = attempts[0][1]
        self.assertEqual(self.post(self.raw+b" ",key="shared").status_code,409)
        self.assertEqual(self.post(key="shared",model="l2").status_code,409)
        self.assertEqual(self.post(auth=self.a,key="shared").status_code,201)
        self.assertTrue(self.other.delete_session(sid))
        self.assertEqual(self.post(key="shared").status_code,410)
        self.assertEqual(self.other.list_sessions(),[])

    def test_unordered_fields_empty_and_older_exports(self):
        session = {**self.data["session"],"title":""}
        rows = [{k:v for k,v in row.items() if k in ("id","role","content","created_at")}
                for row in self.data["messages"]]
        for messages in ([],rows):
            raw = json.dumps({"messages":messages,"session":session,"schema_version":1}).encode("utf-8-sig")
            response = self.post(raw)
            self.assertEqual(response.status_code,201,response.text)
            saved = self.export(response.json()["id"],self.b).json()
            self.assertEqual(saved["session"]["title"],"")
            self.assertEqual([{**item,"id":old["id"]} for item,old in zip(saved["messages"],messages)],messages)
            self.assertEqual(len(saved["messages"]),len(messages))

    def test_bad_archives_return_sanitized_errors_and_publish_nothing(self):
        invalid = [self.raw[:-2], self.raw+b"{}", b"[]", b"{", b'{"messages":[],"messages":[]}',
                   self.raw.replace(b'"role":', b'"role":"user","role":',1)]
        variants = [
            lambda d:d.update(schema_version=True), lambda d:d.update(schema_version=2),
            lambda d:d.update(memories=["secret"]), lambda d:d.pop("session"),
            lambda d:d["session"].update(title="x"*101), lambda d:d["messages"].pop(),
            lambda d:d["messages"][0].update(role="system"), lambda d:d["messages"][1].update(role="tool"),
            lambda d:d["messages"][1].update(id=d["messages"][0]["id"]),
            lambda d:d["messages"][0].update(content=["private-content"]),
            lambda d:d["messages"][0].update(finish_reason="length"),
            lambda d:d["messages"][1].update(history_context={"total_turns":2,"included_turns":3}),
            lambda d:d["messages"][1].update(history_context={"total_turns":True,"included_turns":0}),
            lambda d:d["messages"][1].update(history_context={"total_turns":2,"included_turns":0,"extra":1}),
            lambda d:d["messages"][1].update(finish_reason="private-content"),
        ]
        for mutate in variants:
            obj = copy.deepcopy(self.data)
            mutate(obj)
            invalid.append(json.dumps(obj).encode())
        for i,body in enumerate(invalid):
            with self.subTest(index=i):
                response = self.post(body,key="retry")
                self.assertEqual(response.status_code,422, response.text)
                self.assertNotIn("private-content",response.text)
        self.assertFalse(self.other.list_sessions())
        self.assertEqual(self.post(key="retry").status_code,201)

    def test_transaction_failure_rolls_back_session_messages_and_receipt(self):
        with sqlite3.connect(self.other.path) as db:
            db.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON messages WHEN new.role='assistant'
                          BEGIN SELECT RAISE(ABORT, 'simulated storage failure'); END""")
        self.assertEqual(self.post(key="rollback").status_code,500)
        with sqlite3.connect(self.other.path) as db:
            for table in ("sessions","messages","import_receipts"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM "+table).fetchone()[0],0)
            db.execute("DROP TRIGGER fail_second")
        self.assertEqual(self.post(key="rollback").status_code,201)

    def test_upload_limits_produce_the_same_result_for_chunks_and_known_length(self):
        size = 2*1024*1024
        full = self.raw.ljust(size,b" ")
        self.assertEqual(self.post(full).status_code,201)
        self.assertEqual(self.post(iter([self.raw,full[len(self.raw):]])).status_code,201)
        self.assertEqual(self.post(full+b" ").status_code,413)
        self.assertEqual(self.post(iter([full,b" "])).status_code,413)
        self.assertEqual(self.http.post("/api/sessions",headers=self.b,content=full).status_code,413)
        self.assertEqual(self.post(auth={**self.b,"Content-Type":"text/plain"}).status_code,415)
        self.assertEqual(self.post(key="invalid key").status_code,422)
        self.assertEqual(len(self.other.list_sessions()),2)

    def asgi(self, headers, receive):
        messages = []
        scope = {"type":"http","method":"POST","scheme":"http","path":self.path,"query_string":b"",
                 "headers":[(name.lower().encode(),value.encode()) for name,value in headers.items()]}
        async def send(message):
            messages.append(message)
        asyncio.run(self.app(scope,receive,send))
        return next(m["status"] for m in messages if m["type"]=="http.response.start")

    def test_authentication_precedes_body_and_revocation_during_upload_applies(self):
        async def unread():
            raise AssertionError("body read before authentication or length validation")
        self.assertEqual(self.asgi({},unread),401)
        self.assertEqual(self.asgi({**self.b,"Content-Length":"3000000"},unread),413)
        self.assertEqual(self.asgi({**self.b,"Content-Length":"-2"},unread),400)
        async def revoked():
            self.accounts.revoke("乙")
            return {"type":"http.request","body":self.raw}
        self.assertEqual(self.asgi(self.b,revoked),401)
        self.assertFalse(self.other.list_sessions())

    def test_connection_interrupted_mid_file_keeps_working_state(self):
        chunks = iter([{"type":"http.request","body":self.raw[:50],"more_body":True},{"type":"http.disconnect"}])
        async def receive():
            return next(chunks)
        self.assertEqual(self.asgi({**self.b,"Idempotency-Key":"partial"},receive),400)
        self.assertFalse(self.other.list_sessions())
        self.assertEqual(self.post(key="partial").status_code,201)
