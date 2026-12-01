"""Measure authenticated HTTP/CLI reads during real SQLite transactions, using isolated accounts."""
import argparse
import json
import os
import runpy
import sqlite3
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("version", choices=["baseline", "fixed"])
    args = parser.parse_args()
    baseline = args.version == "baseline"
    rounds = Path(__file__).resolve().parents[1]
    gateway = runpy.run_path(str(rounds/"010-工作区备份与恢复/在线恢复验收.py"))["gateway"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        accounts = Accounts(root / "manager")
        owner = accounts.issue("甲")
        peer = accounts.issue("乙")
        store = accounts.workspace(accounts.lookup(owner))
        sid = store.create_session("l1", "观测")
        store.append_turn(sid, "既有问题", "已提交回答")
        store.remember("测站", "北站", "观测")
        foreign = accounts.workspace(accounts.lookup(peer))
        other = foreign.create_session("l2")
        foreign.append_turn(other, "私有", "仅乙可见")
        env = {**os.environ, "QWEN_MANAGER_HOME":str(accounts.root), "QWEN_MANAGER_TOKEN": owner}
        with gateway(env) as api:
            cli = [REPO_ROOT/"scripts/qwen-remote", "--url", str(api.base_url), "--json", "history", sid]
            route = "/api/sessions/" + sid
            endpoints = {"list":"/api/sessions", "search":"/api/sessions?q=既有", "incremental":route,
                         "page":route + "/history", "export":route + "/export?format=json",
                         "memory":"/api/memories?project=观测"}
            # Prime normal HTTP connections and ensure the two private workspaces are current.
            for token in (owner, peer):
                api.get("/api/sessions", headers={"Authorization":"Bearer "+token}).raise_for_status()
            def read(name, url, token=owner):
                start = time.perf_counter()
                if name == "cli":
                    result = subprocess.run(cli, capture_output=True, text=True, env=env, timeout=15)
                    status = 200 if result.returncode == 0 else 500 if "HTTP 500" in result.stderr else 0
                    data = json.loads(result.stdout) if status == 200 else None
                else:
                    response = api.get(url, headers={"Authorization": "Bearer " + token})
                    status = response.status_code
                    data = response.json() if status == 200 else None
                return name, status, round((time.perf_counter()-start)*1000, 2), data

            for finish in (["rollback"] if baseline else ["rollback", "commit"]):
                with closing(sqlite3.connect(store.path)) as writer, ThreadPoolExecutor(max_workers=10) as pool:
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute("UPDATE project_memories SET value='南站' WHERE project='观测'")
                    writer.executemany("INSERT INTO messages(session_id,role,content,created_at) VALUES (?,?,?,?)",
                                       [(sid,"user","正在写入","now"),(sid,"assistant","新答复","now")])
                    work = [pool.submit(read, name, url) for name,url in endpoints.items()]
                    work.extend([pool.submit(read, "cli", None), pool.submit(read, "peer", "/api/sessions", peer),
                                 pool.submit(read, "health", "/health")])
                    for job in work:
                        name, status, ms, data = job.result(timeout=18)
                        print(f"{finish} {name:<12} HTTP {status}  {ms:.2f} ms", flush=True)
                        if name == "health":
                            assert status == 200 and data["status"] == "ok"
                        elif name == "peer":
                            assert status == 200 and [r["id"] for r in data] == [other]
                        elif baseline:
                            assert status == 500, (name, status)
                        else:
                            assert status == 200 and writer.in_transaction
                            if name in ("list", "search"):
                                assert len(data) == 1 and data[0]["id"] == sid and data[0]["message_count"] == 2
                            elif name == "memory":
                                assert [(r["key"],r["value"]) for r in data] == [("测站","北站")]
                            else:
                                rows = data if name == "cli" else data["messages"]
                                assert [r["content"] for r in rows] == ["既有问题","已提交回答"]
                    if finish == "commit":
                        writer.commit()
                    else:
                        writer.rollback()
                n = 4 if finish == "commit" else 2
                expected = "南站" if finish == "commit" else "北站"
                assert len(read("page", route+"/history")[3]["messages"]) == n
                assert read("memory", endpoints["memory"])[3][0]["value"] == expected
                assert api.get(route, headers={"Authorization":"Bearer "+peer}).status_code == 404
            print("写事务收尾后历史与记忆可见性相符；另一个测试账号只能读自己的会话。")
        print("测试网关和后台端口已释放。")


if __name__ == "__main__":
    main()
