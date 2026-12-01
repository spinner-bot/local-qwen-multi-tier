"""Exercise streamed receipts, a lost acknowledgement and date/account switches in real Chromium."""
import base64
import json
import os
import runpy
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from local_qwen.config import REPO_ROOT
from local_qwen.usage import record_completion


def backend(body):
    if body["messages"][-1]["content"] == "API 用量验收":
        return httpx.Response(200,json={"choices":[{"message":{"content":"完成"}}],
                                        "usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}})
    if body["messages"][-1]["content"] != "用量验收问题":
        return None
    assert body["stream"] and body["stream_options"]=={"include_usage":True}
    usage={"prompt_tokens":23,"completion_tokens":4,"total_tokens":27}
    answer={"choices":[{"delta":{"content":"已记录"},"finish_reason":"stop"}]}
    wire="data: "+json.dumps(answer)+"\n\ndata: "+json.dumps({"choices":[],"usage":usage})+"\n\ndata: [DONE]\n\n"
    return httpx.Response(200,content=wire.encode())


def verify(tab, accounts, token, url):
    peer=accounts.issue_device("林","统计终端")
    empty=accounts.issue("独立用户")
    store=accounts.workspace(accounts.lookup(token))
    yesterday=(datetime.now(timezone.utc).date()-timedelta(days=1)).isoformat()
    with store._connect() as db:
        record_completion(db,yesterday,"l5","api",{"prompt_tokens":17,"completion_tokens":5,"total_tokens":22})
    def cli(*args):
        result=subprocess.run([REPO_ROOT/"scripts/qwen-remote","--url",url,"--json",*args],
                              env={**os.environ,"QWEN_MANAGER_TOKEN":peer},capture_output=True,text=True,timeout=30)
        assert result.returncode==0,result.stderr
        return json.loads(result.stdout)
    before=cli("usage","--days","1")["totals"]
    assert before["reported_requests"]==0
    tab.js("el('usage-panel').open=true")
    tab.wait("el('usage-models').textContent.includes('L5')")
    tab.js("el('usage-days').value='1';el('usage-days').dispatchEvent(new Event('change'))")
    tab.wait("!el('usage-models').textContent.includes('L5') && el('usage-summary').textContent.includes('次有用量回执')")
    tab.js("""window.originalUsageFetch=window.fetch; window.fetch=async (...args)=>{
      const response=await originalUsageFetch(...args);
      if(String(args[0]).endsWith('/turns')){window.fetch=originalUsageFetch;await response.text();throw Error('模拟回执丢失');}
      return response;}""")
    tab.submit("compose",{"prompt":"用量验收问题"})
    tab.wait("!state.busy && el('prompt').value==='用量验收问题' && state.retry!==null")
    saved=cli("usage","--days","1")["totals"]
    assert saved["requests"]==before["requests"]+1 and saved["total_tokens"]==27
    tab.submit("compose",{})
    tab.wait("!state.busy && el('prompt').value==='' && el('messages').lastChild.textContent.includes('输入 23 / 输出 4 token')")
    assert cli("usage","--days","1")["totals"]==saved
    tab.wait("el('usage-summary').textContent.includes('输入 23 / 输出 4 token')")
    response=httpx.post(url+"/v1/chat/completions",headers={"Authorization":"Bearer "+peer},
                        json={"model":"l2","messages":[{"role":"user","content":"API 用量验收"}]})
    response.raise_for_status()
    tab.js("el('usage-refresh').click()")
    tab.wait("el('usage-summary').textContent.includes('输入 33 / 输出 6 token') && el('usage-models').textContent.includes('L2')")
    historic=cli("usage","--days","1","--through",yesterday)
    assert historic["totals"]["total_tokens"]==22 and historic["through_date"]==yesterday
    tab.js("el('usage-through').value="+json.dumps(yesterday)+";el('usage-through').dispatchEvent(new Event('change'))")
    tab.wait("el('usage-summary').textContent.includes('输入 17 / 输出 5 token') && el('usage-models').textContent.includes('L5')")
    tab.js("el('usage-through').value='';el('usage-through').dispatchEvent(new Event('change'))")
    tab.wait("el('usage-summary').textContent.includes('输入 33 / 输出 6 token')")
    # A slow old range must not replace a newer range or another user's report.
    tab.js("""window.fetch=async (...args)=>{
      const response=await originalUsageFetch(...args);
      if(String(args[0]).includes('/api/usage?days=90')) await new Promise(resolve=>window.releaseUsage=resolve);
      return response;}""")
    tab.js("el('usage-days').value='90';window.oldReturned=false;refreshUsage().then(()=>window.oldReturned=true);void 0")
    tab.wait("typeof window.releaseUsage==='function'")
    tab.js("el('usage-days').value='1';el('usage-days').dispatchEvent(new Event('change'))")
    tab.wait("el('usage-summary').textContent.includes('输入 33 / 输出 6 token')")
    tab.js("releaseUsage()")
    tab.wait("oldReturned && !el('usage-models').textContent.includes('L5')")
    tab.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
    tab.js("el('usage-panel').scrollIntoView({block:'start'})")
    tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390")
    if dest:=os.environ.get("QWEN_USAGE_SCREENSHOT"):
        Path(dest).write_bytes(base64.b64decode(tab.call("Page.captureScreenshot",format="png")["data"]))
    tab.js("el('usage-days').value='90';window.releaseUsage=null;window.oldReturned=false;refreshUsage().then(()=>window.oldReturned=true);void 0")
    tab.wait("typeof window.releaseUsage==='function'")
    tab.js("el('logout').click()")
    assert tab.js("!el('usage-panel').open && el('usage-summary').textContent==='' && el('usage-models').children.length===0")
    tab.submit("access",{"token":empty})
    tab.js("el('usage-panel').open=true")
    tab.wait("el('usage-summary').textContent.includes('没有已记录的推理') && el('usage-models').children.length===0")
    tab.js("releaseUsage();window.fetch=originalUsageFetch")
    tab.wait("oldReturned && el('usage-summary').textContent.includes('没有已记录的推理') && el('usage-models').children.length===0")
    tab.js("el('logout').click()")
    tab.submit("access",{"token":token})
    print("390px 网页在丢失成功回执后原键重试，另一台设备观察到的完成次数与 token 总数只增加一次。")
    print("当天和跨日范围、迟到响应、逐模型明细、助手标签、退出清理与新账号空态全部通过。")


if __name__=="__main__":
    script=Path(__file__).resolve().parents[1]/"003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(script))["main"](verify,upstream_reply=backend)
