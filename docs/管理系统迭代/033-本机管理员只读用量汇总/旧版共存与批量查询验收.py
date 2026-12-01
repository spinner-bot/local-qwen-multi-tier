"""Exercise the public CLI against an unmodified v1.9 workspace and a year of daily ledgers."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT


OLD_SETUP = """
import os
from pathlib import Path
from local_qwen.accounts import Accounts
registry = Accounts(Path(os.environ["QWEN_MANAGER_HOME"]))
token = registry.issue("legacy")
old = registry.workspace(registry.lookup(token))
session = old.create_session("l1", "保留")
old.append_turn(session, "旧版提问", "旧版回答")
print(old.path)
"""


def fingerprint(path):
    info = path.stat()
    return (info.st_mode, info.st_ctime_ns, info.st_mtime_ns, hashlib.sha256(path.read_bytes()).digest())


def main():
    count = 192
    models = ("l1", "l2", "l3q", "l5")
    sources = ("api", "workspace")
    end = date(2026, 3, 1)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        old = root / "old"
        state = root / "state"
        subprocess.run(["git", "-c", "advice.detachedHead=false", "clone", "--quiet", "--no-hardlinks",
                        "--branch", "manager-v1.9.0", REPO_ROOT, old], check=True)
        env = {**os.environ, "QWEN_MANAGER_HOME": str(state)}
        env.pop("QWEN_MANAGER_TOKEN", None)
        path = Path(subprocess.check_output([sys.executable, "-c", OLD_SETUP], cwd=old,
                                            env={**env, "PYTHONPATH": str(old / "src")}, text=True).strip())
        before = fingerprint(path)
        registry = Accounts(state)
        registry.issue("unused")
        days = [(end - timedelta(days=i)).isoformat() for i in range(366)]
        for i in range(1, count + 1):
            name = f"load-{i:03d}"
            token = registry.issue(name)
            db_path = registry.workspace(registry.lookup(token)).path
            with closing(sqlite3.connect(db_path)) as db, db:
                db.executemany("INSERT INTO daily_usage VALUES (?,?,?,?,?,?,?)",
                               ((day, model, source, i+1, i, 2*i, i)
                                for day in days for model in models for source in sources))
            if i % 3 == 0:
                registry.revoke(name)

        def invoke(*args, code=0):
            started = time.perf_counter()
            result = subprocess.run([REPO_ROOT / "scripts/qwen-manager", "usage", "--json", "--days", "365",
                                     "--through", end.isoformat(), *args], env=env, capture_output=True, text=True)
            elapsed = time.perf_counter() - started
            assert result.returncode == code, (result.returncode, result.stderr)
            return json.loads(result.stdout), elapsed

        def expected(indices, groups):
            measured = sum(indices) * 365 * groups
            return {"requests": measured + len(indices) * 365 * groups, "reported_requests": measured,
                    "prompt_tokens": 2*measured, "completion_tokens": measured, "total_tokens": 3*measured}

        all_users = range(1, count + 1)
        groups = len(models) * len(sources)
        times = []
        for _ in range(3):
            full, elapsed = invoke()
            times.append(round(elapsed, 3))
            assert full["complete"] and full["coverage"] == {"ready": count, "legacy": 1, "no_workspace": 1, "unavailable": 0}
            assert full["totals"] == expected(all_users, groups)
            assert full["by_model"] == [{"model": m, "source": s, **expected(all_users, 1)} for m in models for s in sources]
            for row in full["accounts"]:
                if row["state"] == "ready":
                    i = int(row["name"].split("-")[1])
                    assert row["totals"] == expected([i], groups) and row["enabled"] == (i % 3 != 0)
        selected, elapsed = invoke("--user", "load-126")
        assert len(selected["accounts"]) == 1 and selected["totals"] == expected([126], groups)
        print(f"临时注册表 {count+2} 个账号，写入 {count*366*groups:,} 行，查询含截止日在内的 365 天。")
        print(f"全站查询三次端到端耗时 {times} 秒，指定账号 {elapsed:.3f} 秒；包含 CLI 启动与 JSON 输出。")
        print("全站各账号、8 个模型/入口组合逐一核对：", full["totals"])

        # db_path belongs to the last seeded account, including when its credential is revoked.
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("BEGIN EXCLUSIVE")
            partial, _ = invoke(code=3)
            assert partial["totals"] == expected(range(1, count), groups)
            assert partial["coverage"]["unavailable"] == 1 and not partial["complete"]
            scoped, _ = invoke("--user", "legacy")
            assert scoped["accounts"] == [{"name": "legacy", "state": "legacy", "enabled": True}]
            assert scoped["complete"]
        assert fingerprint(path) == before
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT content FROM messages ORDER BY id").fetchall() == [("旧版提问",), ("旧版回答",)]
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='daily_usage'").fetchone()
        print("隔离一个锁定库后小计精确减少对应账号的用量。v1.9.0 原版数据库文件摘要、权限、时间戳及问答保留。")


if __name__ == "__main__":
    main()
