import asyncio
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT
from local_qwen.gateway import create_app
from local_qwen.store import readonly
from test_scheduler import FakeBackend


ROUTE = "/api/memories/export"
EMPTY = {"format": "local-qwen-memories", "schema_version": 1, "memories": []}


class MemoryExportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.accounts = Accounts(root)
        self.alice, self.bob = [self.accounts.issue(name) for name in ("甲", "乙")]
        self.device = self.accounts.issue_device("甲", "手机")
        self.workspace = self.accounts.workspace(self.accounts.lookup(self.alice))
        self.engine = FakeBackend()
        self.app = create_app(self.accounts, self.engine)
        self.client = self.enterContext(TestClient(self.app))

    def export(self, token):
        return self.client.get(ROUTE, headers={"Authorization": "Bearer " + token})

    def test_archive_includes_orphan_projects_and_only_explicit_owned_memories(self):
        self.assertEqual(self.client.get(ROUTE).status_code, 401)
        self.assertEqual(self.export(self.device).json(), EMPTY)
        sid = self.workspace.create_session("l1", "unrelated-project")
        self.workspace.append_turn(sid, "private prompt", "private answer", request_key="private-key")
        peer = self.accounts.workspace(self.accounts.lookup(self.bob))
        peer.remember("甲", "peer-only", "无会话")
        self.accounts.configure("甲", models="none")
        expected = []
        for project in ("无会话", "", "另一项目"):
            for key, value in (("a", '引号"与\n换行🙂'), ("A", "尖括号 <>& 和反斜杠\\")):
                self.workspace.remember(key, value, project)
                expected.append({"project": project, "key": key, "value": value})
        expected.sort(key=lambda item: (item["project"], item["key"]))
        data = self.export(self.device)
        self.assertEqual(data.status_code, 200)
        self.assertEqual(data.json(), {**EMPTY, "memories": expected})
        self.assertEqual(data.headers["Content-Type"], "application/json")
        self.assertEqual(int(data.headers["Content-Length"]), len(data.content))
        self.assertEqual(data.headers["Content-Disposition"], 'attachment; filename="qwen-memories.json"')
        self.assertEqual(data.headers["Cache-Control"], "private, no-store")
        self.assertEqual(data.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.export(self.alice).content, data.content)
        self.assertEqual(self.export(self.bob).json()["memories"], [{"project":"无会话", "key":"甲", "value":"peer-only"}])
        self.assertNotIn(sid, data.text)
        self.assertTrue(self.accounts.revoke_device("甲", "手机"))
        self.assertEqual(self.export(self.device).status_code, 401)
        self.assertEqual(self.export(self.alice).content, data.content)
        self.assertFalse(self.engine.starts)

    def test_both_scopes_see_one_wal_snapshot_and_read_no_conversation_tables(self):
        self.workspace.remember("key", "before")
        self.workspace.remember("key", "before", "project")
        with closing(sqlite3.connect(self.workspace.path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            def trace(path):
                db = readonly(path)
                def authorize(action, table, column, database, trigger):
                    if action == sqlite3.SQLITE_READ and table not in {"memories", "project_memories"}:
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                db.set_authorizer(authorize)
                return db

            with patch("local_qwen.store.readonly", side_effect=trace), self.workspace.memory_snapshot() as rows:
                first = next(rows)
                with writer:
                    writer.execute("UPDATE memories SET value='after'")
                    writer.execute("DELETE FROM project_memories")
                    writer.execute("INSERT INTO project_memories VALUES('new','key','after')")
                self.assertEqual([first, *rows], [{"project":"", "key":"key", "value":"before"},
                                                  {"project":"project", "key":"key", "value":"before"}])
        self.assertEqual(self.export(self.alice).json()["memories"], [{"project":"", "key":"key", "value":"after"},
                                                                     {"project":"new", "key":"key", "value":"after"}])

    def test_spill_and_disconnect_close_archive_after_sqlite_is_released(self):
        with closing(sqlite3.connect(self.workspace.path)) as db, db:
            db.executemany("INSERT INTO project_memories VALUES(?,?,?)",
                           ((str(i), "key", "实" * 2000) for i in range(52)))
        endpoint = next(route.endpoint for route in self.app.routes if getattr(route, "path", None) == ROUTE)
        spool = tempfile.SpooledTemporaryFile
        files = []
        def intercept(**kwargs):
            files.append(spool(**kwargs))
            return files[-1]
        with patch("local_qwen.workspace_api.tempfile.SpooledTemporaryFile", side_effect=intercept):
            response = endpoint(self.workspace)
        self.assertTrue(files[0]._rolled)
        # The response has not sent any bytes; a rollback-journal write must already be able to commit.
        self.workspace.remember("while-sending", "saved")
        async def fail_send(message):
            if message["type"] == "http.response.body":
                raise OSError("client disconnected")
        async def unused_receive():
            self.fail("unexpected receive")
        with self.assertRaises((OSError, ClientDisconnect)):
            asyncio.run(response({"type": "http", "asgi": {"spec_version": "2.4"}}, unused_receive, fail_send))
        self.assertTrue(files[0].closed)

    def test_failed_serialization_closes_temporary_file_and_releases_snapshot(self):
        endpoint = next(route.endpoint for route in self.app.routes if getattr(route, "path", None) == ROUTE)
        with tempfile.SpooledTemporaryFile(mode="w+b") as file:
            with patch("local_qwen.workspace_api.tempfile.SpooledTemporaryFile", return_value=file), \
                    patch("local_qwen.workspace_api.write_memories", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    endpoint(self.workspace)
            self.assertTrue(file.closed)
        self.workspace.remember("after-error", "saved")


class MemoryDownloadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dest = self.root / "个人.json"
        self.data = json.dumps(EMPTY).encode()
        self.status, self.media, self.size = 200, "application/json", len(self.data)
        owner = self
        class Reply(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != ROUTE or self.headers.get("Authorization") != "Bearer example":
                    self.send_error(403)
                    return
                self.send_response(owner.status)
                self.send_header("Content-Type", owner.media)
                self.send_header("Content-Length", str(owner.size))
                self.end_headers()
                self.wfile.write(owner.data)
            def log_message(self, *args):
                pass
        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Reply))
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def cli(self, *args):
        return subprocess.run([REPO_ROOT / "scripts/qwen-remote", "--url",
                               f"http://127.0.0.1:{self.server.server_port}", "export-memories", *args],
                              capture_output=True, env={**os.environ, "QWEN_MANAGER_TOKEN": "example"}, timeout=10)

    def test_stdout_and_private_new_file(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, self.data)
        result = self.cli("--output", self.dest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(self.dest.read_bytes(), self.data)
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o600)
        self.dest.write_bytes(b"previous")
        self.assertNotEqual(self.cli("--output", self.dest).returncode, 0)
        self.assertEqual(self.dest.read_bytes(), b"previous")

    def test_interrupted_transfer_unexpected_type_and_legacy_route(self):
        for status, media, size, message in ((200, "application/json", 50000, "不完整"),
                                            (200, "text/html", len(self.data), "格式"),
                                            (404, "application/json", len(self.data), "升级网关"),
                                            (401, "application/json", len(self.data), "401")):
            with self.subTest(status=status, media=media):
                self.status, self.media, self.size = status, media, size
                result = self.cli("--output", self.dest)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr.decode())
                self.assertFalse(result.stdout)
                self.assertEqual(list(self.root.iterdir()), [])
