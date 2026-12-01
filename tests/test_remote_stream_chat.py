"""Remote chat over actual TCP and an interactive pseudo-terminal."""
import asyncio
import io
import json
import os
import pty
import re
import runpy
import select
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import Mock

import httpx
import uvicorn

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


CLI = REPO_ROOT / "scripts/qwen-remote"


class Framing(unittest.TestCase):
    def test_optional_history_label_tolerates_older_or_partial_metadata(self):
        label = runpy.run_path(str(CLI))["history_label"]
        for context in (None, {}, True, {"included_turns":True,"total_turns":4},
                        {"included_turns":-1,"total_turns":9}, {"included_turns":3,"total_turns":3}):
            self.assertEqual(label({"history_context":context}), "")
        self.assertEqual(label({"history_context":{"included_turns":0,"total_turns":4}}), "带入历史 0/4 轮")

    def test_incomplete_invalid_and_error_events_never_emit_complete_json(self):
        consume = runpy.run_path(str(CLI))["stream_turn"]
        prefix = b'{"type":"delta","text":"draft"}\n'
        for tail in (b"", b'{"type":"done","omitted_history_turns":0}', b'{"type":"done"}\n',
                     b'{"type":"done","omitted_history_turns":true}\n', b'{"type":"delta","text":2}\n',
                     b'["done"]\n', b'bad-json\n', b'{"type":"error","detail":"db failure"}\n',
                     b'{"type":"delta","text":"\xff"}\n'):
            with self.subTest(tail=tail):
                response = io.BytesIO(prefix + tail)
                response.headers = Message()
                response.headers["Content-Type"] = "application/x-ndjson"
                api = Mock()
                api.open.return_value = response
                out = io.StringIO()
                with redirect_stdout(out), self.assertRaises(ValueError):
                    consume(api, "/test", "question", "key", display=False)
                self.assertEqual(out.getvalue(), "")
                self.assertTrue(response.closed)


class PendingAnswer(httpx.AsyncByteStream):
    def __init__(self, release, closed, first_sent):
        self.first_sent = first_sent
        self.release = release
        self.closed = closed

    async def __aiter__(self):
        def event(text, reason):
            obj = {"choices":[{"delta":{"content":text}, "finish_reason":reason}]}
            return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode()
        yield event("开头", None)
        self.first_sent.set()
        while not self.release.is_set():
            await asyncio.sleep(.01)
        yield event("结尾", "stop")
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.closed.set()


