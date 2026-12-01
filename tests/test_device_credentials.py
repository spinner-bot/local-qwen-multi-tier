import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.backup import ACCOUNTS, MANIFEST, backup, restore
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


class DeviceCredentialTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.parent = Path(folder.name)
        self.accounts = Accounts(self.parent/"source")
        self.master = self.accounts.issue("林")
        self.peer = self.accounts.issue("周")

    def test_labels_lifecycle_and_identity_policy(self):
        a = self.accounts
        phone = a.issue_device("林","手机")
        desktop = a.issue_device("林","Work PC")
        peer_phone = a.issue_device("周","手机")
        self.assertEqual(a.list_devices("林"),[{"label":"Work PC","enabled":True},{"label":"手机","enabled":True}])
        for bad in ("", " trailing", "trailing ", "a\nb", "a/b", "a"*65):
            with self.subTest(label=bad), self.assertRaises(ValueError):
                a.issue_device("林",bad)
        with self.assertRaises(ValueError):
            a.issue_device("林","手机")
        with self.assertRaises(ValueError):
            a.issue_device("林","不存在",rotate=True)
        self.assertFalse(a.revoke_device("周","Work PC"))
        self.assertEqual(a.lookup(self.master).device,None)
        a.configure("林",models="l1",limit=1)
        for token,label in [(phone,"手机"),(desktop,"Work PC")]:
            current = a.lookup(token)
            self.assertEqual((current.id,current.device,current.models,current.concurrency),
                             (a.lookup(self.master).id,label,("l1",),1))
            self.assertNotIn(token.encode(),a.path.read_bytes())
        self.assertTrue(a.revoke_device("林","手机"))
        self.assertFalse(a.revoke_device("林","手机"))
        self.assertIsNone(a.lookup(phone))
        self.assertIsNotNone(a.lookup(peer_phone))
        self.assertIsNotNone(a.lookup(desktop))
        new = a.issue_device("林","手机",rotate=True)
        self.assertIsNotNone(a.lookup(new))
        self.assertIsNone(a.lookup(phone))
        new_primary = a.issue("林",rotate=True)
        for old in (self.master,new,desktop):
            self.assertIsNone(a.lookup(old))
        self.assertIsNotNone(a.lookup(new_primary))
        self.assertTrue(a.revoke("林"))
        for rotate in (True,False):
            with self.assertRaises(ValueError):
                a.issue_device("林","手机",rotate=rotate)
        self.assertFalse(any(row["enabled"] for row in a.list_devices("林")))
        self.assertIsNotNone(a.lookup(peer_phone))

    def test_existing_database_and_legacy_primary_rotation_invalidate_devices(self):
        old_root = self.parent/"legacy"
        old_root.mkdir()
        old_token = "previous installation"
        digest = hashlib.sha256(old_token.encode()).hexdigest()
        with closing(sqlite3.connect(old_root/ACCOUNTS)) as db, db:
            db.execute("CREATE TABLE accounts(id TEXT PRIMARY KEY,name TEXT NOT NULL UNIQUE,digest TEXT UNIQUE)")
            db.execute("INSERT INTO accounts VALUES (?,?,?)",("a"*32,"旧账号",digest))
        old_copy = backup(old_root,self.parent/"old.zip")
        restored = Accounts(restore(old_copy,self.parent))
        self.assertEqual(restored.list_devices("旧账号"),[])
        self.assertIsNone(restored.lookup(old_token))
        upgraded = Accounts(old_root)
        device = upgraded.issue_device("旧账号","台式机")
        self.assertEqual(upgraded.lookup(device).id,upgraded.lookup(old_token).id)
        # The previous manager overwrites accounts.digest directly.
        with closing(sqlite3.connect(upgraded.path)) as db, db:
            db.execute("UPDATE accounts SET digest=NULL WHERE name='旧账号'")
        upgraded.issue("旧账号",rotate=True)
        self.assertIsNone(upgraded.lookup(device))
        self.assertEqual(upgraded.list_devices("旧账号"),[{"label":"台式机","enabled":False}])

    def test_racing_issuance_and_global_revocation_are_atomic(self):
        a = self.accounts
        with ThreadPoolExecutor(max_workers=12) as pool:
            together = threading.Barrier(12)
            def issue_one(_):
                together.wait(timeout=5)
                try:
                    return a.issue_device("林","采集终端")
                except ValueError:
                    return None
            single, = [t for t in pool.map(issue_one,range(12)) if t]
            for n in range(8):
                a.issue("林",rotate=True)
                barrier = threading.Barrier(2)
                def rotate():
                    barrier.wait(timeout=5)
                    try:
                        return a.issue_device("林","采集终端",rotate=True)
                    except ValueError:
                        return None
                work = pool.submit(rotate)
                barrier.wait(timeout=5)
                self.assertTrue(a.revoke("林"))
                issued = work.result(5)
                self.assertIsNone(a.lookup(single))
                if issued:
                    self.assertIsNone(a.lookup(issued))
                self.assertFalse(a.list_devices("林")[0]["enabled"])

    def test_http_devices_share_workspace_and_respect_owner_isolation(self):
        a = self.accounts
        pc, phone, other = a.issue_device("林","电脑"), a.issue_device("林","手机"), a.issue_device("周","手机")
        def auth(t):
            return {"Authorization":"Bearer "+t}
        engine = FakeBackend()
        with TestClient(create_app(a,engine)) as c:
            sid = c.post("/api/sessions",headers=auth(pc),json={"model":"l1"}).json()["id"]
            c.put("/api/memories",headers=auth(phone),json={"key":"值班","value":"周二"}).raise_for_status()
            for t,device in ((self.master,None),(phone,"手机"),(pc,"电脑")):
                status = c.get("/api/status",headers=auth(t),params={"session_id":sid}).json()
                self.assertEqual((status["user"],status["device"],status["session"]["id"]),("林",device,sid))
                self.assertEqual(c.get("/api/memories",headers=auth(t)).json()[0]["value"],"周二")
            self.assertEqual(c.get("/api/sessions/"+sid,headers=auth(other)).status_code,404)
            self.assertEqual(c.get("/api/memories",headers=auth(other)).json(),[])
            a.configure("林",models="none",limit=2)
            for t in (self.master,pc,phone):
                self.assertEqual(c.get("/v1/models",headers=auth(t)).json()["data"],[])
                self.assertEqual(c.get("/api/status",headers=auth(t)).json()["user_limit"],2)
                self.assertEqual(c.get("/api/sessions/"+sid,headers=auth(t)).status_code,200)
            a.revoke_device("林","电脑")
            for path in ("/api/status","/api/memories","/api/sessions","/v1/models"):
                self.assertEqual(c.get(path,headers=auth(pc)).status_code,401)
                self.assertEqual(c.get(path,headers=auth(phone)).status_code,200)
        self.assertEqual(engine.starts,[])

    def test_archive_retains_labels_removes_all_hashes_and_rejects_active_device(self):
        a = self.accounts
        phone = a.issue_device("林","手机")
        pc = a.issue_device("林","电脑")
        a.revoke_device("林","电脑")
        target = backup(a.root,self.parent/"out.zip")
        with zipfile.ZipFile(target) as archive:
            entries = {name:archive.read(name) for name in archive.namelist()}
        for token in (self.master,self.peer,phone,pc):
            self.assertNotIn(token.encode(),entries[ACCOUNTS])
            self.assertNotIn(hashlib.sha256(token.encode()).hexdigest().encode(),entries[ACCOUNTS])
        recovered = Accounts(restore(target,self.parent))
        self.assertEqual(recovered.list_devices("林"),[{"label":"手机","enabled":False},{"label":"电脑","enabled":False}])
        recovered.issue("林",rotate=True)
        self.assertIsNone(recovered.lookup(phone))
        current = recovered.issue_device("林","手机",rotate=True)
        self.assertEqual(recovered.lookup(current).id,a.lookup(phone).id)
        self.assertIsNone(a.lookup(current))
        self.assertIsNotNone(a.lookup(phone))

        staged = self.parent/"invalid.sqlite"
        staged.write_bytes(entries[ACCOUNTS])
        with closing(sqlite3.connect(staged)) as db, db:
            db.execute("UPDATE device_tokens SET digest=? WHERE label='手机'",("a"*64,))
        entries[ACCOUNTS] = staged.read_bytes()
        info = json.loads(entries[MANIFEST])
        info["files"][ACCOUNTS] = hashlib.sha256(entries[ACCOUNTS]).hexdigest()
        entries[MANIFEST] = json.dumps(info).encode()
        target = self.parent/"invalid.zip"
        with zipfile.ZipFile(target,"w") as archive:
            for name,data in entries.items():
                archive.writestr(name,data)
        before = set(self.parent.glob("qwen-restored-*"))
        with self.assertRaisesRegex(ValueError,"设备凭据"):
            restore(target,self.parent)
        self.assertEqual(set(self.parent.glob("qwen-restored-*")),before)
