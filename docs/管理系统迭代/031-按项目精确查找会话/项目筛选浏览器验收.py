"""Drive a real Chromium project picker, search results and independent credentials."""
import base64
import json
import os
import runpy
from pathlib import Path

import httpx


def verify(tab, accounts, token, url):
    owner = accounts.lookup(token)
    store = accounts.workspace(owner)
    other_token = accounts.issue("外部账号")
    other = accounts.workspace(accounts.lookup(other_token))
    other.create_session("l2","另一账号私密项目")
    origin = tab.js("state.session.id")
    for i in range(103):
        store.create_session("l1",f"A{i:03}")
    for name in ("","未分项目","全部项目","测站备份","长"*80):
        sid = store.create_session("l1",name)
        store.append_turn(sid,"测站共同标题","当班原文")
    for _ in range(30):
        store.create_session("l1","整页")
    expected = []
    for i in range(32):
        sid = store.create_session("l1","测站")
        store.append_turn(sid,f"交接单 {i}","现场当班原文")
        expected.append(sid)
    def choose(project):
        value = "" if project is None else json.dumps(project,ensure_ascii=False)
        tab.js("el('project-filter').value="+json.dumps(value)+";el('project-filter').dispatchEvent(new Event('change'))")
        tab.wait("!state.busy && state.project==="+json.dumps(project))
    tab.js("el('prompt').value='保留原会话草稿'")
    tab.submit("search",{})
    tab.wait("!el('more-projects').hidden")
    assert tab.js("!Array.from(el('project-filter').options).some(o=>o.text.includes('私密项目'))")
    tab.js("el('more-projects').click()")
    tab.wait("el('more-projects').hidden && !state.busy")
    choose("整页")
    assert tab.js("state.sessions.length===30 && el('more').hidden")
    tab.call("Emulation.setDeviceMetricsOverride",width=820,height=900,deviceScaleFactor=1,mobile=False)
    tab.wait("el('project-filter').getBoundingClientRect().right<=document.querySelector('aside').getBoundingClientRect().right")
    tab.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
    tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390")
    tab.js("el('query').value='当班原文'")
    choose("测站")
    assert tab.js("state.session.id") == origin
    assert tab.js("el('prompt').value") == "保留原会话草稿"
    assert tab.js("state.sessions.map(row=>row.id)") == expected[::-1][:30]
    assert tab.js("state.sessions.every(r=>r.project==='测站') && !el('more').hidden")
    tab.js("el('more').click()")
    tab.wait("state.sessions.length===32 && el('more').hidden && !state.busy")
    assert tab.js("state.sessions.map(r=>r.id)") == expected[::-1]
    tab.js("el('search').scrollIntoView({block:'start'})")
    if dest := os.environ.get("QWEN_PROJECT_SCREENSHOT"):
        Path(dest).write_bytes(base64.b64decode(tab.call("Page.captureScreenshot",format="png")["data"]))
    tab.js("el('sessions').querySelector('button').click()")
    tab.wait("!state.busy && Boolean(el('messages').querySelector('mark'))")
    assert tab.js("state.session.id") == expected[-1]
    assert "当班原文" in tab.js("el('messages').querySelector('mark').textContent")
    choose("")
    assert tab.js("state.sessions.length===1 && state.sessions[0].project===''")
    choose("未分项目")
    assert tab.js("state.sessions.length===1 && state.sessions[0].project==='未分项目'")
    tab.js("el('clear-search').click()")
    tab.wait("state.project===null && state.query==='' && !state.busy")
    tab.js("el('query').value='当班原文'")
    choose("测站")
    # A rename on the other device triggers the filtered search refresh.
    peer = accounts.issue_device(owner.name,"现场终端")
    with httpx.Client(base_url=url,headers={"Authorization":"Bearer "+peer},trust_env=False) as api:
        result = api.patch("/api/sessions/"+expected[-1],json={"expected_title":"交接单 31","title":"现场复核"})
        result.raise_for_status()
    tab.js("pollStatus(5000,0)")
    tab.wait("el('title').textContent==='现场复核' && !titleSearchDirty")
    assert tab.js("state.sessions.every(r=>r.project==='测站') && state.project==='测站'")
    tab.submit("search",{"query":"无此字串"})
    assert tab.js("!el('no-matches').hidden && state.sessions.length===0 && state.project==='测站'")
    # A project on a later catalogue page stays selected across the explicit search refresh.
    assert tab.js("el('project-filter').selectedOptions[0].text.includes('测站')")
    tab.js("el('logout').click()")
    assert tab.js("el('project-filter').options.length===1 && state.project===null")
    tab.submit("access",{"token":other_token})
    tab.wait("!state.busy && !el('workspace').hidden")
    assert tab.js("Array.from(el('project-filter').options,o=>o.text).some(t=>t.includes('另一账号私密项目'))")
    assert not tab.js("Array.from(el('project-filter').options,o=>o.text).some(t=>t.includes('测站'))")
    tab.js("el('logout').click()")
    tab.submit("access",{"token":token})
    print("390px Chromium 分页发现首页外项目，筛选后原会话与草稿保留。32 个结果跨两页顺序一致，点击定位正文。")
    print("区分未分项目及同名文字项目。跨设备改名后仍限定原项目，空结果、清除、分页目录选中与退出换号均通过。")


if __name__ == "__main__":
    script = Path(__file__).resolve().parents[1]/"003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(script))["main"](verify)
