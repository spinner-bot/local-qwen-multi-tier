import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest.mock import patch

from local_qwen.accounts import Accounts
from local_qwen.admin_usage import admin_usage
from local_qwen.config import REPO_ROOT
from local_qwen.store import readonly
from local_qwen.usage import record_completion
from local_qwen.workspace_schema import OBJECTS


DAY = date(2024, 3, 1)
COUNTS = {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}


class AdminUsageTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = base / "状态 ?#"
        self.registry = Accounts(self.root)

    def issue(self, name):
        token = self.registry.issue(name)
        account = self.registry.lookup(token)
        return token, account

    def workspace(self, name):
        token, account = self.issue(name)
        return self.registry.workspace(account)

    def report(self, **kwargs):
        return admin_usage(self.root, days=kwargs.pop("days", 2), through=kwargs.pop("through", DAY), **kwargs)

    def cli(self, *args, root=None):
        return subprocess.run([REPO_ROOT / "scripts/qwen-manager", "usage", *args], capture_output=True,
                              text=True, timeout=10, env={**os.environ, "QWEN_MANAGER_HOME": str(root or self.root)})

    def test_aggregate_dates_sources_revocation_and_exact_user(self):
        a, b = self.workspace("a"), self.workspace("ab")
        self.issue("new")
        self.workspace("idle")
        for store, entries in ((a, [("2024-02-28", "l1", "api", COUNTS), ("2024-02-29", "l1", "api", COUNTS),
                                    ("2024-03-01", "l2", "workspace", None)]),
                               (b, [("2024-03-01", "l1", "api", COUNTS), ("2024-03-02", "l2", "api", COUNTS)])):
            with closing(sqlite3.connect(store.path)) as db, db:
                for day, model, source, counts in entries:
                    record_completion(db, day, model, source, counts)
        self.registry.revoke("ab")
        report = self.report()
        self.assertEqual(report["coverage"], {"ready": 3, "no_workspace": 1, "legacy": 0, "unavailable": 0})
        self.assertEqual([r["name"] for r in report["accounts"]], ["a", "ab", "idle", "new"])
        self.assertFalse(report["accounts"][1]["enabled"])
        self.assertTrue(report["complete"])
        self.assertEqual(report["totals"], {"requests": 3, "reported_requests": 2, "prompt_tokens": 14,
                                            "completion_tokens": 4, "total_tokens": 18})
        self.assertEqual([(r["model"], r["source"], r["requests"]) for r in report["by_model"]],
                         [("l1", "api", 2), ("l2", "workspace", 1)])
        self.assertEqual(report["accounts"][2]["totals"]["requests"], 0)
        self.assertNotIn("totals", report["accounts"][3])
        self.assertEqual(self.report(user="a")["totals"], a.personal_usage(2, DAY)["totals"])
        self.assertEqual(self.report(user="ab")["by_model"], b.personal_usage(2, DAY)["by_model"])
        self.assertEqual(self.report(days=1)["totals"]["requests"], 2)
        self.assertEqual(self.report(days=365, through=date.min)["from_date"], "0001-01-01")
        self.assertEqual(self.report(days=365, through=date(2025, 2, 28))["from_date"], "2024-03-01")

    def test_select_only_opens_selected_ledger_and_never_queries_private_content(self):
        token, account = self.issue("visible")
        a = self.registry.workspace(account)
        sid = a.create_session("l1", "private project")
        a.append_turn(sid, "private prompt", "private response")
        self.workspace("other")
        opened, reads = [], []

        def traced(path, **kwargs):
            opened.append(path)
            db = readonly(path, **kwargs)

            def authorize(action, table, column, database, trigger):
                if action == sqlite3.SQLITE_READ:
                    reads.append((table, column))
                    if table not in {"accounts", "sqlite_master", "daily_usage"}:
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(authorize)
            return db

        with patch("local_qwen.admin_usage.readonly", side_effect=traced):
            result = self.report(user="visible")
        self.assertTrue(result["complete"])
        self.assertEqual(opened, [self.registry.path, a.path])
        self.assertIn(("daily_usage", "requests"), reads)
        serialized = json.dumps(result)
        for private in (token, hashlib.sha256(token.encode()).hexdigest(), sid, account.id, "private", "other"):
            self.assertNotIn(private, serialized)
        with closing(readonly(a.path)) as db, self.assertRaises(sqlite3.OperationalError):
            db.execute("DELETE FROM daily_usage")

    def test_command_errors_and_empty_registry_never_initialize_missing_data(self):
        self.assertEqual(self.report()["accounts"], [])
        empty = self.cli("--json")
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertTrue(json.loads(empty.stdout)["complete"])
        for args in (("--days", "0"), ("--days", "366"), ("--days", "abc"), ("--through", "2023-02-29"),
                     ("--through", "20240301"), ("--through", "2024-W02-3"), ("--user", "' OR 1=1 --")):
            with self.subTest(args=args):
                result = self.cli(*args, "--json")
                self.assertEqual(result.returncode, 2)
                self.assertFalse(result.stdout)
        missing = self.root / "missing"
        self.assertEqual(self.cli("--json", root=missing).returncode, 2)
        self.assertFalse(missing.exists())
        self.registry.path.write_bytes(b"not sqlite")
        corrupt = self.cli("--json")
        self.assertEqual(corrupt.returncode, 2)
        self.assertFalse(corrupt.stdout)
        self.assertIn("注册表不可读", corrupt.stderr)

    def test_legacy_schema_and_filesystem_are_preserved(self):
        self.issue("unused")
        _, old = self.issue("old")
        legacy = self.registry.workspace_path(old)
        legacy.parent.mkdir(parents=True)
        with closing(sqlite3.connect(legacy)) as db, db:
            for table in ("sessions", "messages", "memories"):
                db.execute(OBJECTS[table])
            db.execute("INSERT INTO memories VALUES ('private-key','private-value','t','t')")
        current = self.workspace("current")
        for path in (self.registry.path, current.path, legacy):
            path.chmod(0o440)
        self.root.chmod(0o750)

        def snapshot():
            state = {}
            for path in (self.root, *self.root.rglob("*")):
                info = path.stat()
                digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
                state[path] = (info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns, digest)
            return state

        before = snapshot()
        raw = self.cli("--json")
        self.assertEqual(raw.returncode, 0, raw.stderr)
        result = json.loads(raw.stdout)
        self.assertEqual(result["coverage"], {"ready": 1, "legacy": 1, "no_workspace": 1, "unavailable": 0})
        self.assertEqual(result["accounts"][1], {"name": "old", "enabled": True, "state": "legacy"})
        human = self.cli()
        for label in ("可统计", "旧版无账本", "尚无工作区", "—"):
            self.assertIn(label, human.stdout)
        self.assertNotIn("private-", human.stdout + raw.stdout)
        self.assertEqual(snapshot(), before)

    def test_one_bad_workspace_retains_other_counts_and_returns_partial_status(self):
        valid = self.workspace("healthy")
        with closing(sqlite3.connect(valid.path)) as db, db:
            record_completion(db, DAY.isoformat(), "l1", "api", COUNTS)
        for kind in ("corrupt", "dropped", "view", "bad_count", "bad_schema"):
            bad = self.workspace(kind)
            if kind == "corrupt":
                bad.path.write_bytes(b"private bytes")
                continue
            with closing(sqlite3.connect(bad.path)) as db, db:
                if kind == "bad_count":
                    record_completion(db, DAY.isoformat(), "l2", "api", COUNTS)
                    db.execute("UPDATE daily_usage SET reported_requests = requests+1")
                else:
                    db.execute("DROP TABLE daily_usage")
                    if kind == "view":
                        db.execute("CREATE VIEW daily_usage AS SELECT content FROM messages")
                    elif kind == "bad_schema":
                        db.execute("CREATE TABLE daily_usage(day)")
        _, invalid = self.issue("bad_id")
        with closing(sqlite3.connect(self.registry.path)) as db, db:
            db.execute("UPDATE accounts SET id = '../outside' WHERE id = ?", (invalid.id,))
        raw = self.cli("--json", "--through", DAY.isoformat())
        self.assertEqual(raw.returncode, 3, raw.stderr)
        partial = json.loads(raw.stdout)
        self.assertFalse(partial["complete"])
        self.assertEqual(partial["coverage"]["unavailable"], 6)
        self.assertEqual(partial["totals"], {"requests": 1, "reported_requests": 1, **COUNTS})
        for row in partial["accounts"]:
            if row["name"] != "healthy":
                self.assertEqual(row, {"name": row["name"], "enabled": True, "state": "unavailable",
                                       "reason": "invalid_workspace"})
        self.assertNotIn("private bytes", raw.stdout + raw.stderr)
        self.assertEqual(self.cli("--user", "healthy", "--json").returncode, 0)
        human = self.cli("--user", "corrupt")
        self.assertEqual(human.returncode, 3)
        self.assertIn("部分账号读取失败", human.stdout)
        self.assertIn("没有可统计的账号", human.stdout)
        self.assertNotIn("可统计账号小计", human.stdout)

    def test_wal_snapshot_reads_committed_changes_with_writer_in_progress(self):
        store = self.workspace("writer")
        day = DAY.isoformat()
        with closing(sqlite3.connect(store.path)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            with writer:
                record_completion(writer, day, "l1", "api", COUNTS)
            writer.execute("BEGIN IMMEDIATE")
            record_completion(writer, day, "l2", "api", COUNTS)
            self.assertEqual(self.report()["totals"]["requests"], 1)
            writer.commit()
            self.assertEqual(self.report()["totals"]["requests"], 2)

    def test_busy_account_is_distinct_from_zero_and_recovers(self):
        self.workspace("active")
        busy = self.workspace("locked")
        with closing(sqlite3.connect(busy.path)) as holder:
            holder.execute("BEGIN EXCLUSIVE")
            locked = self.cli("--json")
            self.assertEqual(locked.returncode, 3)
            report = json.loads(locked.stdout)
            self.assertFalse(report["complete"])
            self.assertEqual(report["accounts"][1], {"name": "locked", "enabled": True,
                                                      "state": "unavailable", "reason": "busy"})
            self.assertEqual(report["accounts"][0]["totals"]["requests"], 0)
            selected = self.cli("--json", "--user", "active")
            self.assertEqual(selected.returncode, 0)
        self.assertTrue(self.report()["complete"])

    def test_invalid_registry_names_and_substituted_view_fail_globally(self):
        self.issue("normal")
        with closing(sqlite3.connect(self.registry.path)) as db, db:
            db.execute("UPDATE accounts SET name=?", (b"unrepresentable",))
        output = self.cli("--json")
        self.assertEqual(output.returncode, 2)
        self.assertFalse(output.stdout)
        self.assertIn("无效用户名", output.stderr)
        with closing(sqlite3.connect(self.registry.path)) as db, db:
            db.execute("ALTER TABLE accounts RENAME TO old_accounts")
            db.execute("CREATE VIEW accounts AS SELECT * FROM old_accounts WHERE 0")
        output = self.cli("--json")
        self.assertEqual(output.returncode, 2)
        self.assertFalse(output.stdout)
        self.assertIn("缺少账号表", output.stderr)
