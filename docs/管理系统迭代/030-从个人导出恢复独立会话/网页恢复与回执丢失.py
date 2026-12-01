"""Use a native file input and a real Chromium fetch to import the standalone client's export."""
import base64
import os
import runpy
import subprocess
import tempfile
from pathlib import Path

from local_qwen.config import REPO_ROOT


def verify(tab, accounts, token, url):
    store = accounts.workspace(accounts.lookup(token))
    original = tab.js("state.session.id")
    originals = store.list_sessions()
    source_rows = store.history(original)
    accounts.configure("林", models="l1,l2")
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp)/"观测交接.json"
        subprocess.run([REPO_ROOT/"scripts/qwen-remote","--url",url,"--json","export",original,"--output",source],
                       env={**os.environ,"QWEN_MANAGER_TOKEN":token},capture_output=True,check=True)
        def choose(path):
            root = tab.call("DOM.getDocument")["root"]["nodeId"]
            node = tab.call("DOM.querySelector",nodeId=root,selector="#import-file")["nodeId"]
            tab.call("DOM.setFileInputFiles",nodeId=node,files=[str(path)])
        tab.js("el('logout').click()")
        tab.submit("access",{"token":token})
        tab.js("el('sessions').querySelector('button').click()")
        tab.wait("state.session!==null && !state.busy")
        assert tab.js("Array.from(el('import-model').options,o=>o.value)") == ["","l1","l2"]
        tab.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
        tab.js("el('import-menu').open=true; el('prompt').value='核对交接草稿'")
        choose(source)
        tab.js("el('import-model').value='l2'; window.scrollTo(0,0)")
        tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390")
        if dest := os.environ.get("QWEN_IMPORT_SCREENSHOT"):
            Path(dest).write_bytes(base64.b64decode(tab.call("Page.captureScreenshot",format="png")["data"]))
        tab.js("""window.importCodes=[]; window.importKeys=[];
            window.originalFetch=window.fetch; window.fetch=async (...args)=>{
              const response=await originalFetch(...args);
              if(String(args[0]).startsWith('/api/sessions/import')){
                importCodes.push(response.status);
                importKeys.push(args[1].headers['Idempotency-Key']);
                if(importCodes.length===1){await response.text(); throw Error('测试连接失去回执');}
              }
              return response;
            }""")
        tab.submit("import-session",{})
        tab.wait("el('import-status').textContent.includes('失去回执') && !state.busy")
        assert tab.js("state.session.id") == original
        assert len(store.list_sessions()) == len(originals)+1
        tab.submit("import-session",{})
        tab.wait("!el('import-menu').open && !state.busy && state.session.tier==='l2'")
        assert tab.js("importCodes") == [201,200]
        keys = tab.js("importKeys")
        assert len(keys[0]) > 0 and keys[0] == keys[1]
        assert tab.js("el('prompt').value") == "核对交接草稿"
        restored = tab.js("state.session.id")
        assert restored != original and len(store.list_sessions()) == len(originals)+1
        assert [r["content"] for r in store.history(restored)] == [r["content"] for r in source_rows]
        assert store.history(original) == source_rows
        assert tab.js("Array.from(el('messages').children).length") == len(source_rows)
        assert tab.js("el('import-file').files.length===0 && importAttempt===null")
        tab.js("el('import-menu').open=true")
        bad = Path(tmp)/"不完整.json"
        bad.write_text('{"messages":[')
        choose(bad)
        tab.submit("import-session",{})
        assert tab.js("importCodes.at(-1)===422 && !el('import-status').hidden")
        choose(source)
        tab.submit("import-session",{"import-model":"l1"})
        seq = tab.js("importKeys")
        assert seq[-1] != seq[-2] and len(store.list_sessions()) == len(originals)+2
        tab.js("el('import-menu').open=true")
        choose(bad)
        tab.submit("import-session",{})
        tab.js("el('logout').click()")
        assert tab.js("!importAttempt && el('import-file').files.length===0 && el('import-status').textContent===''")
        tab.submit("access",{"token":token})
        tab.js("window.fetch=window.originalFetch")
    print("390px 网页真实上传终端导出的 JSON，显示授权的两个模型。丢失首次回执仍保留文件和原会话，同键重试得到 200，只创建一个副本。")
    print("恢复后正文、原记录和未发送草稿核对一致。损坏文件收到 422，另选文件得到新键，退出清空文件、状态及导入键。")


if __name__=="__main__":
    helper = Path(__file__).resolve().parents[1]/"003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify)
