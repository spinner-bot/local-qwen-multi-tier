"""Time the actual store queries and drive old/new loopback gateways with standalone clients."""
import json
import os
import runpy
import sqlite3
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter
from unittest.mock import patch

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT


def measure(store, target):
    with sqlite3.connect(store.path) as db:
        def explain(call):
            statements = []
            connect = store._connect
            @contextmanager
            def trace():
                with connect() as instrumented:
                    instrumented.set_trace_callback(statements.append)
                    yield instrumented
            with patch.object(store,"_connect",trace):
                call()
            select = next(s for s in statements if s.startswith("SELECT"))
            return [r[3] for r in db.execute("EXPLAIN QUERY PLAN "+select)]

        def search(project):
            return store.search_sessions("查无此文",30,0,project)
        plans = explain(lambda:search(target))
        assert any("SEARCH s USING INDEX sessions_by_project (project=?)" in p for p in plans),plans
        assert not any("TEMP B-TREE FOR ORDER BY" in p for p in plans),plans
        print("限定项目的查询计划",plans)
        for label,project in (("所有项目",None),("指定项目",target)):
            samples = []
            for _ in range(12):
                start = perf_counter()
                assert not search(project)
                samples.append((perf_counter()-start)*1000)
            warm = samples[1:]
            p95 = quantiles(warm,n=20,method="inclusive")[18]
            print(f"{label}搜索未命中正文，首次 {samples[0]:.2f} ms，后续 11 次中位数 {median(warm):.2f} ms，P95 {p95:.2f} ms。")


def main():
    rounds = Path(__file__).resolve().parents[1]
    admin = runpy.run_path(str(rounds/"010-工作区备份与恢复/在线恢复验收.py"))
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        old = root/"old"
        subprocess.run(["git","clone","--quiet","--no-hardlinks","--branch","manager-v1.8.0",
                        "-c","advice.detachedHead=false",REPO_ROOT,old],check=True)
        env = {**os.environ,"QWEN_MANAGER_HOME":str(root/"state")}
        accounts = Accounts(root/"state")
        a,b = [accounts.issue(name) for name in ("甲","乙")]
        phone = accounts.issue_device("甲","移动端")
        store = accounts.workspace(accounts.lookup(a))
        other = accounts.workspace(accounts.lookup(b))
        target = "测站 #&+%_"
        other.create_session("l2",target)
        other.create_session("l2","乙的项目")
        nprojects,per_project,pairs = 120,110,6
        names = ["",target,target+"备份"]+[f"项目{i:03}" for i in range(nprojects-3)]
        with sqlite3.connect(store.path) as db:
            for i in range(nprojects*per_project):
                sid, stamp = str(i),f"{i:08}"
                db.execute("INSERT INTO sessions(id,tier,title,project,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                           (sid,"l1","交接 "+sid,names[i%nprojects],stamp,stamp))
                db.executemany("INSERT INTO messages(session_id,role,content,created_at) VALUES(?,?,?,?)",
                               ((sid,role,("当班原文 %_ " if role=="assistant" else "常规问题 ")+str(j),stamp)
                                for j in range(pairs) for role in ("user","assistant")))
        print(f"个人临时工作区 {nprojects} 个项目范围、{nprojects*per_project:,} 个会话、{nprojects*per_project*pairs*2:,} 条消息。")
        measure(store,target)

        def run(api,token,*args,ok=True,client=REPO_ROOT):
            result = subprocess.run([client/"scripts/qwen-remote","--url",str(api.base_url),"--json",*args],
                                    capture_output=True,text=True,env={**env,"QWEN_MANAGER_TOKEN":token},timeout=45)
            if ok:
                assert result.returncode==0,result.stderr
                return json.loads(result.stdout)
            assert result.returncode!=0 and not result.stdout
            return result.stderr

        with admin["gateway"](env,manager=old/"scripts/qwen-manager") as api:
            assert "未确认项目筛选" in run(api,a,"sessions","--project",target,ok=False)
            assert "未确认项目筛选" in run(api,a,"sessions","--project","",ok=False)
            assert len(run(api,a,"sessions"))==100
            print("新终端连接实际 v1.8.0 网关，项目筛选明确失败，标准输出为空；原有列表命令仍可用。")
        accounts.configure("甲",models="none")
        with admin["gateway"](env) as api:
            api.headers["Authorization"]="Bearer "+phone
            groups = run(api,phone,"projects")
            assert len(groups)==100
            groups += run(api,a,"projects","--after",groups[-1]["project"])
            assert groups==[{"project":name,"session_count":per_project} for name in sorted(names)]
            assert run(api,phone,"projects","--after","","--limit","1")==groups[1:2]
            flags = ("sessions","--project",target,"--search","%_")
            rows = run(api,phone,*flags)+run(api,a,*flags,"--offset","100")
            expected = list(range(1,nprojects*per_project,nprojects))[::-1]
            assert [r["id"] for r in rows]==list(map(str,expected))
            assert all(r["project"]==target and "%_" in r["match_excerpt"] for r in rows)
            assert all(r["project"]=="" for r in run(api,a,"sessions","--project",""))
            assert len(run(api,b,"sessions","--project",target))==1
            assert len(run(api,a,"sessions",client=old))==100
            assert api.get("/api/status").json()["model"] is None
            admin["command"](env,"backup",root/"state.zip")
            print("双设备 CLI 逐页读出全部 120 个范围；关键词与特殊字符项目组合筛选的 110 个编号、顺序与摘要全量吻合。旧客户端可直连新版，未授权模型的账号可查历史。")
        env["QWEN_MANAGER_HOME"] = admin["command"](env,"restore",root/"state.zip","--into",root)
        fresh = admin["command"](env,"rotate","甲")
        with admin["gateway"](env) as api:
            assert "401" in run(api,phone,"projects",ok=False)
            assert run(api,fresh,*flags,"--offset","100")==rows[100:]
            assert run(api,fresh,"projects","--limit","1")==groups[:1]
            print("工作区异位恢复后旧凭证收到 401，换发令牌得到相同的项目目录和末页。")


if __name__=="__main__":
    main()
