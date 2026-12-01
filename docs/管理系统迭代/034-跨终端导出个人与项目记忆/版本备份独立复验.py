"""Recover manager-v1.10.0 from a self-contained bundle and test its three release rounds."""
import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def verify(bundle):
    bundle = bundle.resolve(strict=True)
    with bundle.open("rb") as file:
        print("SHA-256", hashlib.file_digest(file, "sha256").hexdigest(), flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        empty, clone = Path(tmp) / "empty.git", Path(tmp) / "restored"
        subprocess.run(["git", "init", "--quiet", "--bare", empty], check=True)
        subprocess.run(["git", "-C", empty, "bundle", "verify", bundle], check=True)
        subprocess.run(["git", "clone", "--quiet", "--branch", "main", bundle, clone], check=True)
        def git(*args):
            return subprocess.check_output(["git", "-C", clone, *args], text=True).strip()
        tag = "manager-v1.10.0"
        assert git("cat-file", "-t", tag) == "tag" and git("rev-parse", "HEAD") == git("rev-parse", tag + "^{commit}")
        assert set(git("tag", "--list", "manager-v1.*").splitlines()) >= {f"manager-v1.{n}.0" for n in range(11)}
        git("fsck", "--full", "--no-dangling")
        print("独立克隆的 main 与标签指向", git("rev-parse", "HEAD"), flush=True)
        env = {**os.environ, "PYTHONPATH": str(clone / "src"), "HF_HUB_OFFLINE": "1"}
        subprocess.run([clone / "scripts/test"], env=env, cwd=clone, check=True)
        rounds = clone / "docs/管理系统迭代"
        for file in ("032-查看个人推理用量/双账号并发与旧库升级.py",
                     "033-本机管理员只读用量汇总/旧版共存与批量查询验收.py",
                     "034-跨终端导出个人与项目记忆/浏览器与设备终端下载.py",
                     "034-跨终端导出个人与项目记忆/离线双模型与记忆恢复.py"):
            print("独立复验", file, flush=True)
            subprocess.run([sys.executable, "-u", rounds / file], cwd=clone, env=env, check=True)
        assert not git("status", "--porcelain")
        print("恢复副本完整性、全量回归、24 设备用量记账、管理员旧库汇总、浏览器下载和真实离线双模型均通过。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    verify(parser.parse_args().bundle)
