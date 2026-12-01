"""Withdraw the standalone client's queued turn from an independent, authenticated Chromium tab."""
import base64
import os
import runpy
import subprocess
import time
from pathlib import Path

import httpx

from local_qwen.config import REPO_ROOT


def verify(tab, accounts, token, url):
    sid = tab.js("state.session.id")
    peer = accounts.issue("临时占用模型")
    auth = {"Authorization":"Bearer "+token}
    foreign = {"Authorization":"Bearer "+peer}
    tab.js("el('prompt').value='本页独立草稿'")
    tab.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
    cli = [REPO_ROOT/"scripts/qwen-remote","--url",url,"chat","--session",sid,"--stream",
           "--request-key","from-other-device","--prompt","独立终端的问题"]
    env = {**os.environ,"QWEN_MANAGER_TOKEN":token}
    with httpx.Client(base_url=url,trust_env=False,timeout=15) as api:
        original = api.get("/api/sessions/"+sid,headers=auth).json()["messages"]
        with api.stream("POST","/v1/chat/completions",headers=foreign,
                        json={"model":"l2","stream":True,"messages":[{"role":"user","content":"占用模型"}]}) as held:
            held.raise_for_status()
            foreign_id = api.get("/api/status",headers=foreign).json()["requests"][0]["id"]
            with subprocess.Popen(cli,env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as origin:
                try:
                    for _ in range(150):
                        rows = api.get("/api/status",headers=auth).json()["requests"]
                        if rows and rows[0]["state"] == "queued":
                            break
                        time.sleep(.03)
                    else:
                        raise AssertionError("终端没有进入队列")
                    rid = rows[0]["id"]
                    tab.js("el('queue-panel').open=true; el('queue-panel').scrollIntoView({block:'center'})")
                    tab.wait("el('queue-rows').children.length===1 && el('queue-rows').textContent.includes('排队第 1 位')")
                    assert rid in tab.js("el('queue-rows').textContent")
                    assert foreign_id not in tab.js("el('queue-rows').textContent")
                    tab.wait("document.documentElement.scrollWidth<=390")
                    tab.js("el('queue-rows').querySelector('button').focus()")
                    if os.environ.get("QWEN_QUEUE_WITHDRAW_SCREENSHOT"):
                        shot = tab.call("Page.captureScreenshot",format="png")
                        Path(os.environ["QWEN_QUEUE_WITHDRAW_SCREENSHOT"]).write_bytes(base64.b64decode(shot["data"]))
                    enter = dict(key="Enter",code="Enter",windowsVirtualKeyCode=13,nativeVirtualKeyCode=13)
                    tab.call("Input.dispatchKeyEvent",type="keyDown",text="\r",**enter)
                    tab.call("Input.dispatchKeyEvent",type="keyUp",**enter)
                    tab.wait("el('queue-empty').hidden===false && el('notice').textContent.includes('已撤回')")
                    tab.wait("document.activeElement===el('queue-panel').querySelector('summary')")
                    out, err = origin.communicate(timeout=5)
                    assert origin.returncode != 0 and "撤回" in err and not out.strip()
                    assert tab.js("el('prompt').value") == "本页独立草稿"
                    assert api.get("/api/sessions/"+sid,headers=auth).json()["messages"] == original
                    assert api.get("/api/status",headers=foreign).json()["requests"][0]["id"] == foreign_id
                finally:
                    if origin.poll() is None:
                        origin.terminate()
                        origin.wait(timeout=5)
        answer = subprocess.check_output(cli,env=env,stderr=subprocess.PIPE,text=True)
        assert "观测记录" in answer
        rows = api.get("/api/sessions/"+sid,headers=auth).json()["messages"]
        assert rows[:-2] == original and rows[-2]["content"] == "独立终端的问题"
    print("390px 工作台用键盘撤回独立终端的排队请求，只列出本账号编号。另一账号的流保持连接。")
    print("原终端收到撤回通知，网页草稿保留，源会话消息数量不变；原键重试只追加了一轮。")


if __name__ == "__main__":
    helper = Path(__file__).resolve().parents[1]/"003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
