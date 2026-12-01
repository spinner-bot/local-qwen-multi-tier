"""Fork a long history via real CLI clients while a SQLite turn is being committed or rolled back."""
import os
import runpy
import sqlite3
import subprocess
import tempfile
import time
from contextlib import ExitStack, closing
from pathlib import Path

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT


def main():
    helper = Path(__file__).resolve().parents[1] / "010-工作区备份与恢复/在线恢复验收.py"
    gateway = runpy.run_path(str(helper))["gateway"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        accounts = Accounts(root / "manager")
        token = accounts.issue("并发分支")
        store = accounts.workspace(accounts.lookup(token))
        source = store.create_session("l1", "现场观测")
        env = {**os.environ, "QWEN_MANAGER_HOME":str(accounts.root), "QWEN_MANAGER_TOKEN":token}
        size = 12000
        insert = "INSERT INTO messages(session_id,role,content,created_at) VALUES (?,?,?,?)"
        def seed():
            for i in range(size):
                yield source, ("user", "assistant")[i % 2], f"{i} " + "观测记录与中文数据🙂\n" * 50, "2026-12-02T00:00:00Z"
        with closing(sqlite3.connect(store.path)) as db:
            db.executemany(insert, seed())
            db.commit()
        with gateway(env) as api:
            api.headers["Authorization"] = "Bearer " + token
            cmd = [REPO_ROOT / "scripts/qwen-remote", "--url", str(api.base_url), "fork", source,
                   "--model", "l2", "--request-key"]
            for commit in (True, False):
                label = "commit" if commit else "rollback"
                with closing(sqlite3.connect(store.path)) as db, ExitStack() as stack:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(insert, (source, "user", "并发问题-" + label, "2026-12-02T01:00:00Z"))
                    start = time.perf_counter()
                    clients = [stack.enter_context(subprocess.Popen([*cmd, label], env=env, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)) for _ in range(4)]
                    time.sleep(.2)
                    assert all(client.poll() is None for client in clients)
                    db.execute(insert, (source, "assistant", "并发回答-" + label, "2026-12-02T01:00:00Z"))
                    if commit:
                        db.commit()
                    else:
                        db.rollback()
                    ids = set()
                    for client in clients:
                        out, err = client.communicate(timeout=30)
                        if client.returncode:
                            raise RuntimeError(err)
                        ids.add(out.strip())
                    elapsed = time.perf_counter() - start
                assert len(ids) == 1
                child, = ids
                with store.transcript(source) as (_, original), store.transcript(child) as (meta, copied):
                    count = 0
                    body_bytes = 0
                    for left, right in zip(original, copied, strict=True):
                        assert left.pop("id") != right.pop("id")
                        if left["role"] == "assistant":
                            assert right.pop("origin_tier") == "l1"
                        assert left == right
                        count += 1
                        body_bytes += len(right["content"].encode())
                    assert count == size + 2 and meta["tier"] == "l2"
                assert store.history(child, 2) == [{"role":"user","content":"并发问题-commit"},
                                                   {"role":"assistant","content":"并发回答-commit"}]
                print(f"{label}: 四个真实 CLI 返回同一个分支；逐条比对 {count} 条、正文 {body_bytes} 字节，"
                      f"共 {elapsed:.3f} 秒（含前置 0.2 秒持锁）。", flush=True)
            assert len(store.list_sessions()) == 3
            store.append_turn(source, "之后追加", "仅在源会话")
            assert store.history(child, 1)[0]["content"] == "并发回答-commit"
            status = api.get("/api/status").json()
            assert status["model"] is None and not status["active"] and not status["waiting"]
        print("两批次得到两个独立分支，提交问答两条一起复制，回滚问答均未出现。保持待机，临时服务已退出。")


if __name__ == "__main__":
    main()
