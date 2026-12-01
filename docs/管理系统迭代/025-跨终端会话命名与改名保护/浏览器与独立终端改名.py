"""Use Chromium at phone width and separate CLI processes against one real TCP gateway."""
import base64
import json
import os
import runpy
import subprocess
from pathlib import Path

from local_qwen.config import REPO_ROOT


def verify(tab, accounts, token, url):
    sid = tab.js("state.session.id")
    store = accounts.workspace(accounts.lookup(token))
    base = [REPO_ROOT/"scripts/qwen-remote","--url",url]
    env = {**os.environ,"QWEN_MANAGER_TOKEN":token}
    def cli(*args):
        return subprocess.check_output([*base,*args],env=env,text=True).strip()
    assert cli("rename",sid,"班组旧标题") == "班组旧标题"
    for i in range(60):
        store.append_turn(sid,f"第 {i} 份表","保存")
    tab.submit("search",{"query":"班组旧标题"})
    tab.js("el('sessions').querySelector('button').click()")
    tab.wait("!state.busy && el('title').textContent==='班组旧标题' && el('messages').children.length===40")
    tab.js("el('older').click()")
    tab.wait("!state.busy && el('messages').children.length===80")
    tab.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
    tab.js("""el('messages').scrollTop=150; window.oldTop=el('messages').scrollTop;
              window.firstRow=el('messages').firstElementChild; el('prompt').value='留给下一问的草稿';
              el('open-rename').click()""")
    tab.wait("el('rename-dialog').open && document.activeElement===el('rename-title')")
    tab.js("el('rename-title').value='个人复核记录'")
    assert cli("rename",sid,"远端交接","--if-title","班组旧标题") == "远端交接"
    tab.wait("el('title').textContent==='远端交接' && !el('no-matches').hidden && el('rename-dialog').open")
    assert tab.js("el('rename-title').value") == "个人复核记录"
    tab.submit("rename",{})
    tab.wait("!el('rename-error').hidden && el('rename-error').textContent.includes('远端交接')")
    tab.wait("el('rename-save').textContent==='核对后保存' && document.documentElement.scrollWidth<=390")
    if os.environ.get("QWEN_RENAME_SCREENSHOT"):
        image = tab.call("Page.captureScreenshot",format="png")
        Path(os.environ["QWEN_RENAME_SCREENSHOT"]).write_bytes(base64.b64decode(image["data"]))
    assert cli("--json","rename",sid,"另一端再次整理","--if-title","远端交接")
    tab.submit("rename",{})
    tab.wait("el('rename-error').textContent.includes('另一端再次整理') && el('rename-title').value==='个人复核记录'")
    tab.submit("rename",{})
    tab.wait("el('title').textContent==='个人复核记录' && !el('rename-dialog').open && document.activeElement===el('open-rename')")
    assert tab.js("el('prompt').value==='留给下一问的草稿' && el('query').value==='班组旧标题'")
    assert tab.js("firstRow===el('messages').firstElementChild && Math.abs(el('messages').scrollTop-oldTop)<2")
    data = json.loads(cli("--json","sessions","--search","个人复核"))
    assert [row["id"] for row in data] == [sid]
    assert len(json.loads(cli("--json","export",sid))["messages"]) == 124
    print("390px 浏览器与独立终端连续两次改名竞争，提示均显示新原名，用户两份草稿和历史阅读位置均保留。",flush=True)

    tab.js("el('open-rename').click(); el('rename-title').value='🌿'.repeat(101)")
    tab.submit("rename",{})
    tab.wait("el('rename-error').textContent.includes('100') && el('rename-dialog').open")
    tab.js("""el('rename-title').value='班组旧标题 · 已核'; window.realFetch=window.fetch;
              window.fetch=async (...args)=>{
                const reply=await window.realFetch(...args);
                if(args[1]?.method==='PATCH' && reply.ok){window.fetch=window.realFetch;throw new Error('回执丢失');}
                return reply;
              }""")
    tab.submit("rename",{})
    tab.wait("el('rename-error').textContent.includes('回执丢失')")
    assert store.session(sid)["title"] == "班组旧标题 · 已核"
    tab.submit("rename",{})
    tab.wait("!el('rename-dialog').open && el('sessions').children.length===1 && el('no-matches').hidden")
    assert tab.js("el('sessions').textContent.includes('班组旧标题 · 已核') && el('prompt').value==='留给下一问的草稿'")
    tab.js("el('open-rename').click()")
    tab.call("Input.dispatchKeyEvent",type="keyDown",key="Escape",code="Escape",windowsVirtualKeyCode=27)
    tab.call("Input.dispatchKeyEvent",type="keyUp",key="Escape",code="Escape",windowsVirtualKeyCode=27)
    tab.wait("!el('rename-dialog').open")
    print("拒绝超长标题，模拟丢失已保存的回执后重试成功，会话重新进入原筛选列表。Escape 取消有效。",flush=True)
    tab.js("""window.fetch=async (...args)=>{
                const reply=await window.realFetch(...args);
                if(String(args[0]).startsWith('/api/sessions?')){
                  window.fetch=window.realFetch;
                  await new Promise(resolve=>window.releaseSearch=resolve);
                }
                return reply;
              }""")
    assert cli("rename",sid,"已转入归档") == "已转入归档"
    tab.wait("typeof window.releaseSearch==='function'")
    tab.js("el('older').click()")
    tab.wait("!state.busy && el('messages').children.length>80")
    tab.js("window.releaseSearch()")
    tab.wait("!el('no-matches').hidden && el('sessions').children.length===0")
    assert tab.js("el('title').textContent==='已转入归档' && el('prompt').value==='留给下一问的草稿'")
    print("筛选响应延迟期间翻阅旧记录，下一次真实状态轮询补回筛选结果。",flush=True)


if __name__ == "__main__":
    helper = Path(__file__).resolve().parents[1]/"003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
