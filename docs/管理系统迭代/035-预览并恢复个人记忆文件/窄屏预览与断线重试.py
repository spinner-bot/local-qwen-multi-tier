"""Use a native file input and a second device against the same workspace during a reviewed restore."""
import base64
import json
import os
import runpy
import subprocess
import tempfile
from pathlib import Path

import httpx
from local_qwen.config import REPO_ROOT


def verify(tab, accounts, token, url):
    source = accounts.issue("资料来源")
    peer = accounts.issue_device("林","恢复终端")
    headers = {"Authorization":"Bearer "+peer}
    with tempfile.TemporaryDirectory() as tmp, httpx.Client(base_url=url,trust_env=False) as api:
        for p,k,v in (("","语言","中文"),("观测","测站","档案旧值"),("","代号","青竹"),("无会话","样本","一号")):
            api.put("/api/memories",headers={"Authorization":"Bearer "+source},json={"project":p,"key":k,"value":v}).raise_for_status()
        api.put("/api/memories",headers=headers,json={"key":"语言","value":"中文"}).raise_for_status()
        path=Path(tmp)/"带项目的记忆.json"
        subprocess.run([REPO_ROOT/"scripts/qwen-remote","--url",url,"export-memories","--output",path],
                       env={**os.environ,"QWEN_MANAGER_TOKEN":source},capture_output=True,check=True)
        cli=subprocess.run([REPO_ROOT/"scripts/qwen-remote","--url",url,"--json","import-memories",path],
                           env={**os.environ,"QWEN_MANAGER_TOKEN":peer},capture_output=True,check=True)
        before=json.loads(cli.stdout)
        assert (before["missing"],before["same"],before["conflicts"]) == (2,1,1)
        def choose():
            root=tab.call("DOM.getDocument")["root"]["nodeId"]
            node=tab.call("DOM.querySelector",nodeId=root,selector="#memory-file")["nodeId"]
            tab.call("DOM.setFileInputFiles",nodeId=node,files=[str(path)])
        def click(id):
            tab.js(f"el('{id}').click()")
            tab.wait("!state.busy")
        tab.call("Emulation.setDeviceMetricsOverride", width=390,height=844,deviceScaleFactor=1,mobile=True)
        tab.js("el('memory-import-menu').open=true; el('prompt').value='保留输入草稿'; el('value').value='未保存的编辑'")
        choose()
        click("memory-preview")
        tab.wait("!el('memory-apply').hidden && el('memory-review').textContent.includes('冲突 · 项目 '+JSON.stringify('观测')+' · '+JSON.stringify('测站'))")
        assert tab.js("memoryImport.revision") == before["revision"]
        tab.js("el('memory-import-menu').scrollIntoView({block:'center'}); el('memory-apply').focus()")
        tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390 && document.activeElement.id==='memory-apply'")
        if shot:=os.environ.get("QWEN_MEMORY_RESTORE_SCREENSHOT"):
            Path(shot).write_bytes(base64.b64decode(tab.call("Page.captureScreenshot",format="png")["data"]))
        api.put("/api/memories",headers=headers,json={"project":"观测","key":"测站","value":"南站"}).raise_for_status()
        click("memory-apply")
        tab.wait("el('memory-apply').hidden && el('memory-review').textContent.includes('重新预览')")
        assert all(r["key"]!="代号" for r in api.get("/api/memories",headers=headers).json())
        click("memory-preview")
        tab.js("""window.savedFetch=window.fetch; window.keys=[]; window.fetch=async (...args)=>{
             const result=await savedFetch(...args);
             if(String(args[0]).includes('memories/import?mode=apply')){
               window.keys.push(args[1].headers['Idempotency-Key']);
               if(window.keys.length===1){await result.text();throw Error('模拟回执丢失');}
             }
             return result;
        }""")
        click("memory-apply")
        tab.wait("el('memory-review').textContent.includes('回执丢失') && !el('memory-apply').hidden")
        api.delete("/api/memories",params={"key":"代号"},headers=headers).raise_for_status()
        click("memory-apply")
        tab.wait("el('memory-review').textContent.includes('已新增 2 条') && el('memory-apply').hidden")
        assert tab.js("keys.length===2 && keys[0]===keys[1] && el('prompt').value==='保留输入草稿' && el('value').value==='未保存的编辑'")
        assert all(r["key"]!="代号" for r in api.get("/api/memories",headers=headers).json())
        assert api.get("/api/memories",params={"project":"无会话"},headers=headers).json()[0]["value"]=="一号"
        assert api.get("/api/memories",params={"project":"观测"},headers=headers).json()[0]["value"]=="南站"
        tab.js("window.fetch=window.savedFetch")
        click("memory-preview")
        tab.js("el('logout').click()")
        assert tab.js("!el('memory-import-menu').open && !el('memory-file').files.length && !memoryImport && el('memory-review').hidden")
        tab.submit("access",{"token":token})
        print("390px 窄屏核对 2 条新增、1 条相同、1 个具名冲突。另一设备改值后确认过期，重新预览才能提交。")
        print("模拟服务器提交后丢回执，第二次确认沿用原键，后来主动删除的代号没有复活。项目冲突值、两份未发送草稿及退出清理通过。")


if __name__=="__main__":
    helper=Path(__file__).resolve().parents[1]/"003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
