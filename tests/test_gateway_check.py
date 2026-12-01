"""Standalone diagnostics over a real gateway socket, plus malformed response checks."""
import asyncio
import io
from contextlib import redirect_stderr, redirect_stdout
import json
import os
import runpy
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import uvicorn

from local_qwen.accounts import Accounts
from local_qwen.backend import NoAvailableGPUs, Unavailable
from local_qwen.config import REPO_ROOT, load_tiers
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


CLI = REPO_ROOT / "scripts/qwen-remote"
REMOTE = runpy.run_path(str(CLI))


def event(model, delta, finish=None):
    data = {"model":model, "choices":[{"index":0, "delta":delta, "finish_reason":finish}]}
    return "data: " + json.dumps(data, ensure_ascii=False) + "\r\n\r\n"


class DelayedEnding(httpx.AsyncByteStream):
    def __init__(self, first, rest):
        self.first = first
        self.rest = rest

    async def __aiter__(self):
        yield self.first.encode()
        await asyncio.sleep(.2)
        yield self.rest.encode()


class Response(io.BytesIO):
    status = 200

    def __init__(self, data, media_type, request_id="test-request"):
        super().__init__(data)
        self.headers = Message()
        self.headers["Content-Type"] = media_type
        if request_id:
            self.headers["X-Request-ID"] = request_id


class GatewayCheckCases(unittest.TestCase):
    def test_incomplete_stream_never_passes_even_with_expected_text(self):
        delta = event("l1", {"content":"琥珀"})
        stop = event("l1", {}, "stop")
        done = "data: [DONE]\n\n"
        for body in (delta, delta + done, delta + stop, delta + stop + "data: [DONE]\n",
                     delta + event("l1", {}, "length") + done,
                     event("l2", {"content":"琥珀"}, "stop") + done,
                     delta + stop + event("l1", {"content":"!"}) + done,
                     'data: {"error":"busy"}\n\n' + done,
                     "data: not json\n\n" + done):
            with self.subTest(body=body):
                client = Mock()
                client.open.return_value = Response(body.encode(), "text/event-stream")
                result = REMOTE["check_case"](client, "l1", True)
                self.assertEqual(result["status"], "failed")
                self.assertTrue(result["detail"])

    def test_multiline_cr_events_and_post_finish_usage(self):
        stream = (": heartbeat\r\rdata: {\"model\":\"l1\",\r"
                  "data: \"choices\":[{\"delta\":{\"content\":\"琥珀\"},\"finish_reason\":\"stop\"}]}\r\r"
                  "data: {\"model\":\"l1\",\"choices\":[],\"usage\":{}}\r\rdata: [DONE]\r\r")
        client = Mock()
        client.open.return_value = Response(stream.encode(), "text/event-stream")
        check = REMOTE["check_case"](client, "l1", True)
        self.assertEqual(check["status"], "passed")
        self.assertLessEqual(check["first_content_ms"], check["elapsed_ms"])

    def test_rejects_wrong_model_body_or_unattributed_success(self):
        good = {"model":"l1", "choices":[{"message":{"content":"2"}, "finish_reason":"stop"}]}
        for model, answer, reason, media, request_id in [
            ("l2","2","stop","application/json","x"), ("l1","不是2","stop","application/json","x"),
            ("l1","2","length","application/json","x"), ("l1","2","stop","text/html","x"),
            ("l1","2","stop","application/json",None)
        ]:
            good["model"] = model
            good["choices"][0].update(message={"content":answer}, finish_reason=reason)
            client = Mock()
            client.open.return_value = Response(json.dumps(good).encode(), media, request_id)
            with self.subTest(model=model, answer=answer, reason=reason, media=media, request_id=request_id):
                self.assertEqual(REMOTE["check_case"](client, "l1", False)["status"], "failed")

    def test_interrupt_preserves_completed_rows_and_partial_case(self):
        api = Mock()
        models = [{"id":n, "checkpoint":n, "weights":"ready", "required_gpus":1} for n in ("l1","l2","l3")]
        api.call.return_value = {"sampled_at":None, "data":models}
        first = {"status":"passed", "case":"json_arithmetic", "http_status":200}
        second = {"status":"passed", "case":"stream_context", "http_status":200}
        output = io.StringIO()
        batch = REMOTE["check_models"]
        with patch.dict(batch.__globals__, {"check_case":Mock(side_effect=[first, second, first, KeyboardInterrupt()])}):
            with redirect_stdout(output), redirect_stderr(io.StringIO()):
                code = batch(SimpleNamespace(tiers=[], all_models=True, json=True), api)
        report = json.loads(output.getvalue())
        self.assertEqual(code, 130)
        self.assertEqual([r["status"] for r in report["results"]], ["passed","interrupted"])
        self.assertEqual(report["results"][1]["checks"], [first])
        self.assertEqual(report["unstarted"], ["l3"])

    def test_only_documented_capacity_codes_defer(self):
        for status, code, expected in [(503,"insufficient_gpus","deferred"), (429,"queue_full","deferred"),
                                       (503,"backend_unavailable","failed"), (503,None,"failed"),
                                       (502,"insufficient_gpus","failed"), (403,None,"failed")]:
            client = Mock()
            client.open.side_effect = REMOTE["GatewayError"](status, code, "测试")
            with self.subTest(status=status, code=code):
                self.assertEqual(REMOTE["check_case"](client, "l1", False)["status"], expected)


