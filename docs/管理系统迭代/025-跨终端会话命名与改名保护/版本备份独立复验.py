"""Verify the v1.7 bundle from a fresh clone and exercise the three delivered rounds."""
import argparse
import hashlib
import os
import subprocess
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle",type=Path)
    bundle = parser.parse_args().bundle.resolve(strict=True)
    with bundle.open("rb") as stream:
        print("SHA-256",hashlib.file_digest(stream,"sha256").hexdigest(),flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bare = root/"empty.git"
        clone = root/"restored"
        subprocess.run(["git","init","--bare","--quiet",bare], check=True)
        subprocess.run(["git","-C",bare,"bundle","verify",bundle],check=True)
        subprocess.run(["git","clone","--quiet","-b","main",bundle,clone],check=True)
        def git(*args):
            return subprocess.check_output(["git",*args],cwd=clone,text=True).strip()
        git("fsck","--full","--no-dangling")
        tag = "manager-v1.7.0"
        assert git("cat-file","-t",tag)=="tag"
        assert git("rev-parse","HEAD")==git("rev-parse",tag+"^{commit}")
        print("独立恢复的主线及带注释标签",git("rev-parse","HEAD"),flush=True)
        env = {**os.environ,"PYTHONPATH":str(clone/"src"),"HF_HUB_OFFLINE":"1"}
        py = "/data/Users/zrh/.envs/envs/vllm/bin/python"
        rounds = clone/"docs/管理系统迭代"
        def run(*args):
            subprocess.run(args,cwd=clone,env=env,check=True)
        run(clone/"scripts/test")
        run(py,"-u",rounds/"023-跨终端撤回个人排队请求/满队列撤回与递补验收.py")
        run("unshare","-n","--","sh","-c",'ip link set lo up && exec "$1" -u "$2"',"sh",py,
            rounds/"024-断点续传与离线权重就绪确认/真实下载客户端回环验收.py")
        run(py,"-u",rounds/"025-跨终端会话命名与改名保护/浏览器与独立终端改名.py")
        run(py,"-u",rounds/"025-跨终端会话命名与改名保护/真实推理期间改名与恢复.py")
        assert not git("status","--porcelain")
        print("独立恢复副本通过完整回归、满队列撤回、实际下载与修复、真实浏览器和恢复后的真实模型续聊。",flush=True)


if __name__ == "__main__":
    main()
