import os
import sqlite3
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from local_qwen.store import ConversationStore
from local_qwen.workspace_schema import ensure_workspace_schema


class WorkspaceSchemaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "workspace.sqlite"

    def test_current_schema_needs_only_reads_and_leaves_permissions_metadata_untouched(self):
        store = ConversationStore(self.path)
        sid = store.create_session("l1")
        store.append_turn(sid, "already", "committed")
        self.path.chmod(0o640)
        reopened = ConversationStore(self.path)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        before = self.path.stat().st_ctime_ns
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE messages SET content='uncommitted'")
            self.assertEqual(ConversationStore(self.path).history(sid), reopened.history(sid))
            self.assertEqual([m["content"] for m in reopened.history(sid)], ["already","committed"])
        self.assertEqual(before, self.path.stat().st_ctime_ns)
        with closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            statements = []
            db.set_trace_callback(statements.append)
            ensure_workspace_schema(db)
            self.assertTrue(statements)
            self.assertTrue(all(sql.startswith(("SELECT","PRAGMA")) for sql in statements), statements)

    def test_empty_and_legacy_schemas_support_simultaneous_initialization(self):
        for legacy in (False, True):
            path = self.path.with_name("old" if legacy else "empty")
            if legacy:
                with closing(sqlite3.connect(path)) as db:
                    db.executescript("""
                        CREATE TABLE sessions(id TEXT PRIMARY KEY,tier TEXT,title TEXT,created_at TEXT,updated_at TEXT);
                        INSERT INTO sessions VALUES ('old','l1','标题','created','updated');
                        CREATE TABLE local_notes(note TEXT);
                        INSERT INTO local_notes VALUES ('保留自定义表');
                    """)
                    db.commit()
            barrier = threading.Barrier(8)
            def open_store(i):
                barrier.wait(timeout=5)
                st = ConversationStore(path)
                st.remember(str(i), "写入已迁移的工作区")
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(open_store, range(8)))
            self.assertEqual(len(ConversationStore(path).memories()), 8)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                if legacy:
                    self.assertEqual(db.execute("SELECT * FROM local_notes").fetchone()[0], "保留自定义表")
                    self.assertEqual(db.execute("SELECT title,project FROM sessions").fetchone(), ("标题",""))

    def test_missing_index_or_replaced_file_is_recognized_even_after_successful_open(self):
        st = ConversationStore(self.path)
        sid = st.create_session("l2")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP INDEX messages_by_session")
        self.assertEqual(ConversationStore(self.path).session(sid)["tier"], "l2")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIn("messages_by_session", [r[1] for r in db.execute("PRAGMA index_list(messages)")])
        replacement = self.path.with_name("replacement")
        replacement.touch()
        os.replace(replacement, self.path)
        self.assertIsNone(ConversationStore(self.path).session(sid))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_pre_limit_messages_and_receipts_remain_unknown_after_migration(self):
        old = ConversationStore(self.path)
        sid = old.create_session("l1")
        old.append_turn(sid, "旧问题", "旧回答", request_key="legacy", fingerprint="key")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("ALTER TABLE messages DROP COLUMN finish_reason")
            db.commit()
        upgraded = ConversationStore(self.path)
        self.assertEqual(upgraded.receipt(sid, "legacy"),
                         {"content":"旧回答", "fingerprint":"key", "omitted_turns":0})
        upgraded.append_turn(sid, "新问题", "半句", finish_reason="length")
        rows = upgraded.messages_after(sid, 0, 8)
        self.assertEqual([row.get("finish_reason") for row in rows], [None,None,None,"length"])
        self.assertEqual([row["content"] for row in rows], ["旧问题","旧回答","新问题","半句"])

    def test_failed_migration_does_not_leave_partially_created_tables(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE messages(unexpected TEXT)")
            with self.assertRaises(sqlite3.OperationalError):
                ConversationStore(self.path)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                             [("messages",)])
