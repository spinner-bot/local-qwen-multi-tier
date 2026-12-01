"""Race a real Chromium memory editor against the standalone CLI over HTTP."""
import base64
import json
import os
import runpy
import subprocess
from pathlib import Path

from local_qwen.config import REPO_ROOT


def verify(tab, accounts, token, url):
    project = "并发记忆"
    env = {**os.environ, "QWEN_MANAGER_TOKEN":token}
    cli = [REPO_ROOT/"scripts/qwen-remote", "--url", url, "--json"]

    def remote(*args, conflict=False):
        proc = subprocess.run([*cli, *args, "--project", project], env=env, capture_output=True, text=True)
        if conflict:
            assert proc.returncode != 0 and "412" in proc.stderr, proc.stderr
            return
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    def latest():
        return {row["key"]:row for row in remote("memories")}

    def row_button(key, label):
        tab.js("Array.from(el('memories').querySelectorAll('article')).find(row=>row.querySelector('strong').textContent==="
               +json.dumps(key)+").querySelectorAll('button').forEach(b=>{if(b.textContent==="+json.dumps(label)+")b.click()})")
        tab.wait("!state.busy")

    tab.submit("create", {"model":"l1","project":project})
    tab.js("el('scope').value="+json.dumps(project)+"; el('scope').dispatchEvent(new Event('change'))")
    tab.wait("!state.busy")
    key = "观测站"
    tab.submit("save", {"key":key,"value":"北站"})
    initial = latest()[key]["revision"]
    row_button(key, "编辑")
    second = remote("remember", key, "东站", "--if-revision", initial)["revision"]
    tab.submit("save", {"value":"西站，楼顶平台"})
    assert latest()[key]["value"] == "东站"
    assert tab.js("el('value').value==='西站，楼顶平台' && !el('memory-conflict').hidden && el('memory-conflict').textContent.includes('东站')")
    if os.environ.get("QWEN_MEMORY_SCREENSHOT"):
        shot = tab.call("Page.captureScreenshot", format="png")
        Path(os.environ["QWEN_MEMORY_SCREENSHOT"]).write_bytes(base64.b64decode(shot["data"]))
    remote("remember", key, "再改为南站", "--if-revision", second)
    tab.submit("save", {})
    assert latest()[key]["value"] == "再改为南站"
    assert tab.js("el('value').value==='西站，楼顶平台' && el('memory-conflict').textContent.includes('再改为南站')")
    tab.submit("save", {})
    saved = latest()[key]
    assert saved["value"] == "西站，楼顶平台"
    assert tab.js("el('memory-conflict').hidden && el('value').value===''")
    print("两次交错修改均保留草稿和服务器现值，核对后第三次提交成功")

    remote("forget", key, "--if-revision", second, conflict=True)
    remote("remember", key, "更新后的地址", "--if-revision", saved["revision"])
    tab.js("window.confirm=()=>true")
    row_button(key, "删除")
    assert latest()[key]["value"] == "更新后的地址"
    assert tab.js("el('memories').textContent.includes('更新后的地址')")
    row_button(key, "删除")
    assert key not in latest()
    print("旧终端版本和旧网页行的删除均被拒绝，重新核对最新条目后删除成功")

    remote("remember", key, "远端新建", "--if-revision", "absent")
    tab.submit("save", {"key":key, "value":"本地准备新建"})
    assert latest()[key]["value"] == "远端新建"
    assert tab.js("el('value').value==='本地准备新建' && !el('memory-conflict').hidden")
    row_button(key, "编辑")
    assert tab.js("el('value').value==='远端新建' && el('memory-conflict').hidden")
    current = latest()[key]["revision"]
    remote("forget", key, "--if-revision", current)
    tab.submit("save", {"value":"恢复后的内容"})
    assert key not in latest()
    assert tab.js("el('memory-save').textContent==='重新创建记忆' && el('value').value==='恢复后的内容'")
    tab.submit("save", {})
    assert latest()[key]["value"] == "恢复后的内容"
    print("同名新建不会覆盖远端内容，远端删除后需确认才能用草稿重新创建")


if __name__ == "__main__":
    helper = Path(__file__).resolve().parents[1] / "003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
