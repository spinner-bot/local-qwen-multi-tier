import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app
from local_qwen.store import ConversationStore, TitleChanged
from test_scheduler import FakeBackend


class RenameStorageTests(unittest.TestCase):
    def test_parallel_editors_and_turn_preserve_exactly_one_title(self):
        with tempfile.TemporaryDirectory() as root, ThreadPoolExecutor(max_workers=9) as pool:
            store = ConversationStore(Path(root)/"history.sqlite")
            for n in range(5):
                sid = store.create_session("l1")
                store.append_turn(sid, "自动标题", "第一轮")
                start = threading.Barrier(9)
                def edit(title):
                    start.wait(timeout=5)
                    try:
                        return store.rename_session(sid,title,"自动标题")["title"]
                    except TitleChanged as exc:
                        return exc
                def append():
                    start.wait(timeout=5)
                    store.append_turn(sid,"新消息","新回答",request_key="again",fingerprint="saved")
                edits = [pool.submit(edit, f"工作记录 {n}/{i}") for i in range(8)]
                turn = pool.submit(append)
                results = [job.result(10) for job in edits]
                turn.result(10)
                winner, = [s for s in results if isinstance(s,str)]
                self.assertEqual([exc.current for exc in results if isinstance(exc,TitleChanged)], [winner]*7)
                self.assertEqual(store.session(sid)["title"],winner)
                self.assertEqual(store.receipt(sid,"again")["content"],"新回答")
                self.assertEqual(len(store.history(sid)),4)

    def test_racing_first_turn_never_overwrites_an_acknowledged_title(self):
        with tempfile.TemporaryDirectory() as root, ThreadPoolExecutor(max_workers=2) as pool:
            store = ConversationStore(Path(root)/"history.sqlite")
            for n in range(24):
                sid = store.create_session("l1")
                start = threading.Barrier(2)
                def append():
                    start.wait(timeout=5)
                    store.append_turn(sid,"第一问","第一答")
                turn = pool.submit(append)
                start.wait(timeout=5)
                title = f"表单 {n}"
                try:
                    store.rename_session(sid,title,"")
                except TitleChanged as exc:
                    self.assertEqual(exc.current,"第一问")
                    store.rename_session(sid,title,exc.current)
                turn.result(5)
                self.assertEqual(store.session(sid)["title"],title)
                self.assertEqual(len(store.history(sid)),2)


class RenameAPITests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.accounts = Accounts(Path(folder.name))
        owner = self.accounts.issue("甲")
        self.a = {"Authorization":"Bearer "+owner}
        self.b = {"Authorization":"Bearer "+self.accounts.issue("乙")}
        self.store = self.accounts.workspace(self.accounts.lookup(owner))
        self.engine = FakeBackend()
        self.api = self.enterContext(TestClient(create_app(self.accounts,self.engine)))
        self.sid = self.store.create_session("l1","会议")
        self.route = "/api/sessions/"+self.sid

    def rename(self, title, old):
        return self.api.patch(self.route,headers=self.a,json={"title":title,"expected_title":old})

    def test_title_only_changes_metadata_and_is_visible_to_every_reader(self):
        self.store.append_turn(self.sid,"第一问","第一答",request_key="saved",fingerprint="old")
        more_recent = self.store.create_session("l2")
        self.store.remember("地方","北站", project="会议")
        before = self.api.get(self.route+"/export?format=json",headers=self.a).json()
        self.accounts.configure("甲",models="none")
        name = "阶段报告 <已核> 50%_🧭"
        response = self.rename("  "+name+"  ","第一问")
        self.assertEqual(response.json(),{"id":self.sid,"title":name})
        self.assertEqual(response.headers["Cache-Control"],"private, no-store")
        for suffix in ("", "/history"):
            self.assertEqual(self.api.get(self.route+suffix,headers=self.a).json()["title"],name)
        head = self.api.get("/api/status",params={"session_id":self.sid},headers=self.a).json()["session"]
        self.assertEqual(head["title"], name)
        result = self.api.get("/api/sessions",params={"q":"50%_🧭"},headers=self.a).json()
        self.assertEqual([s["id"] for s in result],[self.sid])
        self.assertIsNone(result[0]["match_id"])
        archive = self.api.get(self.route+"/export?format=json",headers=self.a).json()
        self.assertEqual(archive, {**before,"session":{**before["session"],"title":name}})
        self.assertTrue(self.api.get(self.route+"/export",headers=self.a).text.startswith(name+"\n"))
        self.assertEqual([r["id"] for r in self.store.list_sessions()], [more_recent,self.sid])
        self.assertEqual(self.store.memories("会议")[0]["value"],"北站")
        self.assertEqual(self.store.receipt(self.sid,"saved")["fingerprint"],"old")
        self.assertEqual(self.engine.starts,[])

    def test_retry_of_committed_target_conflict_resolution_and_foreign_ids(self):
        self.assertEqual(self.rename("值班","").status_code,200)
        self.assertEqual(self.rename("值班","").status_code,200)
        conflict = self.rename("我的草稿","")
        self.assertEqual((conflict.status_code,conflict.json()["code"],conflict.json()["current_title"]),
                         (412,"title_changed","值班"))
        self.assertEqual(conflict.headers["Cache-Control"],"private, no-store")
        self.assertEqual(self.rename("交接","值班").status_code,200)
        conflict = self.rename("我的草稿","值班")
        self.assertEqual((conflict.status_code,conflict.json()["current_title"]),(412,"交接"))
        self.assertEqual(self.rename("我的草稿","交接").status_code,200)
        body = {"title":"我的草稿","expected_title":"交接"}
        foreign = self.api.patch(self.route,json=body,headers=self.b)
        missing = self.api.patch("/api/sessions/missing",json=body,headers=self.b)
        self.assertEqual(foreign.status_code,404)
        self.assertEqual((foreign.status_code,foreign.json()),(missing.status_code,missing.json()))
        self.assertNotIn("我的草稿",foreign.text)
        self.assertEqual(self.api.patch(self.route,json=body).status_code,401)
        self.store.delete_session(self.sid)
        self.assertEqual(self.rename("我的草稿","交接").status_code,404)

    def test_single_line_unicode_length_and_required_precondition(self):
        for invalid in (" ","x"*101,"a\nb","a\x00b","a\x7fb","a\u2028b","a\u2029b"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.rename(invalid,"").status_code,422)
        self.assertEqual(self.api.patch(self.route,headers=self.a,json={"title":"新"}).status_code,422)
        self.assertEqual(self.api.patch(self.route,headers=self.a,json={"title":"新","expected_title":"",
                                                                       "tier":"l5"}).status_code,422)
        name = "🌿"*100
        self.assertEqual(self.rename(name,"").json()["title"],name)
        self.store.append_turn(self.sid,"自动标题候选","你好")
        self.assertEqual(self.store.session(self.sid)["title"],name)
        branch, _ = self.store.fork_session(self.sid,"l2")
        self.assertEqual(branch["title"],name)
        self.store.rename_session(branch["id"],"自己的分支",name)
        self.assertEqual(self.store.session(self.sid)["title"],name)
