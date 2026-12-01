"""Verify and exercise the released manager from a fresh clone of its standalone Git bundle."""
import argparse
import hashlib
import os
import subprocess
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    bundle = args.bundle.resolve(strict=True)
    print("SHA-256", hashlib.sha256(bundle.read_bytes()).hexdigest(), bundle, flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bare = root / "verify.git"
        subprocess.run(["git", "init", "--quiet", "--bare", bare], check=True)
        subprocess.run(["git", "-C", bare, "bundle", "verify", bundle], check=True)
        clone = root / "restored"
        subprocess.run(["git", "clone", "--quiet", "--branch", "main", bundle, clone], check=True)
        def commit(revision):
            return subprocess.check_output(["git", "rev-parse", revision], cwd=clone, text=True).strip()
        head = commit("HEAD")
        assert head == commit("manager-v1.5.0^{commit}")
        print("恢复副本的 main 与 manager-v1.5.0 指向", head, flush=True)
        subprocess.run(["git", "fsck", "--full", "--no-dangling"], cwd=clone, check=True)
        env = {**os.environ, "PYTHONPATH": str(clone / "src")}
        subprocess.run([clone / "scripts/test"], cwd=clone, env=env, check=True)
        py = "/data/Users/zrh/.envs/envs/vllm/bin/python"
        rounds = clone / "docs/管理系统迭代"
        for script in ("019-个人会话完整导出/浏览器与终端下载验收.py",
                       "019-个人会话完整导出/慢速下载与并发追加验收.py",
                       "018-远程终端流式续聊/真实权重终端续聊.py"):
            subprocess.run([py, "-u", rounds / script], cwd=clone, env=env, check=True)
        print("独立代码恢复副本完成自动化、浏览器实际下载、大文件并发与真实 L1 流式续聊复验。", flush=True)


if __name__ == "__main__":
    main()
