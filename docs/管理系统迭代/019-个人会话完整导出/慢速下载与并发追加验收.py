"""Append a real SQLite turn while a large gateway download is paused at its first block."""
import json
import os
import runpy
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT


def main():
    helper = Path(__file__).resolve().parents[1] / "010-工作区备份与恢复/在线恢复验收.py"
    gateway = runpy.run_path(str(helper))["gateway"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        accounts = Accounts(root / "manager")
        token = accounts.issue("下载验收")
        store = accounts.workspace(accounts.lookup(token))
        sid = store.create_session("l1", "观测")
        size = 12000
        def messages():
            for index in range(size):
                role = "user" if index % 2 == 0 else "assistant"
                text = f"{index} " + "观测记录 · 文本与数值 0123456789\n" * 40
                yield sid, role, text, "2026-12-02T00:00:00+00:00"
        with sqlite3.connect(store.path) as db:
            db.executemany("INSERT INTO messages(session_id,role,content,created_at) VALUES (?,?,?,?)", messages())
        env = {**os.environ, "QWEN_MANAGER_HOME":str(accounts.root)}
        old = root / "old.json"
        fresh = root / "fresh.json"
        with gateway(env) as client:
            client.headers["Authorization"] = "Bearer " + token
            start = time.perf_counter()
            with client.stream("GET", f"/api/sessions/{sid}/export?format=json") as download, old.open("wb") as out:
                download.raise_for_status()
                chunks = download.iter_bytes(65536)
                out.write(next(chunks))
                first = time.perf_counter() - start
                write_start = time.perf_counter()
                store.append_turn(sid, "传输中追加", "已落库")
                write_elapsed = time.perf_counter() - write_start
                for chunk in chunks:
                    out.write(chunk)
                assert out.tell() == int(download.headers["Content-Length"])
            elapsed = time.perf_counter() - start
            subprocess.run([REPO_ROOT/"scripts/qwen-remote", "--url", str(client.base_url), "--json",
                            "export", sid, "--output", fresh], env={**env,"QWEN_MANAGER_TOKEN":token},
                           capture_output=True, check=True)
            old_rows = json.loads(old.read_bytes())["messages"]
            new_rows = json.loads(fresh.read_bytes())["messages"]
            assert len(old_rows) == size and old_rows == new_rows[:-2]
            assert [r["content"] for r in new_rows[-2:]] == ["传输中追加", "已落库"]
            state = client.get("/api/status").json()
            assert state["model"] is None and not state["active"] and not state["waiting"]
        print(f"首次 HTTP 下载 {len(old_rows)} 条，{old.stat().st_size} 字节，首个 64 KiB 用时 {first:.3f} 秒，"
              f"整次读取耗时 {elapsed:.3f} 秒。")
        print(f"暂停读取后追加两条消息耗时 {write_elapsed:.4f} 秒。随后 CLI 下载 {len(new_rows)} 条，"
              "新增问答完整，之前的消息逐条一致。")
        print("导出期间网关保持待机。隔离测试服务已退出，端口已释放。")


if __name__ == "__main__":
    main()
