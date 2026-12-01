"""Use actual Chromium and CLI over TCP, with one intentionally lost fork response."""
import base64
import json
import os
import runpy
import subprocess
from pathlib import Path

from local_qwen.config import REPO_ROOT


def verify(tab, accounts, token, url):
    source = tab.js("state.session.id")
    user = accounts.lookup(token)
    store = accounts.workspace(user)
    accounts.configure(user.name, models="l1,l2")
    for n in range(70):
        store.append_turn(source, f"原始资料 {n}", f"观察 {n}")
    tab.js("el('sessions').querySelector('button').click()")
    tab.wait("!state.busy && el('messages').children.length===40")
    tab.js("el('prompt').value='请从另一角度复核这些资料'")
    tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
    tab.js("el('open-fork').click()")
    tab.wait("el('fork-dialog').open && !state.busy && document.activeElement===el('fork-model')")
    assert tab.js("Array.from(el('fork-model').options, o=>o.value)") == ["l1", "l2"]
    assert tab.js("el('fork-model').value") == "l2"
    assert "Qwen3.5-9B" in tab.js("el('fork-model').selectedOptions[0].text")
    tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390 && "
             "el('fork-dialog').getBoundingClientRect().right<=390")
    if os.environ.get("QWEN_FORK_SCREENSHOT"):
        shot = tab.call("Page.captureScreenshot", format="png")
        Path(os.environ["QWEN_FORK_SCREENSHOT"]).write_bytes(base64.b64decode(shot["data"]))
    tab.js("el('fork-cancel').click()")
    tab.wait("!el('fork-dialog').open && el('prompt').value==='请从另一角度复核这些资料'")
    tab.js("el('open-fork').click()")
    tab.wait("el('fork-dialog').open && !state.busy")
    accounts.configure(user.name, models="l1")
    tab.submit("fork", {})
    tab.wait("el('fork-dialog').open && el('fork-error').textContent.includes('无权')")
    assert len(store.list_sessions()) == 1
    accounts.configure(user.name, models="l1,l2")
    tab.js("""window.actualFetch = window.fetch; window.dropForkReceipt = true;
        window.fetch = async (...args) => {
          const r = await window.actualFetch(...args);
          if (String(args[0]).endsWith('/fork') && r.ok && window.dropForkReceipt) {
            window.dropForkReceipt = false;
            throw new TypeError('模拟丢失已提交的分支回执');
          }
          return r;
        }""")
    tab.submit("fork", {})
    tab.wait("el('fork-error').textContent.includes('丢失') && el('fork-dialog').open")
    key = tab.js("forkAttempt.key")
    assert len(store.list_sessions()) == 2
    tab.submit("fork", {})
    tab.js("window.fetch=window.actualFetch")
    tab.wait("!el('fork-dialog').open && state.session.tier==='l2' && !state.busy")
    tab.wait("el('prompt').value==='请从另一角度复核这些资料' && document.activeElement===el('prompt')")
    child = tab.js("state.session.id")
    assert child != source
    assert store.history(source, 1000) == store.history(child, 1000)
    assert len(store.history(child, 1000)) == 144
    assert tab.js("el('messages').children.length") == 40
    assert tab.js("el('messages').lastElementChild.querySelector('b').textContent") == "Qwen · L1"
    assert tab.js("Array.from(el('sessions').children, b=>b.textContent.slice(0,2)).sort()") == ["L1", "L2"]
    cli = [REPO_ROOT/"scripts/qwen-remote", "--url", url]
    env = {**os.environ, "QWEN_MANAGER_TOKEN":token}
    plain = subprocess.check_output([*cli, "fork", source, "--model", "L2", "--request-key", key],
                                    env=env, stderr=subprocess.PIPE, text=True).strip()
    assert plain == child and len(store.list_sessions()) == 2
    visible = subprocess.check_output([*cli, "history", child], env=env, text=True)
    assert "assistant · L1" in visible
    reply = subprocess.check_output([*cli, "--json", "chat", "--session", child, "--prompt", "终端续写"],
                                    env=env, stderr=subprocess.PIPE, text=True)
    assert json.loads(reply)["session"] == child
    tab.wait("el('messages').textContent.includes('终端续写')")
    assert len(store.history(source, 1000)) == 144 and len(store.history(child, 1000)) == 146
    assert tab.js("el('prompt').value") == "请从另一角度复核这些资料"
    print("390px 下模型选项与授权一致，取消保留草稿。提交前撤回目标模型权限收到拒绝。")
    print("丢失一次真实创建结果后网页重试，与独立终端按相同键取回一个分支。")
    print("网页显示 40 条时完整继承 144 条。终端续写后网页追读两条新消息，源会话 144 条，草稿仍在。")


if __name__ == "__main__":
    helper = Path(__file__).resolve().parents[1] / "003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
