"""Recover v1.6.0 into a temporary clone and exercise it using only that checkout's code."""
import argparse
import hashlib
import os
import subprocess
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    bundle = parser.parse_args().bundle.resolve(strict=True)
    with bundle.open("rb") as handle:
        print("SHA-256", hashlib.file_digest(handle, "sha256").hexdigest(), bundle, flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bare, clone = root / "empty.git", root / "restored"
        subprocess.run(["git", "init", "--bare", "--quiet", bare], check=True)
        subprocess.run(["git", "-C", bare, "bundle", "verify", bundle], check=True)
        subprocess.run(["git", "clone", "--quiet", "-b", "main", bundle, clone], check=True)
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=clone, text=True).strip()
        head = git("rev-parse", "HEAD")
        assert head == git("rev-parse", "manager-v1.6.0^{commit}")
        git("fsck", "--full", "--no-dangling")
        print("独立副本 main 和标签均为", head, flush=True)
        env = {**os.environ, "PYTHONPATH":str(clone / "src"), "HF_HUB_OFFLINE":"1"}
        def run(*cmd):
            subprocess.run(cmd, cwd=clone, env=env, check=True)
        run(clone / "scripts/test")
        py = "/data/Users/zrh/.envs/envs/vllm/bin/python"
        rounds = clone / "docs/管理系统迭代"
        read = rounds / "022-写入期间跨终端读取已提交历史"
        fork = rounds / "021-保留历史的跨模型分支续聊"
        run(py, "-u", read / "并发读取现场验收.py", "fixed")
        run(py, "-u", read / "写请求竞争现场验收.py")
        run(py, "-u", read / "落库时终端断线验收.py")
        run(py, "-u", fork / "浏览器与远程终端验收.py")
        run(py, "-u", fork / "真实模型续聊与恢复.py")
        run(clone / "scripts/verify-models", "--all")
        assert not git("status", "--porcelain")
        print("代码备份恢复、迁移与并发回归、真实浏览器和 L1→L2 恢复后推理均通过。", flush=True)


if __name__ == "__main__":
    main()
