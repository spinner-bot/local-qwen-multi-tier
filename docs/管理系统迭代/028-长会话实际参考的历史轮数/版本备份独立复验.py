"""Verify the v1.8 Git bundle in isolation and exercise all three released rounds on the clone."""
import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main(archive):
    bundle = archive.resolve(strict=True)
    with bundle.open("rb") as file:
        print("SHA-256", hashlib.file_digest(file,"sha256").hexdigest(),flush=True)
    with tempfile.TemporaryDirectory() as temp:
        bare, clone = Path(temp)/"empty.git", Path(temp)/"restored"
        subprocess.run(["git","init","--bare","--quiet",bare],check=True)
        subprocess.run(["git","-C",bare,"bundle","verify",bundle],check=True)
        subprocess.run(["git","clone","--quiet","-b","main",bundle,clone],check=True)
        def git(*args):
            return subprocess.check_output(["git","-C",clone,*args],text=True).strip()
        git("fsck","--full","--no-dangling")
        tag = "manager-v1.8.0"
        assert git("cat-file","-t",tag) == "tag"
        assert git("rev-parse","HEAD") == git("rev-parse",tag+"^{commit}")
        print("恢复出的主线与带注释标签均为",git("rev-parse","HEAD"),flush=True)
        env = {**os.environ,"PYTHONPATH":str(clone/"src"),"HF_HUB_OFFLINE":"1"}
        subprocess.run([clone/"scripts/test"],env=env,cwd=clone,check=True)
        rounds = clone/"docs/管理系统迭代"
        for script in ("026-每台设备独立令牌与撤销/多设备共享额度与并发撤销.py",
                       "027-每轮输出上限与截断提示/浏览器草稿与截断提示.py",
                       "028-长会话实际参考的历史轮数/旧网关回执升级验收.py",
                       "028-长会话实际参考的历史轮数/真实推理与恢复.py"):
            subprocess.run([sys.executable,"-u",rounds/script],env=env,cwd=clone,check=True)
        assert not git("status","--porcelain")
        print("恢复副本通过全量回归、多设备并发与撤销、浏览器丢回执、真实旧版升级和离线 4B/9B。工作树干净。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle",type=Path)
    main(parser.parse_args().bundle)
