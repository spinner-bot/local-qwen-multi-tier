"""While one user's workspace is write-locked, delete it normally via HTTP and read a peer workspace."""
import os
import runpy
import sqlite3
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from local_qwen.accounts import Accounts


def main():
    helper = Path(__file__).resolve().parents[1] / "010-工作区备份与恢复/在线恢复验收.py"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        accounts = Accounts(root / "manager")
        owner, peer = accounts.issue("甲"), accounts.issue("乙")
        a, b = [{"Authorization":"Bearer " + token} for token in (owner, peer)]
        store = accounts.workspace(accounts.lookup(owner))
        sid = store.create_session("l1")
        store.append_turn(sid, "旧问", "旧答")
        other = accounts.workspace(accounts.lookup(peer)).create_session("l2")
        route = "/api/sessions/" + sid
        with runpy.run_path(str(helper))["gateway"]({**os.environ,"QWEN_MANAGER_HOME":str(accounts.root)}) as api:
            with closing(sqlite3.connect(store.path)) as writer, ThreadPoolExecutor(max_workers=2) as pool:
                writer.execute("BEGIN IMMEDIATE")
                start = time.perf_counter()
                deletion = pool.submit(api.delete, route, headers=a)
                memory = pool.submit(api.put, "/api/memories", headers=a, json={"key":"台站","value":"北站"})
                time.sleep(.25)
                probe = time.perf_counter()
                assert api.get("/health").json()["status"] == "ok"
                health_ms = (time.perf_counter()-probe)*1000
                probe = time.perf_counter()
                assert [r["id"] for r in api.get("/api/sessions", headers=b).json()] == [other]
                peer_ms = (time.perf_counter()-probe)*1000
                assert len(api.get(route+"/history", headers=a).json()["messages"]) == 2
                assert not deletion.done() and not memory.done()
                for job in (deletion, memory):
                    response = job.result(timeout=8)
                    assert response.status_code == 503 and response.json()["code"] == "database_busy"
                    assert response.headers["Retry-After"] == "1"
                print(f"持锁期间健康检查 {health_ms:.2f} ms，另一账号读取 {peer_ms:.2f} ms，源会话读到两条已提交消息。")
                print(f"删除和记忆保存均返回 503 / database_busy / Retry-After 1，总等待 {time.perf_counter()-start:.3f} 秒。")
                writer.rollback()
            assert api.get("/api/memories", headers=a).json() == []
            assert api.put("/api/memories", headers=a, json={"key":"台站","value":"北站"}).is_success
            assert api.delete(route, headers=a).status_code == 204
            assert api.get(route, headers=a).status_code == 404
            assert len(api.get("/api/sessions", headers=b).json()) == 1
        print("锁释放后两项写操作重试成功，另一账号的数据完整，隔离网关端口已关闭。")


if __name__ == "__main__":
    main()
