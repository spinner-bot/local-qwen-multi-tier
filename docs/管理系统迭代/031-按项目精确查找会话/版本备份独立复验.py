"""Clone the release bundle on its own and exercise the three published rounds offline."""
import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def verify(bundle):
    bundle = bundle.resolve(strict=True)
    with bundle.open("rb") as source:
        print("SHA-256", hashlib.file_digest(source,"sha256").hexdigest(), flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        empty,clone = Path(tmp)/"empty.git",Path(tmp)/"restored"
        subprocess.run(["git","init","--bare","--quiet",empty],check=True)
        subprocess.run(["git","-C",empty,"bundle","verify",bundle],check=True)
        subprocess.run(["git","clone","--quiet","-b","main",bundle,clone],check=True)
        def git(*args):
            return subprocess.check_output(["git","-C",clone,*args],text=True).strip()
        git("fsck","--full","--no-dangling")
        tag = "manager-v1.9.0"
        assert git("cat-file","-t",tag)=="tag"
        assert git("rev-parse","HEAD")==git("rev-parse",tag+"^{commit}")
        print("恢复后的 main 与版本标签",git("rev-parse","HEAD"),flush=True)
        env = {**os.environ,"PYTHONPATH":str(clone/"src"),"HF_HUB_OFFLINE":"1"}
        subprocess.run([clone/"scripts/test"],env=env,cwd=clone,check=True)
        rounds = clone/"docs/管理系统迭代"
        for file in (
            "029-跨设备删除前核对会话/三十二台设备竞争删除.py",
            "030-从个人导出恢复独立会话/旧版本导出与真实续聊.py",
            "031-按项目精确查找会话/终端跨版本与项目索引实测.py",
            "031-按项目精确查找会话/项目筛选浏览器验收.py",
        ):
            print("独立复验",file,flush=True)
            subprocess.run([sys.executable,"-u",rounds/file],cwd=clone,env=env,check=True)
        assert not git("status","--porcelain")
        print("独立恢复的代码通过全量回归、并发删除、真实离线 4B/9B 续聊、旧版终端与项目筛选、实际 Chromium 交互。工作树干净。")


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle",type=Path)
    verify(parser.parse_args().bundle)
