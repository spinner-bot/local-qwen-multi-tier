"""Run under an unprivileged UID in a network namespace whose sole interface is down."""
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from local_qwen.config import REPO_ROOT, load_tiers


def main():
    interfaces = json.loads(subprocess.check_output(["ip", "-j", "link"]))
    assert [(link["ifname"], link["operstate"]) for link in interfaces] == [("lo", "DOWN")]
    tiers = load_tiers()
    assert os.geteuid() != 0 and all(not os.access(t.local_path, os.W_OK) for t in tiers.values())
    baseline = {t.name: (t.local_path/".download_complete").stat().st_mtime_ns for t in tiers.values()}
    print("真实模型目录均为当前测试身份只读，网络空间仅有未启用的 lo。", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        trap = root/"unexpected-provider"
        flag = root/"called"
        trap.write_text("#!/bin/sh\ntouch "+shlex.quote(str(flag))+"\nexit 13\n")
        trap.chmod(0o700)
        env = {**os.environ, "HF_BIN": str(trap), "HF_HUB_OFFLINE": "1", "CUDA_VISIBLE_DEVICES": "",
               "LLM_RUN_DIR": str(root/"run"), "PYTHONDONTWRITEBYTECODE": "1"}
        def check(command, *args):
            start = time.monotonic()
            subprocess.run([command, *args], env=env, check=True)
            print(f"{' '.join(args)} 用时 {time.monotonic()-start:.3f} 秒。", flush=True)
            assert not flag.exists()
        check(REPO_ROOT/"scripts/download-models", "--all")

        stage = root/"copy"
        (stage/"scripts").mkdir(parents=True)
        (stage/"config").mkdir()
        (stage/"src").symlink_to(REPO_ROOT/"src", target_is_directory=True)
        launcher = stage/"scripts/download-models"
        shutil.copy2(REPO_ROOT/"scripts/download-models", launcher)
        view = root/"L1 离线副本"
        view.mkdir()
        for path in tiers["l1"].local_path.iterdir():
            if path.name != ".download_complete":
                (view/path.name).symlink_to(path, target_is_directory=path.is_dir())
        original_config = REPO_ROOT/"config/tiers.env"
        (stage/"config/tiers.env").write_text(f"source {shlex.quote(str(original_config))}\n"
                                              f"TIER_l1_PATH={shlex.quote(str(view))}\n")
        marker = view/".download_complete"
        assert not marker.exists()
        check(launcher, "l1")
        assert marker.is_file()
        stamp = marker.stat().st_mtime_ns
        check(launcher, "--deep", "l1")
        assert marker.stat().st_mtime_ns == stamp
        assert baseline == {t.name:(t.local_path/".download_complete").stat().st_mtime_ns for t in tiers.values()}
        print("六套真实标记均保持原修改时间。4B 全部文件经本地摘要核对，副本恢复标记后再次深检成功。"
              "三次操作合计调用下载程序 0 次。", flush=True)


if __name__ == "__main__":
    main()
