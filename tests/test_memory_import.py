import asyncio
import hashlib
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from local_qwen.memory_restore import commit_memories
from test_scheduler import FakeBackend


ROUTE = "/api/memories/import"


def archive(*rows):
    return json.dumps({"format":"local-qwen-memories", "schema_version":1,
                       "memories":[{"project":p, "key":k, "value":v} for p,k,v in rows]}, ensure_ascii=False).encode()


class MemoryImportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.accounts = Accounts(root)
        self.master = self.accounts.issue("本人")
        self.device = self.accounts.issue_device("本人", "平板")
        self.other = self.accounts.issue("其他")
        self.owner = self.accounts.lookup(self.master)
        self.path = self.accounts.workspace_path(self.owner)
        self.engine = FakeBackend()
        self.app = create_app(self.accounts, self.engine, import_max_mib=2)
        self.client = self.enterContext(TestClient(self.app, raise_server_exceptions=False))
        self.data = archive(("", "同名", "青竹"), ("项目", "同名", "海棠"),
                            ("", "保留", "文件原值"), ("仅有记忆", "已有", "相同"))

    def post(self, data=None, *, token=None, revision=None, key=None, mode=None, headers=None):
        auth = {"Authorization":"Bearer " + (token or self.master), "Content-Type":"application/json"}
        params = {}
        if revision is not None:
            params.update(mode="apply", revision=revision)
        if mode is not None:
            params["mode"] = mode
        if key is not None:
            auth["Idempotency-Key"] = key
        return self.client.post(ROUTE, content=self.data if data is None else data, params=params,
                                headers={**auth, **(headers or {})})

    def test_preview_without_file_or_migration_and_account_binding(self):
        empty = self.post()
        self.assertEqual(empty.status_code, 200)
        self.assertIn("no-store", empty.headers["cache-control"])
        self.assertEqual(empty.json()["missing"], 4)
        self.assertFalse(self.path.parent.exists())
        peer = self.post(token=self.other)
        self.assertNotEqual(empty.json()["revision"], peer.json()["revision"])
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE memories(key TEXT PRIMARY KEY,value TEXT,created_at TEXT,updated_at TEXT)")
            db.execute("INSERT INTO memories VALUES ('保留','旧值','t','t')")
        self.path.chmod(0o440)
        def fingerprint():
            stat = self.path.stat()
            return (stat.st_mode, stat.st_mtime_ns, stat.st_ctime_ns, hashlib.sha256(self.path.read_bytes()).digest())
        before = fingerprint()
        old = self.post().json()
        self.assertEqual(old["conflicts"], 1)
        self.assertEqual(old["missing"], 3)
        self.assertEqual(fingerprint(), before)
        self.assertEqual(self.post(revision=old["revision"], key="wrong-account", token=self.other).status_code, 412)

    def test_add_only_replay_after_deletion_and_digest_conflict(self):
        store = self.accounts.workspace(self.owner)
        store.remember("保留", "私密目标值")
        store.remember("已有", "相同", "仅有记忆")
        self.accounts.configure("本人", models="none")
        preview = self.post(token=self.device).json()
        self.assertEqual((preview["missing"],preview["same"],preview["conflicts"]), (2,1,1))
        self.assertEqual(preview["conflict_items"], [{"project":"", "key":"保留"}])
        self.assertNotIn("私密目标值", json.dumps(preview, ensure_ascii=False))
        first = self.post(revision=preview["revision"], key="shared")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json(), {**preview, "added":2})
        self.assertEqual({r["key"]:r["value"] for r in store.memories()}, {"保留":"私密目标值","同名":"青竹"})
        self.assertEqual(store.memories("项目"), [{"key":"同名","value":"海棠"}])
        self.assertTrue(store.forget("同名", "项目"))
        repeat = self.post(revision=preview["revision"], key="shared", token=self.device)
        self.assertEqual(repeat.json(), first.json())
        self.assertFalse(store.memories("项目"))
        self.assertEqual(self.post(self.data+b" ", revision=preview["revision"], key="shared").status_code, 409)
        self.assertEqual(self.post(revision="0"*64, key="shared").status_code, 409)
        self.assertEqual(self.post(revision=preview["revision"], key="new-key").status_code, 412)
        self.assertFalse(self.engine.starts)

    def test_capacity_and_target_changes_never_partially_apply(self):
        store = self.accounts.workspace(self.owner)
        for i in range(31):
            store.remember(str(i), "v", "项目")
        original = self.post().json()
        store.remember("另一条", "v", "项目")
        self.assertEqual(self.post(revision=original["revision"], key="r").status_code, 412)
        blocked = self.post().json()
        self.assertFalse(blocked["can_apply"])
        self.assertEqual(blocked["over_limit_items"], [{"project":"项目","existing":32,"missing":1}])
        self.assertEqual(self.post(revision=blocked["revision"], key="r").status_code, 409)
        self.assertEqual(store.memories(), [])
        store.forget("另一条", "项目")
        store.remember("保留", "不同")
        step = self.post().json()
        store.remember("保留", "又改了")
        self.assertEqual(self.post(revision=step["revision"], key="r").status_code, 412)
        final = self.post().json()
        store.remember("无关", "可以并发", "另一个项目")
        self.assertEqual(self.post(revision=final["revision"], key="r").json()["added"], 3)
        self.assertEqual(len(store.memories("项目")), 32)

    def test_failure_during_second_scope_rolls_back_first_and_receipt(self):
        store = self.accounts.workspace(self.owner)
        rev = self.post().json()["revision"]
        with closing(sqlite3.connect(store.path)) as db, db:
            db.execute("""CREATE TRIGGER unavailable BEFORE INSERT ON project_memories
                          BEGIN SELECT RAISE(ABORT,'storage failure'); END""")
        self.assertEqual(self.post(revision=rev, key="rollback").status_code, 500)
        self.assertFalse(store.memories())
        with closing(sqlite3.connect(store.path)) as db, db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memory_import_receipts").fetchone()[0], 0)
            db.execute("DROP TRIGGER unavailable")
        self.assertEqual(self.post(revision=rev, key="rollback").json()["added"], 4)

    def test_invalid_files_are_rejected_without_creating_workspace(self):
        valid = archive(("", "key", "private-content"))
        cases = [b"[]", b"{}", valid+b"null", valid[:-1], b'{"schema_version":1,',
                 valid.replace(b'"schema_version": 1', b'"schema_version": true'),
                 valid.replace(b'"schema_version": 1', b'"schema_version": 1.0'),
                 valid.replace(b'"format":', b'"extra":"private-content","format":'),
                 valid.replace(b'"format":', b'"format":"local-qwen-memories","format":'),
                 valid.replace(b'"value":', b'"key":"duplicate","value":'),
                 valid.replace(b'"value": "private-content"', b'"value": []'),
                 valid.replace(b'private-content', b'\xff'),
                 archive(("x"*81, "key","v")), archive(("", "","v")), archive(("", "x"*101,"v")),
                 archive(("", "key"," ")), archive(("", "key","x"*2001)), archive(("", "key ","v")),
                 archive(("p", "key","v"), ("p", "key","v"))]
        for i,data in enumerate(cases):
            with self.subTest(i=i):
                res = self.post(data)
                self.assertEqual(res.status_code, 422, res.text)
                self.assertNotIn("private-content", res.text)
        self.assertFalse(self.path.exists())
        self.assertTrue(self.post(b"\xef\xbb\xbf"+archive()).json()["can_apply"])
        for kwargs in ({"mode":"bad"}, {"mode":"apply"}, {"revision":"f"*64},
                       {"revision":"f","key":"x"}, {"revision":"f"*64,"key":"bad key"}):
            self.assertEqual(self.post(**kwargs).status_code, 422)

    def test_limits_and_bounded_conflict_samples(self):
        limit = 2*1024*1024
        full = self.data.ljust(limit,b" ")
        for body in (full, iter([self.data,full[len(self.data):]])):
            self.assertEqual(self.post(body).status_code,200)
        for body in (full+b" ", iter([full,b" "])):
            self.assertEqual(self.post(body).status_code,413)
        self.assertEqual(self.post(headers={"Content-Type":"text/plain"}).status_code,415)
        store = self.accounts.workspace(self.owner)
        for i in range(24):
            store.remember("key", "当前", str(i))
        rev = self.post(archive(*[(str(i),"key","旧") for i in range(24)])).json()
        self.assertEqual(rev["conflicts"],24)
        self.assertEqual(len(rev["conflict_items"]),20)
        self.assertEqual(rev["missing"],0)

    def test_authentication_before_body_disconnect_and_revocation_during_upload(self):
        async def unread():
            self.fail("unauthorized or oversized upload was consumed")
        def request(headers, receive, query=b""):
            messages = []
            async def send(message):
                messages.append(message)
            scope = {"type":"http", "method":"POST", "scheme":"http", "path":ROUTE, "query_string":query,
                     "headers":[(k.lower().encode(),v.encode()) for k,v in headers.items()]}
            asyncio.run(self.app(scope, receive, send))
            return next(m["status"] for m in messages if m["type"]=="http.response.start")
        auth = {"Authorization":"Bearer "+self.device, "Content-Type":"application/json"}
        self.assertEqual(request({},unread),401)
        self.assertEqual(request({**auth,"Content-Length":"3000000"},unread),413)
        self.assertEqual(request({**auth,"Content-Length":"-1"},unread),400)
        rev = self.post().json()["revision"]
        query = ("mode=apply&revision="+rev).encode()
        auth["Idempotency-Key"] = "interrupted"
        pieces = iter([{"type":"http.request","body":self.data[:18],"more_body":True},{"type":"http.disconnect"}])
        async def interrupted():
            return next(pieces)
        self.assertEqual(request(auth,interrupted,query),400)
        async def revoked():
            self.accounts.revoke_device("本人","平板")
            return {"type":"http.request","body":self.data}
        self.assertEqual(request(auth,revoked,query),401)
        self.assertFalse(self.path.exists())

    def test_device_revoked_while_waiting_for_workspace_write_lock(self):
        store = self.accounts.workspace(self.owner)
        review = self.post().json()["revision"]
        waiting = Event()
        def ready(*args):
            waiting.set()
            return commit_memories(*args)
        with ThreadPoolExecutor(1) as pool, closing(sqlite3.connect(store.path)) as holder:
            holder.execute("BEGIN IMMEDIATE")
            with patch("local_qwen.store.commit_memories", side_effect=ready):
                job = pool.submit(self.post, revision=review, key="wait", token=self.device)
                self.assertTrue(waiting.wait(3))
                self.accounts.revoke_device("本人","平板")
                holder.rollback()
                self.assertEqual(job.result(timeout=4).status_code, 401)
        self.assertEqual(store.memories(), [])
        with closing(sqlite3.connect(store.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memory_import_receipts").fetchone()[0], 0)

    def test_revocation_before_commit_rolls_back_memories_and_replay_receipt(self):
        store = self.accounts.workspace(self.owner)
        review = self.post().json()["revision"]
        def revoke_after_writes(db, owner, digest, expected, key, now, authorize):
            def recheck():
                if db.execute("SELECT count(*) FROM memory_import_receipts").fetchone()[0]:
                    self.accounts.revoke_device("本人", "平板")
                return authorize()
            return commit_memories(db, owner, digest, expected, key, now, recheck)
        with patch("local_qwen.store.commit_memories", side_effect=revoke_after_writes):
            self.assertEqual(self.post(revision=review, key="auth", token=self.device).status_code, 401)
        self.assertEqual(store.memories(), [])
        self.assertEqual(store.memories("项目"), [])
        self.assertEqual(self.post(revision=review, key="auth").json()["added"], 4)

    def test_mounted_gateway_allows_large_authenticated_archives_only_at_import_routes(self):
        mounted = FastAPI()
        mounted.mount("/qwen", self.app)
        data = self.data.ljust(1024*1024+30, b" ")
        headers = {"Authorization":"Bearer "+self.master,"Content-Type":"application/json"}
        with TestClient(mounted) as client:
            accepted = client.post("/qwen"+ROUTE,content=data,headers=headers)
            self.assertEqual(accepted.status_code,200,accepted.text)
            self.assertEqual(accepted.json()["missing"],4)
            self.assertEqual(client.post("/qwen/api/sessions",content=data,headers=headers).status_code,413)
