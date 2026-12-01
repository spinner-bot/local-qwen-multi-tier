import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from local_qwen.sse import EventData
from local_qwen.usage import record_completion, token_usage, usage_report
from test_scheduler import FakeBackend
from test_turn_stream import Chunks, DONE, event


MEASURED = {"prompt_tokens":11, "completion_tokens":3, "total_tokens":14}
LIVE = {"Accept":"application/x-ndjson"}


class UsageTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.accounts = Accounts(Path(tmp))
        a,b = [self.accounts.issue(name) for name in ("甲","乙")]
        self.store = self.accounts.workspace(self.accounts.lookup(a))
        self.a,self.b = [{"Authorization":"Bearer "+t} for t in (a,b)]
        self.mode = "ok"
        self.measured = MEASURED
        self.calls = []
        self.wire = None
        def backend(request):
            body = json.loads(request.content)
            self.calls.append(body)
            if self.mode == "failed":
                return httpx.Response(503)
            if body["stream"]:
                receipt = json.dumps({"choices":[],"usage":self.measured}).encode()
                pieces = self.wire if self.wire is not None else [event("答","stop"),b"data: "+receipt+b"\n\n",DONE]
                return httpx.Response(200,stream=Chunks(pieces))
            return httpx.Response(200,json={"choices":[{"message":{"content":"答"},"finish_reason":"stop"}],
                                           "usage":self.measured})
        self.engine = FakeBackend()
        self.api = self.enterContext(TestClient(create_app(self.accounts,self.engine,
                                            transport=httpx.MockTransport(backend)),raise_server_exceptions=False))
        self.sid = self.store.create_session("l1","项目")
        self.path = "/api/sessions/"+self.sid

    def report(self, auth=None):
        response = self.api.get("/api/usage",headers=self.a if auth is None else auth)
        self.assertEqual(response.status_code,200)
        self.assertIn("no-store",response.headers["cache-control"])
        return response.json()

    def test_workspace_original_replay_fork_import_delete_and_isolation(self):
        self.assertFalse(self.report()["by_model"])
        self.assertFalse(self.engine.starts)
        for stream in (True,False):
            key={"Idempotency-Key":str(stream),**self.a}
            body={"content":"只属于自己的问题"}
            for live in (stream,not stream):
                ans=self.api.post(self.path+"/turns",headers={**key,**(LIVE if live else {})},json=body)
                row=json.loads(ans.content.splitlines()[-1]) if live else ans.json()
                self.assertEqual(row["usage"],MEASURED)
            self.assertEqual(self.report()["totals"]["requests"],1 if stream else 2)
        self.assertEqual(len(self.calls),2)
        self.assertEqual(self.calls[0]["stream_options"],{"include_usage":True})
        rows=self.api.get(self.path+"/history",headers=self.a).json()["messages"]
        self.assertEqual([r.get("usage") for r in rows],[None,MEASURED,None,MEASURED])
        self.assertEqual(self.api.get(self.path,headers=self.a).json()["messages"],rows)
        full=self.report()
        self.assertNotIn("只属于自己的问题",json.dumps(full,ensure_ascii=False))
        self.assertEqual(full["totals"],{"requests":2,"reported_requests":2,"prompt_tokens":22,
                                        "completion_tokens":6,"total_tokens":28})
        self.assertEqual(full["by_model"],[{"model":"l1","source":"workspace",**full["totals"]}])
        branch=self.api.post(self.path+"/fork",headers=self.a,json={"model":"l2"}).json()["id"]
        self.assertEqual(self.api.get("/api/sessions/"+branch,headers=self.a).json()["messages"][-1]["usage"],MEASURED)
        archive=self.api.get(self.path+"/export?format=json",headers=self.a).json()
        self.assertEqual(archive["schema_version"],1)
        self.assertNotIn("usage",archive["messages"][-1])
        imported=self.api.post("/api/sessions/import",headers=self.b,json=archive)
        self.assertEqual(imported.status_code,201)
        self.assertEqual(self.api.delete(self.path,headers=self.a).status_code,204)
        self.accounts.configure("甲",models="none")
        self.assertEqual(self.report(),full)
        self.assertEqual(self.report(self.b)["totals"]["requests"],0)
        self.assertEqual(self.api.get("/api/usage").status_code,401)

    def test_native_sse_is_byte_transparent_and_coverage_reports_absent_receipts(self):
        body={"model":"l2","messages":[{"role":"user","content":"你好"}],"stream":True}
        partial=b'data: {"choices":[{"delta":{"content":"x"}}],"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}\n\n'
        prefix=b': heartbeat\r\nid: a\r\n\r\n'+partial+event("答","stop")
        final=b'data: {"choices":[],\rdata: "usage":{"prompt_tokens":11,"completion_tokens":3,"total_tokens":14}}\r\r'
        for tail,options in [(final+DONE,{"stream_options":{"include_usage":True}}),(DONE,{})]:
            wire=prefix+tail
            self.wire=[bytes([c]) for c in wire]
            result=self.api.post("/v1/chat/completions",headers=self.a,json={**body,**options})
            self.assertEqual(result.content,wire)
            self.assertEqual(self.calls[-1].get("stream_options"),options.get("stream_options"))
        for wire in (event("partial"),prefix,prefix+b'data: {"error":{}}\n\n'+DONE,event("partial")+DONE):
            self.wire=[wire]
            self.assertEqual(self.api.post("/v1/chat/completions",headers=self.a,json=body).content,wire)
        self.assertEqual(self.report()["totals"],{"requests":2,"reported_requests":1,**MEASURED})
        self.assertEqual(self.report()["by_model"][0]["source"],"api")

    def test_invalid_missing_zero_and_refused_measurements(self):
        self.assertIsNone(token_usage({"prompt_tokens":1,"completion_tokens":2}))
        values=[None,{**MEASURED,"prompt_tokens":True},{**MEASURED,"total_tokens":11},
                {**MEASURED,"completion_tokens":-1},{**MEASURED,"prompt_tokens":2**60}]
        body={"model":"l1","messages":[{"role":"user","content":"test"}]}
        for i,invalid in enumerate(values):
            self.measured=invalid
            self.assertIsNone(token_usage(invalid))
            result=self.api.post("/v1/chat/completions",headers=self.a,json=body)
            self.assertEqual(result.json()["usage"],invalid)
            answer=self.api.post(self.path+"/turns",headers=self.a,json={"content":str(i)})
            self.assertNotIn("usage",answer.json())
        zero=dict.fromkeys(MEASURED,0)
        self.measured={**zero,"completion_tokens_details":{"reasoning_tokens":0}}
        self.assertEqual(self.api.post(self.path+"/turns",headers=self.a,json={"content":"zero"}).json()["usage"],zero)
        self.mode="failed"
        self.assertEqual(self.api.post("/v1/chat/completions",headers=self.a,json=body).status_code,503)
        self.assertEqual(self.report()["totals"],{"requests":11,"reported_requests":1,**zero})

    def test_failed_ledger_write_rolls_back_workspace_and_retry_counts_once(self):
        with sqlite3.connect(self.store.path) as db:
            db.execute("CREATE TRIGGER fail_count BEFORE INSERT ON daily_usage BEGIN SELECT RAISE(ABORT,'full'); END")
        key={**self.a,"Idempotency-Key":"retry"}
        body={"content":"写入"}
        self.assertEqual(self.api.post(self.path+"/turns",headers=key,json=body).status_code,500)
        with self.assertLogs("local_qwen.turn_stream",level="ERROR"):
            out=self.api.post(self.path+"/turns",headers={**key,**LIVE},json=body)
        self.assertEqual(json.loads(out.content.splitlines()[-1])["type"],"error")
        self.assertFalse(self.store.history(self.sid))
        self.assertIsNone(self.store.receipt(self.sid,"retry"))
        with self.assertLogs("local_qwen.gateway",level="ERROR"):
            out=self.api.post("/v1/chat/completions",headers=self.a,json={"model":"l1","messages":[{"role":"user","content":"x"}]})
        self.assertEqual(out.json()["usage"],MEASURED)
        self.assertFalse(self.report()["by_model"])
        with sqlite3.connect(self.store.path) as db:
            db.execute("DROP TRIGGER fail_count")
        for _ in range(2):
            self.assertEqual(self.api.post(self.path+"/turns",headers=key,json=body).json()["usage"],MEASURED)
        self.assertEqual(self.report()["totals"]["requests"],1)

    def test_utc_inclusive_days_and_legacy_rows(self):
        self.store.append_turn(self.sid,"早期问题","旧答")
        self.assertEqual(self.report()["totals"]["requests"],0)
        with self.store._connect() as db:
            for day in ("2024-02-28","2024-02-29","2024-03-01","2024-03-02"):
                record_completion(db,day,"l1","api",MEASURED)
            result=usage_report(db,date(2024,3,1),2)
        self.assertEqual((result["from_date"],result["through_date"],result["totals"]["requests"]),
                         ("2024-02-29","2024-03-01",2))
        for end in ("2024-03-01","0001-01-01"):
            response=self.api.get("/api/usage",headers=self.a,params={"days":2,"through":end})
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()["through_date"],end)
            self.assertEqual(response.json()["totals"]["requests"],2 if end=="2024-03-01" else 0)
        invalid=self.api.get("/api/usage",headers=self.a,params={"through":"2023-02-29"})
        self.assertEqual(invalid.status_code,422)
        for days in (0,366,"abc"):
            self.assertEqual(self.api.get("/api/usage",headers=self.a,params={"days":days}).status_code,422)

    def test_split_crlf_bom_multiline_and_large_terminal_event(self):
        decoder=EventData()
        wire=b"\xef\xbb\xbfdata: a\r\n\r\ndata: b\rdata: c\r\r"
        actual=[row for byte in wire for row in decoder.feed(bytes([byte]))]
        self.assertEqual(actual,[b"a",b"b\nc"])
        last={"choices":[{"delta":{"content":"x"*(1024*1024+1)},"finish_reason":"length"}],"usage":MEASURED}
        data=b"data: "+json.dumps(last).encode()+b"\n\n"+DONE
        self.wire=[data[i:i+65536] for i in range(0,len(data),65536)]
        result=self.api.post("/v1/chat/completions",headers=self.a,
                             json={"model":"l1","stream":True,"messages":[{"role":"user","content":"long"}]})
        self.assertEqual(result.content,data)
        self.assertEqual(self.report()["totals"],{"requests":1,"reported_requests":1,**MEASURED})