class GatewayCheckSocket(unittest.TestCase):
    def test_batch_success_mixed_failure_and_access(self):
        tiers = list(load_tiers())
        fail = False
        class Engine(FakeBackend):
            async def start(self, tier):
                if fail and tier.name == "l4":
                    raise NoAvailableGPUs("卡组已占用")
                if fail and tier.name == "l5":
                    raise Unavailable("模型启动失败")
                await super().start(tier)

        calls = []
        def reply(request):
            body = json.loads(request.content)
            name = body["model"]
            calls.append((name, body["stream"]))
            if body["stream"]:
                self.assertEqual([m["role"] for m in body["messages"]], ["user", "assistant", "user"])
                reply_text = "错误" if fail and name == "l2" else "琥珀"
                first = event(name, {"content":reply_text[0]})
                end = event(name, {"content":reply_text[1:]}, "stop") + "data: [DONE]\n\n"
                headers = {"Content-Type":"text/event-stream"}
                if name == "l1":
                    return httpx.Response(200, stream=DelayedEnding(first, end), headers=headers)
                return httpx.Response(200, text=first + end, headers=headers)
            return httpx.Response(200, json={"model":name, "choices":[{"message":{"content":"2"}, "finish_reason":"stop"}]})

        with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
            accounts = Accounts(Path(tmp))
            token = accounts.issue("probe")
            app = create_app(accounts, Engine(), transport=httpx.MockTransport(reply))
            sock.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
            env = {**os.environ, "QWEN_MANAGER_TOKEN":token}
            def check(*args):
                return subprocess.run([CLI, "--url", url, "--json", "check", *args], env=env,
                                      capture_output=True, text=True, timeout=15)
            with patch("local_qwen.model_catalogue.inspect_groups", return_value=[(0,0)]), patch(
                    "local_qwen.model_catalogue.weight_states", return_value={name:"ready" for name in tiers}):
                worker = threading.Thread(target=server.run, kwargs={"sockets":[sock]}, daemon=True)
                worker.start()
                try:
                    for _ in range(200):
                        if server.started:
                            break
                        time.sleep(.02)
                    all_rows = check("--all")
                    self.assertEqual(all_rows.returncode, 0, all_rows.stderr)
                    report = json.loads(all_rows.stdout)
                    self.assertEqual(report["counts"], {"passed":6, "failed":0, "deferred":0})
                    self.assertEqual([r["id"] for r in report["results"]], tiers)
                    self.assertEqual(calls, [(m, stream) for m in tiers for stream in (False, True)])
                    receipts = [c["request_id"] for r in report["results"] for c in r["checks"]]
                    self.assertEqual(len(set(receipts)), 12)
                    stream = report["results"][0]["checks"][1]
                    self.assertGreater(stream["elapsed_ms"] - stream["first_content_ms"], 100)
                    self.assertNotIn(token, all_rows.stdout + all_rows.stderr)
                    fail = True
                    partial = check("L4", "l1", "l2", "l5", "l4")
                    self.assertEqual(partial.returncode, 1)
                    rows = json.loads(partial.stdout)["results"]
                    self.assertEqual([r["status"] for r in rows], ["deferred","passed","failed","failed"])
                    self.assertEqual(len(rows[0]["checks"]), 1)
                    self.assertTrue(all(c["request_id"] for r in rows for c in r["checks"]))
                    self.assertEqual([c["status"] for c in rows[2]["checks"]], ["passed","failed"])
                    self.assertEqual(rows[3]["checks"][0]["http_status"], 503)
                    self.assertEqual(check("l4").returncode, 3)
                    before = list(calls)
                    accounts.configure("probe", models="l1")
                    for args in (("l1","l2"), (), ("--all","l1")):
                        self.assertEqual(check(*args).returncode, 1)
                    accounts.configure("probe", models="none")
                    self.assertNotEqual(check("--all").returncode, 0)
                    accounts.revoke("probe")
                    self.assertIn("401", check("--all").stderr)
                    self.assertEqual(calls, before)
                finally:
                    server.should_exit = True
                    worker.join(10)
                    self.assertFalse(worker.is_alive())
