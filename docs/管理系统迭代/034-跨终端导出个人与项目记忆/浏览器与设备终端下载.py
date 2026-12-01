"""Exercise actual Chromium downloads, mobile keyboard use, logout during a delayed export, and an old route."""
import base64
import hashlib
import json
import os
import runpy
import subprocess
import tempfile
import time
from pathlib import Path

from local_qwen.config import REPO_ROOT


def verify(tab, accounts, token, url):
    device = accounts.issue_device("林", "笔记本")
    other = accounts.issue("临时访客")
    store = accounts.workspace(accounts.lookup(token))
    for project in ("", "观测", "没有会话的项目"):
        store.remember("代号", project + '「青竹」\n下一行🙂', project)
    store.remember("应删除", "已失效")
    assert store.forget("应删除")
    button = "el('export-memories')"
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        remote = folder / "remote.json"
        subprocess.run([REPO_ROOT / "scripts/qwen-remote", "--url", url, "export-memories", "--output", remote],
                       env={**os.environ, "QWEN_MANAGER_TOKEN": device}, check=True, capture_output=True)
        expected = remote.read_bytes()
        rows = json.loads(expected)["memories"]
        assert len(rows) == 4 and {r["project"] for r in rows} == {"", "观测", "没有会话的项目"}
        tab.call("Browser.setDownloadBehavior", behavior="allow", downloadPath=str(folder))
        tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        tab.js("el('value').value='本机尚未保存'; el('prompt').value='未发送草稿'")
        tab.js(button + ".scrollIntoView({block:'center'});" + button + ".focus()")
        tab.wait("document.activeElement.id==='export-memories' && innerWidth===390 && document.documentElement.scrollWidth<=390")
        if os.environ.get("QWEN_MEMORY_EXPORT_SCREENSHOT"):
            shot = tab.call("Page.captureScreenshot", format="png")
            Path(os.environ["QWEN_MEMORY_EXPORT_SCREENSHOT"]).write_bytes(base64.b64decode(shot["data"]))
        enter = dict(key="Enter", code="Enter", windowsVirtualKeyCode=13, nativeVirtualKeyCode=13)
        tab.call("Input.dispatchKeyEvent", type="keyDown", text="\r", **enter)
        tab.call("Input.dispatchKeyEvent", type="keyUp", **enter)
        browser_file = folder / "qwen-memories.json"
        for _ in range(180):
            if browser_file.exists() and browser_file.stat().st_size == len(expected):
                break
            time.sleep(.05)
        assert browser_file.read_bytes() == expected
        assert tab.js("el('prompt').value==='未发送草稿' && el('value').value==='本机尚未保存'")
        print("390px 浏览器键盘下载与独立设备令牌终端逐字节相同，条数", len(rows), "字节", len(expected),
              "SHA-256", hashlib.sha256(expected).hexdigest())
        tab.js("""window.savedFetch = window.fetch; window.fetch=(path,options)=>path==='/api/memories/export'
                  ? Promise.resolve(new Response('{}',{status:404,headers:{'Content-Type':'application/json'}}))
                  : window.savedFetch(path,options); el('export-memories').click()""")
        tab.wait("!el('notice').hidden && el('notice').textContent.includes('升级网关')")
        tab.js("""window.countExport=0; window.fetch=async (path,options)=>{
            if(path!=='/api/memories/export') return window.savedFetch(path,options);
            window.countExport++;
            const response = await window.savedFetch(path,options);
            const payload = await response.blob();
            response.blob = ()=>new Promise(resolve=>{ window.releaseExport=()=>resolve(payload); });
            return response;
        }; el('export-memories').click(); el('export-memories').click();""")
        tab.wait("typeof window.releaseExport==='function' && window.countExport===1 && "
                 "el('export-memories').getAttribute('aria-busy')==='true' && !el('logout').disabled")
        tab.js("el('logout').click()")
        tab.submit("access", {"token": other})
        tab.js("window.releaseExport(); window.fetch=window.savedFetch")
        tab.wait("!el('export-memories').hasAttribute('aria-busy') && state.token.length>0")
        browser_file.unlink()
        tab.js(button + ".click()")
        for _ in range(180):
            if browser_file.is_file():
                break
            time.sleep(.05)
        assert json.loads(browser_file.read_bytes())["memories"] == []
        assert {p.name for p in folder.iterdir()} == {"qwen-memories.json", "remote.json"}
        print("旧网关提示可见，重复点击只发送一次请求。换号后释放旧响应，下载目录中只有新账号的空记忆文件与终端对照件。")
        tab.js("el('logout').click()")
        tab.submit("access", {"token": token})


if __name__ == "__main__":
    helper = Path(__file__).resolve().parents[1] / "003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
