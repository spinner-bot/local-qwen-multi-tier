import json
import tempfile
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.context_window import discard_old_pairs, exceeded
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


class ContextWindowTests(unittest.TestCase):
    def test_recognizes_tokenizer_errors_and_stops_without_complete_pairs(self):
        self.assertTrue(exceeded(b'{"error":{"code":"context_length_exceeded"}}'))
        self.assertTrue(exceeded(b'{"message":"The decoder prompt (length 400) is longer than the maximum model length of 200."}'))
        for data in (b"",b"[]",b'{"error":null}',b'{"error":{"message":"bad argument"}}'):
            self.assertFalse(exceeded(data))
        rows = [{"role":"system"},{"role":"assistant"},{"role":"user"}]
        self.assertEqual(discard_old_pairs(rows),0)
        self.assertEqual(len(rows),3)

    def test_retries_only_window_rejection_for_managed_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts = Accounts(Path(tmp))
            token = accounts.issue("a")
            headers = {"Authorization":"Bearer "+token}
            store = accounts.workspace(accounts.lookup(token))
            sid = store.create_session("l1","project")
            store.remember("place","north","project")
            for n in range(8):
                store.append_turn(sid,f"q{n}",f"a{n}")
            attempts = []
            error = {"error":{"message":"This model's maximum context length is 120 tokens."}}
            mode = "window"
            def backend(request):
                rows = json.loads(request.content)["messages"]
                attempts.append(rows)
                if mode == "other":
                    return httpx.Response(400,json={"error":{"message":"bad temperature"}})
                if len(rows)>6 or mode == "always":
                    return httpx.Response(400,json=error)
                return httpx.Response(200,json={"choices":[{"message":{"content":"ok"}}]})
            engine = FakeBackend()
            with TestClient(create_app(accounts,engine,transport=httpx.MockTransport(backend))) as c:
                route = "/api/sessions/"+sid+"/turns"
                once = {**headers,"Idempotency-Key":"window-test"}
                answer = c.post(route,headers=once,json={"content":"new"})
                self.assertEqual(answer.status_code,200)
                self.assertEqual(answer.json()["omitted_history_turns"],6)
                self.assertEqual(answer.json()["history_context"], {"total_turns":8, "included_turns":2})
                replay = c.post(route,headers=once,json={"content":"new"})
                self.assertEqual(replay.json(),answer.json())
                self.assertEqual([len(rows) for rows in attempts],[18,10,6])
                self.assertEqual([row["content"] for row in attempts[-1][1:]],["q6","a6","q7","a7","new"])
                self.assertTrue(all("north" in rows[0]["content"] for rows in attempts))
                self.assertEqual(len(store.history(sid)),18)
                self.assertEqual(engine.starts,["l1"])
                attempts.clear()
                raw = store.history(sid)
                response = c.post("/v1/chat/completions",headers=headers,json={"model":"l1","messages":raw})
                self.assertEqual(response.status_code,400)
                self.assertEqual(attempts,[raw])
                mode = "other"
                attempts.clear()
                self.assertEqual(c.post(route,headers=headers,json={"content":"new"}).status_code,400)
                self.assertEqual(len(attempts),1)
                mode = "always"
                attempts.clear()
                self.assertEqual(c.post(route,headers=headers,json={"content":"long"}).status_code,400)
                self.assertEqual(len(attempts[-1]),2)
                self.assertLessEqual(len(attempts),6)
                self.assertEqual(len(store.history(sid)),18)

    def test_first_turn_twentieth_boundary_and_receipt_survive_later_appends(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts = Accounts(Path(tmp))
            token = accounts.issue("owner")
            peer = accounts.issue("peer")
            store = accounts.workspace(accounts.lookup(token))
            calls = []
            def model(request):
                rows = json.loads(request.content)["messages"]
                calls.append(rows)
                self.assertTrue(all(set(row) == {"role","content"} for row in rows))
                return httpx.Response(200, json={"choices":[{"message":{"content":"正常回答"}}]})
            with TestClient(create_app(accounts,FakeBackend(),transport=httpx.MockTransport(model))) as api:
                api.headers["Authorization"] = "Bearer " + token
                for total in (0, 19, 20, 21, 52):
                    with self.subTest(total=total):
                        sid = store.create_session("l1")
                        for i in range(total):
                            store.append_turn(sid, f"问题{i}", f"回答{i}")
                        route = "/api/sessions/" + sid
                        expected = {"total_turns":total, "included_turns":min(total,20)}
                        request_key = {"Idempotency-Key":"fixed"}
                        payload = {"content":"查询"}
                        response = api.post(route+"/turns", headers=request_key, json=payload)
                        self.assertEqual(response.json()["history_context"], expected)
                        self.assertEqual(response.json()["omitted_history_turns"], 0)
                        self.assertEqual([r["content"] for r in calls[-1][1:-1:2]],
                                         [f"问题{i}" for i in range(max(total-20,0),total)])
                        store.append_turn(sid,"外部新增","已提交")
                        count = len(calls)
                        replay = api.post(route+"/turns", headers={**request_key,"Accept":"application/x-ndjson"}, json=payload)
                        done = json.loads(replay.content.splitlines()[-1])
                        self.assertEqual((done["type"], done["history_context"]), ("done", expected))
                        self.assertEqual(len(calls), count)
                        inherited = api.post(route+"/fork", json={"model":"l2"}).json()["id"]
                        for path in (route, "/api/sessions/"+inherited):
                            detail = api.get(path+"/history?limit=4").json()["messages"]
                            self.assertEqual(detail[1]["history_context"], expected)
                            self.assertTrue(all("history_context" not in r for r in [detail[0],*detail[2:]]))
                            exported = api.get(path+"/export?format=json").json()["messages"]
                            self.assertEqual(exported[-4:], detail)
                            self.assertEqual("带入历史" in api.get(path+"/export").text, total > 20)
                            self.assertEqual(api.get(path, headers={"Authorization":"Bearer "+peer}).status_code,404)
