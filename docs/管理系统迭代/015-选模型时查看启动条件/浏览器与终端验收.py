"""Inspect real local snapshots in Chromium and the standalone CLI, with an isolated chat fixture."""
import base64
import json
import os
import runpy
import subprocess
from pathlib import Path

from local_qwen.config import REPO_ROOT


def verify(tab, accounts, token, url):
    env = {**os.environ, "QWEN_MANAGER_TOKEN": token}
    cli = [REPO_ROOT / "scripts/qwen-remote", "--url", url]
    def call(*args):
        return subprocess.check_output([*cli, *args], env=env, text=True)

    basic = json.loads(call("--json", "models"))
    assert len(basic) == 6 and all(item["object"] == "model" for item in basic)
    records = json.loads(call("--json", "models", "--details"))["data"]
    assert [row["id"] for row in records] == [model["id"] for model in basic]
    assert all(row["weights"] == "ready" for row in records)
    assert "同组 4 卡" in call("models", "--details")

    tab.js("el('model').value='l3q'; el('model-details').open=true")
    tab.wait("el('model-info').textContent.includes('Qwen3.5-27B') && !el('model-details').hasAttribute('aria-busy')")
    assert tab.js("el('model-info').textContent.includes('同组 2 卡') && el('model-info').textContent.includes('权重已备齐')")
    tab.js("el('model').value='l5'; el('model').dispatchEvent(new Event('change'))")
    tab.wait("el('model-info').textContent.includes('同组 4 卡')")
    if os.environ.get("QWEN_CATALOGUE_SCREENSHOT"):
        shot = tab.call("Page.captureScreenshot", format="png")
        Path(os.environ["QWEN_CATALOGUE_SCREENSHOT"]).write_bytes(base64.b64decode(shot["data"]))
    tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
    tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390")
    print("网页和独立终端均读到六套本地权重。切换 L3Q 与 L5 可见同组卡数 2、4；展开详情后窄屏无横向溢出。")

    accounts.configure("林", models="l2")
    tab.js("el('model-refresh').click()")
    tab.wait("el('model').options.length===1 && el('model').value==='l2' && el('model-info').textContent.includes('Qwen3.5-9B')")
    assert [row["id"] for row in json.loads(call("--json", "models", "--details"))["data"]] == ["l2"]
    accounts.configure("林", models="none")
    tab.js("el('model-refresh').click()")
    tab.wait("el('model-info').textContent==='尚未分配模型' && el('create').querySelector('button').disabled")
    assert "尚未分配模型" in call("models", "--details")
    assert tab.js("el('messages').children.length>0")
    print("管理员先收紧到 L2、再移除全部层级，网页和终端随刷新分别生效。已有会话仍可阅读。")


if __name__ == "__main__":
    helper = Path(__file__).resolve().parents[1] / "003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
