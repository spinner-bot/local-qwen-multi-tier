import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, suppress
from pathlib import Path
from unittest.mock import patch

import httpx

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from local_qwen.store import ConversationStore
from local_qwen.turn_stream import NDJSON
from test_scheduler import FakeBackend
from test_turn_stream import Chunks, DONE, event


class WorkspaceContentionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        accounts = Accounts(Path(tmp.name))
        token = accounts.issue("甲")
        self.auth = {"Authorization":"Bearer " + token}
        self.peer = {"Authorization":"Bearer " + accounts.issue("乙")}
        self.store = accounts.workspace(accounts.lookup(token))
        self.calls = []
        def answer(request):
            body = json.loads(request.content)
            self.calls.append(body)
            if body["stream"]:
                return httpx.Response(200, stream=Chunks([event("answer", "stop"), DONE]))
            return httpx.Response(200, json={"choices":[{"message":{"content":"answer"}}]})
        app = create_app(accounts, FakeBackend(), transport=httpx.MockTransport(answer))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"))
        self.route = "/api/sessions/" + self.store.create_session("l1")

    async def test_contended_writes_return_retryable_failures_and_other_reads_finish(self):
        plain = self.route
        stream = "/api/sessions/" + self.store.create_session("l1")
        deletion = "/api/sessions/" + self.store.create_session("l1")
        reviewed = "/api/sessions/" + self.store.create_session("l1")
        headers = {**self.auth, "Idempotency-Key":"unique-key"}
        payload = {"content":"question"}
        def turns(path, stream=False):
            extra = {"Accept":NDJSON} if stream else {}
            return self.api.post(path + "/turns", headers={**headers, **extra}, json=payload)
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            jobs = [asyncio.create_task(call) for call in
                    (turns(plain), turns(stream, True), self.api.delete(deletion, headers=self.auth),
                     self.api.post(reviewed+"/delete", headers=self.auth, json={"title":"","latest_id":0}))]
            try:
                # Both models have returned their answer; saving is now subject to the held writer lock.
                for _ in range(100):
                    if len(self.calls) == 2:
                        break
                    await asyncio.sleep(.01)
                self.assertEqual(len(self.calls), 2)
                self.assertFalse(any(job.done() for job in jobs))
                responses = await asyncio.wait_for(asyncio.gather(self.api.get("/health"),
                    self.api.get("/api/sessions", headers=self.peer),
                    self.api.get(plain + "/history", headers=self.auth)), 2)
                self.assertTrue(all(r.status_code == 200 for r in responses))
                self.assertEqual(responses[1].json(), [])
                self.assertEqual(responses[2].json()["messages"], [])
                ordinary, streaming, removed, guarded = await asyncio.wait_for(asyncio.gather(*jobs), 9)
                for response in (ordinary, removed, guarded):
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.headers["Retry-After"], "1")
                    self.assertEqual(response.json()["code"], "database_busy")
                frames = [json.loads(line) for line in streaming.text.splitlines()]
                self.assertEqual([f["type"] for f in frames], ["delta", "error"])
                self.assertEqual(frames[-1]["code"], "database_busy")
            finally:
                db.rollback()
                await asyncio.gather(*jobs, return_exceptions=True)
        self.assertEqual((await turns(plain)).status_code, 200)
        self.assertEqual((await turns(plain)).status_code, 200)
        self.assertEqual(len(self.store.history(plain.rsplit("/",1)[1])), 2)
        self.assertEqual(len(self.store.history(stream.rsplit("/",1)[1])), 0)

    async def test_cancelled_commit_holds_session_until_worker_releases_and_replays_once(self):
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                sid = self.store.create_session("l1")
                route = "/api/sessions/" + sid
                entered, release, committed = threading.Event(), threading.Event(), threading.Event()
                original = ConversationStore.append_turn
                def delayed(store, *args, **kwargs):
                    entered.set()
                    if not release.wait(8):
                        raise TimeoutError("test release was not signaled")
                    original(store, *args, **kwargs)
                    committed.set()
                key = {**self.auth, "Idempotency-Key":"lost-receipt"}
                payload = {"content":"only once"}
                headers = {**key, "Accept":NDJSON} if streaming else key
                calls = len(self.calls)
                with patch.object(ConversationStore, "append_turn", delayed):
                    job = asyncio.create_task(self.api.post(route+"/turns", headers=headers, json=payload))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                        job.cancel()
                        with suppress(asyncio.CancelledError):
                            await asyncio.wait_for(job, 2)
                        self.assertEqual((await self.api.delete(route, headers=self.auth)).status_code, 409)
                        reviewed = await self.api.post(route+"/delete", headers=self.auth, json={"title":"","latest_id":0})
                        self.assertEqual(reviewed.status_code, 409)
                        self.assertEqual((await self.api.post(route+"/turns", headers=key, json=payload)).status_code, 409)
                        self.assertEqual(self.store.history(sid), [])
                    finally:
                        release.set()
                        await asyncio.gather(job, return_exceptions=True)
                    self.assertTrue(await asyncio.to_thread(committed.wait, 3))
                replay = await self.api.post(route+"/turns", headers=key, json=payload)
                self.assertEqual(replay.json()["content"], "answer")
                self.assertEqual(len(self.calls) - calls, 1)
                self.assertEqual(len(self.store.history(sid)), 2)
