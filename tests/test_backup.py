import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from local_qwen.accounts import Accounts
from local_qwen.backup import ACCOUNTS, FORMAT, MANIFEST, backup, restore


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.accounts = Accounts(self.root / "live")
        self.token = self.accounts.issue("甲")
        self.user = self.accounts.lookup(self.token)
        self.store = self.accounts.workspace(self.user)
        self.sid = self.store.create_session("l1", "项目")
        self.target = self.root / "one.zip"

    def test_online_snapshot_excludes_open_transaction_and_all_credentials(self):
        self.accounts.configure("甲", models="l1,l2", limit=2)
        other = self.accounts.issue("乙")
        self.accounts.revoke("乙")
        self.store.remember("姓名", "甲")
        self.store.remember("地点", "北站", "项目")
        self.store.append_turn(self.sid, "问", "答", request_key="key", fingerprint="fp", omitted_turns=2)
        with closing(sqlite3.connect(self.store.path)) as live:
            live.execute("PRAGMA journal_mode=WAL")
            live.execute("BEGIN IMMEDIATE")
            live.execute("UPDATE messages SET content='未提交'")
            backup(self.accounts.root, self.target)
            live.commit()
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        with zipfile.ZipFile(self.target) as z:
            db = z.read(ACCOUNTS)
            self.assertNotIn(hashlib.sha256(self.token.encode()).hexdigest().encode(), db)
            self.assertNotIn(self.token.encode(), db)
            self.assertEqual(len(z.namelist()), 3)  # One account has never opened its workspace.
        out = restore(self.target, self.root)
        recovered = Accounts(out)
        self.assertEqual(out.stat().st_mode & 0o777, 0o700)
        self.assertIsNone(recovered.lookup(self.token))
        self.assertIsNone(recovered.lookup(other))
        self.assertIsNotNone(self.accounts.lookup(self.token))
        self.assertEqual(recovered.list_users(), [
            {"name": "乙", "enabled": False, "models": None, "concurrency": 4},
            {"name": "甲", "enabled": False, "models": ["l1", "l2"], "concurrency": 2}])
        user = recovered.lookup(recovered.issue("甲", rotate=True))
        self.assertEqual(user.id, self.user.id)
        restored = recovered.workspace(user)
        self.assertEqual(restored.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([m["content"] for m in restored.history(self.sid)], ["问", "答"])
        self.assertEqual(restored.receipt(self.sid, "key"), {"fingerprint":"fp","omitted_turns":2,"content":"答"})
        self.assertEqual(restored.memories()[0]["value"], "甲")
        self.assertEqual(restored.memories("项目")[0]["value"], "北站")
        self.assertEqual(self.store.history(self.sid)[0]["content"], "未提交")

    def test_racing_publish_preserves_first_file_and_leaves_no_staging_data(self):
        def publish(_):
            try:
                backup(self.accounts.root, self.target)
                return True
            except (ValueError, FileExistsError):
                return False
        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sorted(workers.map(publish, range(2))), [False, True])
        original = self.target.read_bytes()
        with self.assertRaises(ValueError):
            backup(self.accounts.root, self.target)
        self.assertEqual(self.target.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".qwen-backup-*")), [])
        one, two = restore(self.target, self.root), restore(self.target, self.root)
        self.assertNotEqual(one, two)
        self.assertNotEqual(one, self.accounts.root)

    def test_failed_backup_does_not_publish_or_create_missing_source(self):
        with self.assertRaises(ValueError):
            backup(self.root / "typo", self.target)
        self.assertFalse((self.root / "typo").exists())
        self.store.path.write_bytes(b"damaged")
        with self.assertRaises(sqlite3.DatabaseError):
            backup(self.accounts.root, self.target)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.root.glob(".qwen-backup-*")), [])

    def test_restore_rejects_damaged_unlisted_or_orphan_databases_and_cleans_up(self):
        backup(self.accounts.root, self.target)
        with zipfile.ZipFile(self.target) as z:
            original = {name: z.read(name) for name in z.namelist()}
        workspace = next(name for name in original if name.startswith("users/"))
        for case in ("truncated", "hash", "sqlite", "foreign", "outside", "unlisted", "version"):
            with self.subTest(case=case):
                target = self.root / (case + ".zip")
                files = original.copy()
                manifest = json.loads(files[MANIFEST])
                if case in ("hash", "sqlite"):
                    files[workspace] = b"damaged"
                    if case == "sqlite":
                        manifest["files"][workspace] = hashlib.sha256(files[workspace]).hexdigest()
                elif case in ("foreign", "outside"):
                    name = "users/" + "0" * 32 + "/chat.sqlite3" if case == "foreign" else "../other"
                    files[name] = files.pop(workspace)
                    manifest["files"][name] = manifest["files"].pop(workspace)
                elif case == "unlisted":
                    files["unknown"] = b"extra"
                elif case == "version":
                    manifest["format"] = FORMAT + "-future"
                files[MANIFEST] = json.dumps(manifest).encode()
                with zipfile.ZipFile(target, "w") as z:
                    for name, data in files.items():
                        z.writestr(name, data)
                if case == "truncated":
                    os.truncate(target, 10)
                with self.assertRaises((ValueError, sqlite3.DatabaseError, zipfile.BadZipFile)):
                    restore(target, self.root)
                self.assertFalse((self.root / "other").exists())
                self.assertEqual(list(self.root.glob("qwen-restored-*")), [])