class RemoteStreamChat(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        accounts = Accounts(Path(tmp.name))
        token = accounts.issue("终端")
        self.store = accounts.workspace(accounts.lookup(token))
        self.sid = self.store.create_session("l1")
        self.env = {**os.environ, "QWEN_MANAGER_TOKEN":token}
        self.release, self.closed = threading.Event(), threading.Event()
        self.first_sent = threading.Event()
        self.drop_ack = False
        self.calls = []
        def reply(request):
            data = json.loads(request.content)
            self.calls.append(data["stream"])
            if data["stream"]:
                return httpx.Response(200, stream=PendingAnswer(self.release, self.closed, self.first_sent))
            return httpx.Response(200, json={"choices":[{"message":{"content":"整段"}}]})
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        self.cli = [CLI, "--url", url]
        self.api = httpx.Client(base_url=url, headers={"Authorization":"Bearer "+token}, trust_env=False)
        self.addCleanup(self.api.close)
        app = create_app(accounts, FakeBackend(), transport=httpx.MockTransport(reply))
        async def wire(scope, receive, send):
            async def forward(message):
                if self.drop_ack and message["type"] == "http.response.body" and b'"type": "done"' in message.get("body", b""):
                    message = {**message, "body": b""}
                await send(message)
            await app(scope, receive, forward)
        server = uvicorn.Server(uvicorn.Config(wire, log_level="error", access_log=False))
        worker = threading.Thread(target=server.run, kwargs={"sockets":[listener]}, daemon=True)
        worker.start()
        def shutdown():
            self.release.set()
            server.should_exit = True
            worker.join(8)
            self.assertFalse(worker.is_alive())
        self.addCleanup(shutdown)
        for _ in range(150):
            if server.started:
                break
            time.sleep(.02)
        self.assertTrue(server.started)

    def start(self, args, **kwargs):
        proc = subprocess.Popen([*self.cli, *args], env=self.env, stderr=subprocess.PIPE, **kwargs)
        def stop():
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)
            for stream in (proc.stdout, proc.stderr, proc.stdin):
                if stream:
                    stream.close()
        self.addCleanup(stop)
        return proc

    @staticmethod
    def read_until(fd, marker):
        data = b""
        end = time.monotonic() + 5
        while marker not in data:
            timeout = end - time.monotonic()
            if timeout <= 0 or not select.select([fd], [], [], timeout)[0]:
                raise AssertionError(f"未及时看到正文 {data!r}")
            piece = os.read(fd, 4096)
            if not piece:
                raise AssertionError(f"正文未完成 {data!r}")
            data += piece
        return data

    def test_cancel_mid_answer_then_replay_the_committed_retry(self):
        args = ["chat", "--session", self.sid, "--prompt", "原题"]
        proc = self.start([*args, "--stream"], stdout=subprocess.PIPE)
        prefix = self.read_until(proc.stdout.fileno(), "开头".encode())
        self.assertEqual(self.store.history(self.sid), [])
        self.assertEqual(self.api.get("/api/status").json()["active"], 1)
        proc.send_signal(signal.SIGINT)
        remaining, error = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 130)
        self.assertEqual((prefix + remaining).decode(), "开头\n")
        self.assertIn("--session " + self.sid, error.decode())
        key = re.search(r"--request-key ([0-9a-f]{32})", error.decode()).group(1)
        self.assertTrue(self.closed.wait(3))
        for _ in range(100):
            status = self.api.get("/api/status").json()
            if not status["active"] and not status["waiting"]:
                break
            time.sleep(.02)
        else:
            self.fail("取消后在途请求未释放")
        self.assertEqual(self.store.history(self.sid), [])
        self.release.set()
        retry = [*args, "--request-key", key]
        for flags in (["--stream"], ["--no-stream"]):
            result = subprocess.run([*self.cli, "--json", *retry, *flags], env=self.env, capture_output=True,
                                    text=True, check=True, timeout=5)
            reply = json.loads(result.stdout)
            self.assertEqual(reply["content"], "开头结尾")
            self.assertEqual((reply["session"], reply["request_key"]), (self.sid, key))
        self.assertEqual(self.calls, [True, True])
        self.assertEqual([row["content"] for row in self.store.history(self.sid)], ["原题","开头结尾"])

    def test_lost_commit_ack_emits_no_json_and_reuses_saved_answer(self):
        args = ["chat", "--stream", "--session", self.sid, "--prompt", "确认", "--max-tokens", "2048"]
        self.drop_ack = True
        proc = self.start(["--json", *args], stdout=subprocess.PIPE)
        self.assertTrue(self.first_sent.wait(4))
        self.assertFalse(select.select([proc.stdout], [], [], .1)[0])
        self.release.set()
        output, error = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(output, b"")
        self.assertIn("未收到本轮提交回执", error.decode())
        self.assertIn("--max-tokens 2048", error.decode())
        key = re.search(r"--request-key ([0-9a-f]{32})", error.decode()).group(1)
        self.assertEqual(len(self.store.history(self.sid)), 2)
        self.drop_ack = False
        retry = subprocess.run([*self.cli, "--json", *args, "--request-key", key], env=self.env,
                               capture_output=True, text=True, check=True, timeout=5)
        self.assertEqual(json.loads(retry.stdout)["content"], "开头结尾")
        self.assertEqual(self.calls, [True])
        self.assertEqual(len(self.store.history(self.sid)), 2)

    def test_invalid_budget_is_rejected_before_creating_a_session(self):
        before = self.api.get("/api/sessions").json()
        for value in ("0", "8193", "1.5", "none"):
            result = subprocess.run([*self.cli, "chat", "--prompt", "不要建会话", "--max-tokens", value],
                                    env=self.env, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 2)
            self.assertIn("--max-tokens", result.stderr)
            self.assertEqual(result.stdout, "")
        self.assertEqual(self.api.get("/api/sessions").json(), before)
        self.assertEqual(self.calls, [])

    def test_interactive_tty_streams_by_default_and_prints_answer_once(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        proc = self.start(["chat", "--session", self.sid], stdin=slave, stdout=slave)
        os.write(master, "开始\n".encode())
        prefix = self.read_until(master, "开头".encode())
        self.assertEqual(self.store.history(self.sid), [])
        self.release.set()
        rest = self.read_until(master, "你> ".encode())
        self.assertEqual((prefix + rest).count("开头结尾".encode()), 1)
        os.write(master, b"/exit\n")
        self.assertEqual(proc.wait(5), 0)
        self.assertEqual(self.calls, [True])
        plain = subprocess.run([*self.cli, "chat", "--session", self.sid, "--prompt", "单次"],
                               env=self.env, capture_output=True, text=True, check=True, timeout=5)
        self.assertEqual(plain.stdout, "整段\n")
        self.assertEqual(self.calls, [True, False])
