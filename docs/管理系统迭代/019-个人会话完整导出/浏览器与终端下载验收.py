"""Download full transcripts with Chromium and the standalone CLI over actual HTTP."""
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
    sid = tab.js("state.session.id")
    store = accounts.workspace(accounts.lookup(token))
    initial = len(store.history(sid, 1000))
    for number in range(160):
        store.append_turn(sid, f"第 {number} 轮观测", f"测站 A · 样本 {number}\n\n保留原始缩进\n    数据🙂")
    tab.js("el('sessions').querySelector('button').click()")
    tab.wait("!state.busy && el('messages').children.length===40")
    tab.js("el('prompt').value='尚未发送的草稿'; el('messages').scrollTop=10")
    count = initial + 320
    env = {**os.environ, "QWEN_MANAGER_TOKEN":token}
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        tab.call("Browser.setDownloadBehavior", behavior="allow", downloadPath=str(dest))
        for fmt in ("json", "txt"):
            cli = [REPO_ROOT/"scripts/qwen-remote", "--url", url]
            if fmt == "json":
                cli.append("--json")
            output = dest / ("remote." + fmt)
            subprocess.run([*cli, "export", sid, "--output", output], env=env, check=True,
                           capture_output=True, text=True)
            expected = output.read_bytes()
            if fmt == "json":
                obj = json.loads(expected)
                assert len(obj["messages"]) == count and obj["session"]["id"] == sid
                assert obj["messages"][-1]["content"].startswith("测站 A · 样本 159")
            else:
                assert "尚未发送的草稿".encode() not in expected
                assert "第 0 轮观测".encode() in expected and "样本 159".encode() in expected
            tab.js("el('export-menu').querySelector('summary').click()")
            tab.wait("el('export-menu').open")
            if fmt == "json" and os.environ.get("QWEN_EXPORT_SCREENSHOT"):
                shot = tab.call("Page.captureScreenshot", format="png")
                Path(os.environ["QWEN_EXPORT_SCREENSHOT"]).write_bytes(base64.b64decode(shot["data"]))
            tab.js("el('export-"+fmt+"').click()")
            download = dest / ("qwen-" + sid + "." + fmt)
            for _ in range(200):
                if download.is_file() and download.stat().st_size == len(expected):
                    break
                time.sleep(.05)
            assert download.read_bytes() == expected
            assert tab.js("el('prompt').value==='尚未发送的草稿' && el('messages').children.length===40")
            print(f"{fmt}  导出 {count} 条，页面只加载 40 条。两个客户端的 {len(expected)} 字节完全相同，"
                  f"SHA-256 {hashlib.sha256(expected).hexdigest()}")
        tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        tab.js("el('export-menu').querySelector('summary').click()")
        tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390 && "
                 "el('export-json').getBoundingClientRect().right<=390")

        # Stall just the export fetch, then exercise the real logout and abort handlers.
        tab.js("""window.realFetch=window.fetch; window.exportAborted=false;
            window.fetch=(url, options)=>String(url).includes('/export?')
              ? new Promise((_, reject)=>options.signal.addEventListener('abort', ()=>{
                  window.exportAborted=true; reject(new DOMException('cancelled','AbortError')); }))
              : window.realFetch(url,options)""")
        tab.js("el('export-json').click()")
        tab.wait("el('export-menu').textContent.includes('正在导出') && !el('prompt').disabled && !el('logout').disabled")
        tab.js("el('logout').click()")
        tab.wait("window.exportAborted && el('export-menu').hidden && !state.token")
        tab.js("window.fetch=window.realFetch")
        tab.submit("access", {"token":token})
        print("390px 菜单可操作；模拟慢下载时仍可输入及退出，退出会中止请求。")


if __name__ == "__main__":
    helper = Path(__file__).resolve().parents[1] / "003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
