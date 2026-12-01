"""Project scope is applied in the personal store, before keyword matching and pagination."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from local_qwen.store import ConversationStore
from test_scheduler import FakeBackend


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.accounts = Accounts(self.root)
        a, b = [self.accounts.issue(name) for name in ("甲","乙")]
        self.auth = {"Authorization":"Bearer "+a}
        self.peer = {"Authorization":"Bearer "+b}
        self.store = self.accounts.workspace(self.accounts.lookup(a))
        self.other = self.accounts.workspace(self.accounts.lookup(b))
        self.backend = FakeBackend()
        self.client = self.enterContext(TestClient(create_app(self.accounts,self.backend)))

    def query(self, path="/api/sessions", **params):
        response = self.client.get(path,headers=self.auth,params=params)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.headers["cache-control"],"private, no-store")
        if path=="/api/sessions":
            self.assertEqual(response.headers.get("X-Qwen-Project-Filter"),"exact" if "project" in params else None)
        return response.json()

    def test_exact_scope_composes_with_literal_search_and_filters_before_paging(self):
        ids = {p:[] for p in ("测站","测站备份","","Site","site","%_#&+?'\""," 测站")}
        for i in range(34):
            for project in ids:
                sid = self.store.create_session("l1",project)
                self.store.append_turn(sid,"会话标题","第"+str(i)+"份 A%_ 交接")
                ids[project].append(sid)
        for project, owned in ids.items():
            with self.subTest(project=project):
                first = self.query(project=project,q="a%_",limit=30)
                last = self.query(project=project,q="a%_",limit=30,offset=30)
                self.assertEqual([r["id"] for r in first+last],owned[::-1])
                self.assertTrue(all(r["message_count"]==2 and r["match_id"] and "A%_" in r["match_excerpt"]
                                    for r in first+last))
                self.assertEqual(self.query(project=project,offset=34),[])
                self.assertNotIn("match_id",self.query(project=project,limit=1)[0])
        self.assertEqual(len(self.query(limit=100)),100)
        self.assertEqual(self.query(project="测",q="%_"),[])
        self.assertEqual(self.query(project="测站",q="测站备份"),[])
        self.assertFalse(self.backend.starts)

    def test_directory_collation_cursor_counts_privacy_and_live_changes(self):
        projects = ["","%_","All","all","全部项目","未分项目","测站","测站备份","🌱"*80]
        created = [self.store.create_session("l2",p) for p in projects]
        self.store.remember("记忆","资料", project="只有记忆")
        self.other.create_session("l2","另一人的独立项目")
        self.other.create_session("l1","测站")
        self.accounts.configure("甲", models="none")
        first = self.query("/api/projects",limit=1)
        self.assertEqual(first,[{"project":"","session_count":1}])
        rows = first[:]
        while page := self.query("/api/projects",limit=3,after=rows[-1]["project"]):
            rows += page
        self.assertEqual(rows,[{"project":p,"session_count":1} for p in sorted(projects)])
        new = self.store.create_session("l3","测站")
        counts = {r["project"]:r["session_count"] for r in self.query("/api/projects")}
        self.assertEqual(counts["测站"],2)
        self.store.delete_session(new)
        self.store.delete_session(created[projects.index("测站")])
        self.assertNotIn("测站",[r["project"] for r in self.query("/api/projects")])
        for path,params in (("/api/projects",{"after":"超"*81}),("/api/projects",{"limit":201}),
                            ("/api/sessions",{"project":"超"*81})):
            self.assertEqual(self.client.get(path,headers=self.auth,params=params).status_code,422)
        for path in ("/api/projects","/api/sessions?project="):
            self.assertEqual(self.client.get(path).status_code,401)
        self.assertEqual(self.client.get("/api/projects",headers=self.peer).json(),
                         [{"project":"另一人的独立项目","session_count":1},{"project":"测站","session_count":1}])
        self.assertFalse(self.backend.starts)

    def test_legacy_empty_projects_and_stable_order_for_equal_timestamps(self):
        path = self.root/"legacy.sqlite"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY,tier TEXT,title TEXT,created_at TEXT,updated_at TEXT)")
            db.executemany("INSERT INTO sessions VALUES (?,'l1','旧记录','a','a')",[(str(i),) for i in range(4)])
        store = ConversationStore(path)
        self.assertEqual(store.projects(10),[{"project":"","session_count":4}])
        self.assertEqual([r["id"] for r in store.search_sessions("旧",2,1,"")],["2","1"])
        self.assertEqual(store.list_sessions(2,1,""),store.list_sessions(2,1))
        with sqlite3.connect(path) as db:
            self.assertIn("sessions_by_project",[r[1] for r in db.execute("PRAGMA index_list(sessions)")])

    def test_committed_catalogue_is_readable_during_a_remote_write_transaction(self):
        sid = self.store.create_session("l1","公开给本账号")
        with sqlite3.connect(self.store.path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE sessions SET project='新范围' WHERE id=?",(sid,))
            self.assertEqual(self.query("/api/projects"),[{"project":"公开给本账号","session_count":1}])
            self.assertEqual(self.query(project="新范围"),[])
        self.assertEqual(self.query("/api/projects"),[{"project":"新范围","session_count":1}])
        self.assertEqual(self.query(project="新范围")[0]["id"],sid)
