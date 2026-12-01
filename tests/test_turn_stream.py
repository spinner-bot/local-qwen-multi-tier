import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import httpx
from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from local_qwen.turn_stream import NDJSON, stream_turn
from test_scheduler import FakeBackend


def event(content=None, finish=None):
    record = {"choices": [{"delta": {"content": content}, "finish_reason": finish}]}
    return ("data: " + json.dumps(record, ensure_ascii=False) + "\r\n\r\n").encode()


DONE = b"data: [DONE]\n\n"


class Chunks(httpx.AsyncByteStream):
    def __init__(self, pieces):
        self.pieces = pieces

    async def __aiter__(self):
        for piece in self.pieces:
            if isinstance(piece, Exception):
                raise piece
            yield piece


class StreamEvents(unittest.IsolatedAsyncioTestCase):
    async def read(self, pieces, save):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda _: httpx.Response(200, stream=Chunks(pieces)))) as client:
            async with client.stream("GET", "http://backend/") as response:
                return [json.loads(row) async for row in stream_turn(response, save, 2)]

    async def test_byte_splits_unicode_comments_usage_and_finish_reasons(self):
        answer = "多行\n中文\u2028分隔\u0085。"
        for finish in ("stop", "length"):
            with self.subTest(finish=finish):
                wire = (b": heartbeat\r\r" + event() + event(answer) + event(finish=finish)
                        + b'data: {"choices":[],\rdata: "usage":{}}\r\r' + DONE)
                save = Mock()
                frames = await self.read([bytes([byte]) for byte in wire], save)
                self.assertEqual(frames, [{"type": "delta", "text": answer},
                                          {"type": "done", "omitted_history_turns": 2}])
                save.assert_called_once_with(answer)

    async def test_truncated_empty_invalid_or_failed_upstream_never_commits(self):
        for tail in ([DONE], [event(finish="stop")], [event(finish="content_filter"), DONE],
                     [b"data: invalid\n\n"], [b'data: {"error":"broken"}\n\n'],
                     [event(["wrong"])], [httpx.ReadError("disconnected")]):
            with self.subTest(tail=tail):
                save = Mock()
                frames = await self.read([event("partial"), *tail], save)
                self.assertEqual([f["type"] for f in frames], ["delta", "error"])
                save.assert_not_called()
        save = Mock()
        frames = await self.read([event(finish="stop"), DONE], save)
        self.assertEqual([f["type"] for f in frames], ["error"])
        save.assert_not_called()

    async def test_commit_failure_sends_error_instead_of_acknowledgment(self):
        with self.assertLogs("local_qwen.turn_stream", level="ERROR"):
            frames = await self.read([event("text", "stop"), DONE],
                                     Mock(side_effect=sqlite3.OperationalError("test")))
        self.assertEqual([f["type"] for f in frames], ["delta", "error"])


class StreamSessions(unittest.TestCase):
    def test_recovery_idempotency_context_and_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts = Accounts(Path(tmp))
            token = accounts.issue("alice")
            auth = {"Authorization": "Bearer " + token}
            bob = {"Authorization": "Bearer " + accounts.issue("bob")}
            store = accounts.workspace(accounts.lookup(token))
            sid = store.create_session("l1", "")
            store.append_turn(sid, "older", "saved")
            route = "/api/sessions/" + sid + "/turns"
            calls = []
            mode = "broken"

            def backend(req):
                body = json.loads(req.content)
                calls.append(body)
                if mode == "refuse":
                    return httpx.Response(503)
                if mode == "window" and len(body["messages"]) > 2:
                    return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})
                if body["stream"]:
                    pieces = [event("草稿")] if mode == "broken" else [event("完成", "stop"), DONE]
                    return httpx.Response(200, stream=Chunks(pieces))
                return httpx.Response(200, json={"choices": [{"message": {"content": "完整"}}]})

            def frames(response):
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-type"], NDJSON)
                return [json.loads(line) for line in response.content.splitlines()]

            with TestClient(create_app(accounts, FakeBackend(), transport=httpx.MockTransport(backend))) as c:
                payload = {"content": "问题"}
                key = {**auth, "Idempotency-Key": "retry-key"}
                live = {**key, "Accept": NDJSON}
                self.assertEqual(c.post(route, headers={**bob, "Accept": NDJSON}, json=payload).status_code, 404)
                self.assertEqual(calls, [])
                self.assertEqual(frames(c.post(route, headers=live, json=payload))[-1]["type"], "error")
                self.assertEqual(len(store.history(sid)), 2)
                self.assertIsNone(store.receipt(sid, "retry-key"))
                self.assertEqual(c.get("/api/status", headers=auth).json()["active"], 0)
                mode = "refuse"
                self.assertEqual(c.post(route, headers=live, json=payload).status_code, 503)
                mode = "window"
                result = frames(c.post(route, headers=live, json=payload))
                self.assertEqual(result, [{"type": "delta", "text": "完成"},
                                          {"type": "done", "omitted_history_turns": 1}])
                self.assertTrue(all(call["stream"] for call in calls))
                self.assertEqual([len(call["messages"]) for call in calls], [4, 4, 4, 2])
                self.assertEqual(c.post(route, headers=key, json=payload).json(),
                                 {"role": "assistant", "content": "完成", "omitted_history_turns": 1})
                self.assertEqual(frames(c.post(route, headers=live, json=payload)), result)
                self.assertEqual(c.post(route, headers=live, json={"content": "different"}).status_code, 409)
                self.assertEqual(len(calls), 4)
                mode = "ok"
                key["Idempotency-Key"] = "json-first"
                self.assertEqual(c.post(route, headers=key, json=payload).json()["content"], "完整")
                replay = frames(c.post(route, headers={**key, "Accept": NDJSON}, json=payload))
                self.assertEqual(replay[0]["text"], "完整")
                self.assertEqual(len(calls), 5)
                self.assertEqual(len(store.history(sid)), 6)
