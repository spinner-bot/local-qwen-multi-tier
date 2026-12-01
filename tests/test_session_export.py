"""Cross-account transcript boundaries, SQLite snapshots, and complete-file delivery."""
import asyncio
import io
import json
import os
import runpy
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.accounts = Accounts(Path(tmp.name))
        alice, bob = [self.accounts.issue(n) for n in ("甲", "乙")]
        self.a, self.b = [{"Authorization":"Bearer "+t} for t in (alice, bob)]
        self.store = self.accounts.workspace(self.accounts.lookup(alice))
        self.sid = self.store.create_session("l3q", "实验")
        self.route = "/api/sessions/" + self.sid + "/export"
        self.engine = FakeBackend()
        self.app = create_app(self.accounts, self.engine)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_formats_unicode_long_history_and_account_scope(self):
        self.assertEqual(self.client.get(self.route).status_code, 401)
        self.assertEqual(self.client.get(self.route, headers=self.b).status_code, 404)
        empty = self.client.get(self.route+"?format=json", headers=self.a).json()
        self.assertEqual(empty, {"schema_version":1, "session":self.store.session(self.sid), "messages":[]})
        self.store.remember("标记", "private-memory-value", project="实验")
        other = self.store.create_session("l3q", "实验")
        self.store.append_turn(other, "other-session", "private-answer")
        expected = []
        for i in range(210):
            question, answer = f'第 {i} 题\n"双引号"\t', ("答\\案\r\n<标签>🙂" * 43) + str(i)
            self.store.append_turn(self.sid, question, answer, request_key=f"receipt-{i}")
            expected.extend([question, answer])
        self.accounts.configure("甲", models="none")
        response = self.client.get(self.route+"?format=json", headers=self.a)
        self.assertEqual(response.headers["Content-Disposition"], f'attachment; filename="qwen-{self.sid}.json"')
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(int(response.headers["Content-Length"]), len(response.content))
        rows = response.json()["messages"]
        self.assertEqual([row["content"] for row in rows], expected)
        self.assertEqual([row["id"] for row in rows], sorted({row["id"] for row in rows}))
        self.assertEqual(set(rows[0]), {"id","created_at","role","content"})
        plain = self.client.get(self.route, headers=self.a)
        self.assertEqual(plain.headers["content-type"], "text/plain; charset=utf-8")
        self.assertIn(expected[-1].encode(), plain.content)
        self.assertIn("项目  实验".encode(), plain.content)
        for value in ("private-memory-value", "private-answer", "receipt-0"):
            self.assertNotIn(value, plain.text + response.text)
        self.assertEqual(self.client.get(self.route+"?format=zip", headers=self.a).status_code, 422)
        self.assertFalse(self.engine.starts)

    def test_session_and_messages_are_from_the_same_read_transaction(self):
        with sqlite3.connect(self.store.path) as db:
            db.execute("PRAGMA journal_mode=WAL")
        with self.store.transcript(self.sid) as (meta, messages):
            self.store.append_turn(self.sid, "并发提交", "新回答")
            self.assertEqual(meta["title"], "")
            self.assertEqual(list(messages), [])
        self.assertEqual(len(self.client.get(self.route+"?format=json", headers=self.a).json()["messages"]), 2)

    def test_archive_releases_db_before_send_and_closes_on_network_failure(self):
        route = next(r for r in self.app.routes if getattr(r, "path", None) == "/api/sessions/{sid}/export")
        self.store.append_turn(self.sid, "旧", "答" * 100000)
        create_file = tempfile.SpooledTemporaryFile
        files = []
        def capture(**kwargs):
            files.append(create_file(**kwargs))
            return files[-1]
        with patch("local_qwen.workspace_api.tempfile.SpooledTemporaryFile", side_effect=capture):
            response = route.endpoint(self.sid, "json", self.store)
        # In the default rollback-journal mode a live read transaction would prevent this commit.
        self.assertTrue(self.store.delete_session(self.sid))
        self.assertFalse(files[0].closed)
        async def fail_send(message):
            if message["type"] == "http.response.body":
                raise OSError("client closed")
        async def unused_receive():
            self.fail("unexpected receive")
        with self.assertRaises((OSError, ClientDisconnect)):
            asyncio.run(response({"type":"http","asgi":{"spec_version":"2.4"}}, unused_receive, fail_send))
        self.assertTrue(files[0].closed)
        self.assertEqual(self.client.get(self.route, headers=self.a).status_code, 404)


class ExportFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.target = self.root / "记录.json"
        self.export = runpy.run_path(str(REPO_ROOT/"scripts/qwen-remote"))["export_session"]
        self.args = SimpleNamespace(session="abc", json=True, output=self.target)

    @staticmethod
    def source(data, size):
        source = io.BytesIO(data)
        source.status = 200
        source.headers = Message()
        source.headers["Content-Type"] = "application/json"
        source.headers["Content-Length"] = str(size)
        return source

    def test_incomplete_download_and_existing_destinations(self):
        api = Mock()
        api.open.return_value = self.source(b'{"x":', 12)
        with self.assertRaisesRegex(ValueError, "不完整"):
            self.export(api, self.args)
        self.assertEqual(list(self.root.iterdir()), [])
        self.target.write_bytes(b"existing")
        api.open.reset_mock()
        with self.assertRaisesRegex(ValueError, "已存在"):
            self.export(api, self.args)
        api.open.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b"existing")

    def test_proxy_chunked_download_without_content_length(self):
        class Proxy(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b'7\r\n{"v":1}\r\n')
                if "/complete/" in self.path:
                    self.wfile.write(b"0\r\n\r\n")
                self.close_connection = True

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                for name in ("complete", "truncated"):
                    dest = self.root / (name + ".json")
                    cli = [REPO_ROOT/"scripts/qwen-remote", "--url", f"http://127.0.0.1:{server.server_port}",
                           "--json", "export", name, "--output", dest]
                    result = subprocess.run(cli, env={**os.environ,"QWEN_MANAGER_TOKEN":"test"}, timeout=5,
                                            capture_output=True, text=True)
                    if name == "complete":
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(dest.read_bytes(), b'{"v":1}')
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(dest.exists())
                self.assertEqual(len(list(self.root.iterdir())), 1)
            finally:
                server.shutdown()
                worker.join(3)

    def test_racing_downloads_publish_one_private_complete_file(self):
        start = threading.Barrier(2)
        def download(data):
            api = Mock()
            def open_file(*args, **kwargs):
                start.wait(3)
                return self.source(data, len(data))
            api.open.side_effect = open_file
            try:
                self.export(api, self.args)
            except FileExistsError:
                return None
            return data
        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(download, [b'{"v":1}', b'{"v":2}']))
        self.assertEqual(results.count(None), 1)
        self.assertEqual(self.target.read_bytes(), next(r for r in results if r is not None))
        self.assertEqual(list(self.root.iterdir()), [self.target])
        if os.name == "posix":
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
