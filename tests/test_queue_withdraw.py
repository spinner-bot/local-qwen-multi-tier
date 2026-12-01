import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import httpx

from local_qwen.accounts import Accounts
from local_qwen.config import get_tier
from local_qwen.gateway import create_app
from local_qwen.scheduler import AlreadyAdmitted, QueueWithdrawn, Scheduler
from test_scheduler import FakeBackend


class WithdrawScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def test_withdraw_head_middle_and_duplicate_while_preserving_fifo(self):
        backend = FakeBackend()
        scheduler = Scheduler(backend, per_user=6)
        tier = get_tier("l2")
        admissions = []
        async def ask(owner, key):
            async with scheduler.lease(owner, tier, request_id=key):
                admissions.append(key)
        async with scheduler.lease("holder", get_tier("l1"), request_id="live"):
            tasks = [asyncio.create_task(ask(owner,key)) for owner,key in
                     [("alice","a"),("bob","b"),("alice","c"),("bob","d")]]
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            with self.assertRaises(AlreadyAdmitted):
                await scheduler.withdraw("holder", "live")
            self.assertFalse(await scheduler.withdraw("alice", "b"))
            replies = await asyncio.gather(scheduler.withdraw("alice","a"), scheduler.withdraw("alice","a"),
                                          scheduler.withdraw("alice","c"))
            self.assertEqual(replies, [True, True, True])
            self.assertEqual([(r["id"],r["queue_position"]) for r in scheduler.status("bob")["requests"]],
                             [("b",1),("d",2)])
            self.assertEqual(scheduler.counts["alice"], 0)
            self.assertFalse(await scheduler.withdraw("alice","a"))
            self.assertEqual(backend.starts, ["l1"])
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual([type(v) for v in outcomes], [QueueWithdrawn, type(None), QueueWithdrawn, type(None)])
        self.assertEqual(admissions, ["b","d"])
        self.assertEqual(backend.starts, ["l1","l2"])
        self.assertFalse(scheduler.requests)

    async def test_loading_and_running_own_the_admission_before_cancellation(self):
        backend = FakeBackend()
        scheduler = Scheduler(backend)
        started, loaded, running, finish = (asyncio.Event() for _ in range(4))
        async def slow(tier):
            started.set()
            await loaded.wait()
            backend.alive = True
        backend.start = slow
        async def ask():
            async with scheduler.lease("first", get_tier("l1"), request_id="known"):
                running.set()
                await finish.wait()
        job = asyncio.create_task(ask())
        try:
            await asyncio.wait_for(started.wait(), 1)
            with self.assertRaisesRegex(AlreadyAdmitted, "loading"):
                await scheduler.withdraw("first", "known")
            self.assertFalse(await scheduler.withdraw("second", "known"))
            loaded.set()
            await asyncio.wait_for(running.wait(), 1)
            with self.assertRaisesRegex(AlreadyAdmitted, "running"):
                await scheduler.withdraw("first", "known")
        finally:
            loaded.set()
            finish.set()
            await job
        self.assertFalse(await scheduler.withdraw("first", "known"))


class WithdrawGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_api_families_original_receipts_isolation_and_quota_reuse(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        accounts = Accounts(Path(tmp.name))
        a, b = [{"Authorization":"Bearer "+accounts.issue(name)} for name in ("owner","peer")]
        accounts.configure("owner",limit=1)
        entered, finish = asyncio.Event(), asyncio.Event()
        calls = []
        async def answer(request):
            body = json.loads(request.content)
            calls.append(body["model"])
            if body["model"] == "l1":
                entered.set()
                await finish.wait()
            return httpx.Response(200,json={"choices":[{"message":{"content":"ok"}}]})
        engine = FakeBackend()
        app = create_app(accounts,engine,transport=httpx.MockTransport(answer))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        api = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                            base_url="http://gateway"))
        sid = (await api.post("/api/sessions",headers=a,json={"model":"l2"})).json()["id"]
        stateful = f"/api/sessions/{sid}/turns"
        compat = "/v1/chat/completions"
        payload = {"model":"l2","messages":[{"role":"user","content":"私有问题"}]}
        hold = asyncio.create_task(api.post(compat,headers=b,json={**payload,"model":"l1"}))
        try:
            await asyncio.wait_for(entered.wait(),2)
            for route in (compat,stateful):
                for stream in (False, True):
                    headers = {**a, "Idempotency-Key":"safe-retry"}
                    if route == stateful and stream:
                        headers["Accept"] = "application/x-ndjson"
                    body = {**payload,"stream":stream} if route == compat else {"content":"私有问题"}
                    job = asyncio.create_task(api.post(route,headers=headers,json=body))
                    for _ in range(100):
                        rows = (await api.get("/api/status",headers=a)).json()["requests"]
                        if rows:
                            break
                        await asyncio.sleep(.005)
                    row, = rows
                    self.assertEqual(row["state"], "queued")
                    endpoint = "/api/queue/"+row["id"]
                    stranger = await api.delete(endpoint,headers=b)
                    self.assertEqual((stranger.status_code,stranger.json()),
                                     (404,(await api.delete("/api/queue/missing",headers=b)).json()))
                    self.assertEqual((await api.delete(endpoint)).status_code, 401)
                    accounts.configure("owner",models="none")
                    ack = await api.delete(endpoint,headers=a)
                    self.assertEqual(ack.json(), {"id":row["id"],"state":"withdrawn"})
                    self.assertEqual(ack.headers["Cache-Control"],"private, no-store")
                    original = await asyncio.wait_for(job, 2)
                    self.assertEqual((original.status_code, original.json()["code"]), (409,"request_withdrawn"))
                    if route == compat:
                        self.assertEqual(original.headers["X-Request-ID"],row["id"])
                    self.assertEqual((await api.get("/api/status",headers=a)).json()["requests"], [])
                    self.assertEqual((await api.delete(endpoint,headers=a)).status_code,404)
                    accounts.configure("owner",models="all")
            self.assertEqual(calls, ["l1"])
            self.assertEqual(engine.starts, ["l1"])
            self.assertEqual((await api.get("/api/sessions/"+sid,headers=a)).json()["messages"], [])
        finally:
            finish.set()
            await hold
        for _ in range(2):
            response = await api.post(stateful,headers={**a,"Idempotency-Key":"safe-retry"},json={"content":"私有问题"})
            self.assertEqual(response.json()["content"],"ok")
        self.assertEqual(engine.starts,["l1","l2"])
        self.assertEqual(calls,["l1","l2"])
        self.assertEqual(len((await api.get("/api/sessions/"+sid,headers=a)).json()["messages"]),2)
