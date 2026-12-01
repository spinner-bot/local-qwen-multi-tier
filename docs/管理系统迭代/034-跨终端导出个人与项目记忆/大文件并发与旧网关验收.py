"""Hold a TCP download open across edits and check the original and new snapshots against source records."""
import hashlib
import json
import os
import runpy
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path

import httpx
from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT


def main():
    rounds = Path(__file__).resolve().parents[1]
    helpers = runpy.run_path(str(rounds / "010-工作区备份与恢复/在线恢复验收.py"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = {**os.environ, "QWEN_MANAGER_HOME": str(root / "manager")}
        old = root / "previous"
        subprocess.run(["git", "-c", "advice.detachedHead=false", "clone", "--quiet", "--no-hardlinks",
                        "--branch", "manager-v1.9.0", REPO_ROOT, old], check=True)
        old_manager = old / "scripts/qwen-manager"
        master = subprocess.check_output([old_manager, "issue", "迁移用户"], text=True, env=env).strip()
        device = subprocess.check_output([old_manager, "device", "issue", "迁移用户", "平板"], text=True, env=env).strip()
        personal = {"project":"", "key":"个人", "value":"旧值"}
        orphan = {"project":"遗留项目", "key":"原始记忆", "value":"仍然保留"}
        route = "/api/memories/export"
        def cli(api, *args):
            return subprocess.run([REPO_ROOT / "scripts/qwen-remote", "--url", str(api.base_url),
                                   "export-memories", *args], env={**env, "QWEN_MANAGER_TOKEN": device},
                                  capture_output=True, text=True)
        with helpers["gateway"](env, manager=old_manager) as api:
            api.headers["Authorization"] = "Bearer " + master
            for row in (personal, orphan):
                api.put("/api/memories", json=row).raise_for_status()
            assert api.get(route).status_code == 404
            unsupported = cli(api, "--output", root / "old.json")
            assert unsupported.returncode != 0 and "升级网关" in unsupported.stderr
            assert not (root / "old.json").exists()
        print("真实 v1.9.0 网关写入无会话项目和个人记忆，新终端给出升级提示并保留空目标路径。")
        accounts = Accounts(Path(env["QWEN_MANAGER_HOME"]))
        store = accounts.workspace(accounts.lookup(master))
        projects, entries = 1024, 8
        def rows():
            for p in range(projects):
                project = f"P{p:04d}"
                for k in range(entries):
                    yield project, f"K{k}", f"{p}-{k} " + '资料 "引号" 与换行\n🙂' * 85
        with closing(sqlite3.connect(store.path)) as db, db:
            db.executemany("INSERT INTO project_memories VALUES(?,?,?)", rows())
            assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        frozen, updated = root / "snapshot.json", root / "updated.json"
        with helpers["gateway"](env) as api, httpx.Client(trust_env=False) as peer:
            api.headers["Authorization"] = "Bearer " + master
            peer.headers["Authorization"] = "Bearer " + device
            started = time.perf_counter()
            with api.stream("GET", route) as download, frozen.open("wb") as dest:
                download.raise_for_status()
                parts = download.iter_bytes(65536)
                dest.write(next(parts))
                first = time.perf_counter() - started
                changed = time.perf_counter()
                url = str(api.base_url).rstrip("/") + "/api/memories"
                peer.put(url, json={**personal, "value":"新值"}).raise_for_status()
                peer.delete(url, params={"project":"P0000", "key":"K0"}).raise_for_status()
                peer.put(url, json={"project":"新项目", "key":"新增", "value":"提交成功"}).raise_for_status()
                writes = time.perf_counter() - changed
                for part in parts:
                    dest.write(part)
                assert dest.tell() == int(download.headers["Content-Length"])
            elapsed = time.perf_counter() - started
            result = cli(api, "--output", updated)
            assert result.returncode == 0, result.stderr
            assert api.get("/api/status").json()["model"] is None
        old_rows = json.loads(frozen.read_bytes())["memories"]
        new_rows = json.loads(updated.read_bytes())["memories"]
        assert old_rows[0] == personal and old_rows[-1] == orphan
        assert len(old_rows) == projects * entries + 2
        assert all(item == {"project":p, "key":k, "value":v} for item, (p,k,v) in zip(old_rows[1:-1], rows(), strict=True))
        assert old_rows[1]["project"] == "P0000" and old_rows[1]["key"] == "K0"
        added = {"project":"新项目","key":"新增","value":"提交成功"}
        assert new_rows == [{**personal, "value":"新值"}, *old_rows[2:-1], added, orphan]
        with frozen.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        print(f"首个快照 {len(old_rows):,} 条、{frozen.stat().st_size:,} 字节，SHA-256 {digest}。")
        print(f"首个 64 KiB 用时 {first:.3f} 秒。暂停读取并从另一设备更新、删除、新建共 {writes:.3f} 秒。"
              f"含这三笔写入的首次下载耗时 {elapsed:.3f} 秒。")
        print("首个快照每条与初值一致，第二次终端下载逐条反映三笔提交，模型保持待机。")


if __name__ == "__main__":
    main()
