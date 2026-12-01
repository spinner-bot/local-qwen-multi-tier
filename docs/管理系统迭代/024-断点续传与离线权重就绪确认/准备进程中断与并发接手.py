"""Terminate a fixture's preparation supervisor mid-download and race seven new terminals."""
import json
import os
import runpy
import signal
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path

from local_qwen.config import REPO_ROOT


def children(pid):
    path = Path(f"/proc/{pid}/task/{pid}/children")
    return [int(s) for s in path.read_text().split()] if path.exists() else []


def main():
    fixture = runpy.run_path(str(REPO_ROOT/"tests/test_prepare_models.py"))["PrepareModelTests"]()
    fixture.setUp()
    try:
        marker = fixture.root/"l1/.download_complete"
        release = fixture.root/"release"
        with ExitStack() as stack:
            def start():
                return stack.enter_context(subprocess.Popen([fixture.launcher,"l1"],
                    env={**fixture.env,"PROVIDER_L1":"pause"},stdout=subprocess.PIPE,stderr=subprocess.STDOUT))
            first = start()
            try:
                for _ in range(300):
                    if (fixture.root/"calls").exists():
                        break
                    time.sleep(.01)
                assert len(fixture.calls()) == 1
                # Only direct children of this temporary launcher's PID are eligible.
                worker, = [pid for pid in children(first.pid)
                           if b"local_qwen.prepare_model" in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")]
                assert children(worker) and not marker.exists()
                os.kill(worker, signal.SIGKILL)
                peers = [start() for _ in range(7)]
                time.sleep(.5)
                assert len(fixture.calls()) == 1 and not marker.exists() and all(p.poll() is None for p in peers)
            finally:
                release.touch()
            first.communicate(timeout=15)
            assert first.returncode == 137
            for p in peers:
                log = p.communicate(timeout=15)[0]
                assert p.returncode == 0, log
            assert len(fixture.calls()) == 1 and marker.is_file()
            result = subprocess.run([fixture.launcher,"--deep","l1"],env=fixture.env,
                                    text=True,capture_output=True,check=True)
            assert "离线核对摘要" in result.stdout and len(fixture.calls()) == 1
            print(json.dumps({"准备进程退出码":first.returncode,"接手终端":len(peers),
                              "接手成功":sum(p.returncode==0 for p in peers),"总下载次数":len(fixture.calls()),
                              "下载期间完成标记":False,"最终逐字节核验":"通过"},ensure_ascii=False))
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    main()
