import asyncio
import tempfile
import threading
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.backend import Unavailable
from local_qwen.config import get_tier
from local_qwen.gateway import create_app
from local_qwen.scheduler import Scheduler
from test_scheduler import FakeBackend


class QueueProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_positions_include_other_users_but_records_are_private(self):
        scheduler = Scheduler(FakeBackend())
        admitted = []
        tasks = []

        async def ask(user, request_id):
            async with scheduler.lease(user, get_tier("l2"), request_id=request_id):
                admitted.append(request_id)

        async with scheduler.lease("owner", get_tier("l1")):
            for user, key in [("other", "first"), ("owner", "second"), ("owner", "third")]:
                tasks.append(asyncio.create_task(ask(user, key)))
            await asyncio.sleep(0)
            status = scheduler.status("owner")
            self.assertEqual((status["active"], status["waiting"]), (1, 3))
            self.assertEqual([r["state"] for r in status["requests"]], ["running","queued","queued"])
            self.assertEqual([r["queue_position"] for r in status["requests"]], [None, 2, 3])
            self.assertEqual(scheduler.status("other")["requests"][0]["id"], "first")
            self.assertEqual(scheduler.status("unrelated")["requests"], [])
            tasks[0].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await tasks[0]
            self.assertEqual([r["queue_position"] for r in scheduler.status("owner")["requests"]], [None, 1, 2])
        await asyncio.gather(*tasks[1:])
        self.assertEqual(admitted, ["second", "third"])
        self.assertEqual(scheduler.status("owner")["requests"], [])

    async def test_failed_and_cancelled_cold_start_leave_no_live_entry(self):
        started = asyncio.Event()
        proceed = asyncio.Event()
        backend = FakeBackend()

        async def fail(tier):
            started.set()
            await proceed.wait()
            raise Unavailable("test")
        backend.start = fail
        scheduler = Scheduler(backend, per_user=1)

        async def ask():
            async with scheduler.lease("owner", get_tier("l1"), session_id="mine"):
                self.fail("unexpected admission")

        for cancel in (True, False):
            started.clear()
            task = asyncio.create_task(ask())
            await asyncio.wait_for(started.wait(), 2)
            s = scheduler.status("owner")
            self.assertEqual((s["active"], s["waiting"], s["loading"]), (0, 1, "l1"))
            row, = s["requests"]
            self.assertEqual((row["state"], row["queue_position"], row["session_id"]), ("loading", None, "mine"))
            if cancel:
                task.cancel()
            else:
                proceed.set()
            with self.assertRaises(asyncio.CancelledError if cancel else Unavailable):
                await task
            self.assertEqual(scheduler.status("owner")["requests"], [])
            self.assertIsNone(scheduler.status()["loading"])
            self.assertEqual(scheduler.status()["waiting"], 0)


class GatewayProgressTests(unittest.TestCase):
    def test_two_terminals_share_status_and_response_id_matches_live_record(self):
        entered, finish = threading.Event(), threading.Event()

        async def upstream(_):
            entered.set()
            while not finish.is_set():
                await asyncio.sleep(.005)
            return httpx.Response(200, json={"choices":[{"message":{"content":"ok"}}]})

        with tempfile.TemporaryDirectory() as tmp:
            accounts = Accounts(Path(tmp))
            auth = {"Authorization":"Bearer " + accounts.issue("甲")}
            other = {"Authorization":"Bearer " + accounts.issue("乙")}
            with TestClient(create_app(accounts, FakeBackend(), transport=httpx.MockTransport(upstream))) as c:
                sid = c.post("/api/sessions", headers=auth, json={"model":"l1"}).json()["id"]
                for path, body, session in [
                    ("/v1/chat/completions", {"model":"l1","messages":[{"role":"user","content":"秘密正文"}]}, None),
                    ("/api/sessions/"+sid+"/turns", {"content":"秘密正文"}, sid)]:
                    entered.clear()
                    finish.clear()
                    result = []
                    worker = threading.Thread(target=lambda: result.append(c.post(path, headers=auth, json=body)))
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(3))
                        self.assertEqual(c.get("/api/status").status_code, 401)
                        report = c.get("/api/status", headers=auth)
                        self.assertEqual(report.headers["Cache-Control"], "private, no-store")
                        self.assertNotIn("秘密正文", report.text)
                        row, = report.json()["requests"]
                        self.assertEqual((row["state"], row["model"], row["session_id"]), ("running","l1",session))
                        self.assertIsNone(row["queue_position"])
                        self.assertGreaterEqual(row["elapsed_seconds"], 0)
                        self.assertEqual(c.get("/api/status", headers=other).json()["requests"], [])
                    finally:
                        finish.set()
                        worker.join(5)
                    response, = result
                    self.assertEqual(response.status_code, 200)
                    if session is None:
                        self.assertEqual(response.headers["X-Request-ID"], row["id"])
                    self.assertEqual(c.get("/api/status", headers=auth).json()["requests"], [])
