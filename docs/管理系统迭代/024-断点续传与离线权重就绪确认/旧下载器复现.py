"""Replay the two false-success paths of the original shell command entirely in a temporary tree."""
import os
import subprocess
import tempfile
from pathlib import Path

from local_qwen.config import REPO_ROOT


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    for directory in ("scripts", "config", "models/l1"):
        (root/directory).mkdir(parents=True)
    old = subprocess.check_output(["git", "show", "c3594af:scripts/download-models"], cwd=REPO_ROOT)
    launcher = root/"scripts/download-models"
    launcher.write_bytes(old)
    (root/"config/tiers.env").write_text(f"""
LLM_MODELS='{root}/models'
LLM_RUN='{root}/run'
HF_BIN='{root}/provider'
DOWNLOAD_ORDER=l1
TIER_l1_REPO=fixture/l1
TIER_l1_PATH='{root}/models/l1'
TIER_l1_SIZE_GB=0
""")
    marker = root/"models/l1/.download_complete"
    for provider_code in (7, 0):
        provider = root/"provider"
        provider.write_text(f"#!/bin/sh\nexit {provider_code}\n")
        provider.chmod(0o700)
        result = subprocess.run(["bash", launcher], env=os.environ, capture_output=True, text=True)
        assert result.returncode == 0 and marker.exists() == (provider_code == 0)
        print(f"旧版，供应端退出 {provider_code} 且目录没有模型：命令退出 {result.returncode}，"
              f"完成标记{'存在' if marker.exists() else '缺失'}。")
