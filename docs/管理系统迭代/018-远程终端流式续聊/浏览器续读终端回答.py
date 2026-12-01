"""Confirm that the open workbench follows a turn committed by an independent streaming terminal."""
import json
import os
import runpy
import subprocess
from pathlib import Path

from local_qwen.config import REPO_ROOT


def verify(tab, accounts, token, url):
    cli = [REPO_ROOT / "scripts/qwen-remote", "--url", url]
    env = {**os.environ, "QWEN_MANAGER_TOKEN":token}
    session = tab.js("state.session.id")
    before = tab.js("el('messages').children.length")
    question = "从终端流式续聊并在网页核对"
    args = ["chat", "--session", session, "--prompt", question, "--request-key", "terminal-browser-check"]
    first = subprocess.run([*cli, *args, "--stream"], env=env, capture_output=True, text=True, check=True)
    assert first.stdout == "观测记录已整理。\n", first.stdout
    tab.wait("el('messages').children.length===" + str(before + 2))
    tab.wait("el('messages').textContent.includes(" + json.dumps(question) + ")")
    replay = json.loads(subprocess.check_output([*cli, "--json", *args, "--no-stream"], env=env))
    assert replay["content"] == first.stdout.rstrip("\n")
    history = json.loads(subprocess.check_output([*cli, "--json", "history", session], env=env))
    assert [r["content"] for r in history].count(question) == 1
    assert len(history) == before + 2
    print("独立终端逐段续聊完成，已打开的真实浏览器自动补读一轮；同键整段重放后两端仍只有一份回答。")


if __name__ == "__main__":
    helper = Path(__file__).resolve().parents[1] / "003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
