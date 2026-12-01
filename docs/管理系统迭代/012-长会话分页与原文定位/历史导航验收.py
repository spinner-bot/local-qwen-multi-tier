"""Measure real history transfers and navigate an older search hit with Chromium."""
import base64
import json
import os
import runpy
import sqlite3
from pathlib import Path

import httpx


def verify(tab, accounts, token, url):
    store = accounts.workspace(accounts.lookup(token))
    sid = store.create_session("l1", "档案试验")
    store.append_turn(sid, "千轮历史档案", "记录开始")
    filler = "设备温度、气压和累计误差已经复核。" * 6
    with sqlite3.connect(store.path) as db:
        for i in range(1, 1000):
            answer = "报告 A%_<测站> 原始读数。" if i == 350 else filler
            db.executemany("INSERT INTO messages(session_id,role,content,created_at) VALUES(?,?,?,?)",
                           [(sid, "user", f"记录{i:04d}", "test"),
                            (sid, "assistant", f"结果{i:04d}。"+answer, "test")])
    path = "/api/sessions/" + sid
    with httpx.Client(base_url=url, headers={"Authorization":"Bearer "+token}, trust_env=False) as api:
        count = size = cursor = 0
        while True:
            response = api.get(path, params={"after":cursor,"limit":200})
            response.raise_for_status()
            count += 1
            size += len(response.content)
            page = response.json()
            if not page["has_more"]:
                break
            cursor = page["messages"][-1]["id"]
        assert count == 10
        print("相同的 2000 条消息，全量读取请求",count,"次，JSON 正文",size,"字节")

        def click(id):
            tab.js(f"el('{id}').click()")
            tab.wait("!state.busy")

        def open_result():
            tab.js("Array.from(el('sessions').children).find(item=>item.textContent.includes('千轮历史档案')).click()")
            tab.wait("!state.busy")

        tab.submit("search", {"query":""})
        tab.js("performance.clearResourceTimings()")
        open_result()
        assert tab.js("el('messages').children.length === 40 && el('messages').textContent.includes('结果0999')")
        requests = tab.js("performance.getEntriesByType('resource').filter(entry=>new URL(entry.name).pathname.startsWith("
                          +json.dumps(path)+")).map(entry=>({url:entry.name,bytes:entry.decodedBodySize}))")
        assert len(requests) == 1 and "/history?limit=40" in requests[0]["url"], requests
        assert 0 < requests[0]["bytes"] < size // 10
        print("Chromium 打开同一会话",len(requests),"次历史请求，JSON 正文",requests[0]["bytes"],"字节，首屏 40 条")
        tab.js("el('prompt').value='尚未发送的草稿'; el('messages').scrollTop=100")
        tab.js("window.oldFirst=el('messages').firstElementChild; window.oldY=oldFirst.getBoundingClientRect().top")
        click("older")
        assert tab.js("el('messages').children.length===80 && Math.abs(oldFirst.getBoundingClientRect().top-oldY)<3")
        assert tab.js("el('prompt').value==='尚未发送的草稿'")
        tab.submit("search", {"query":"a%_<测站>"})
        before_jump = tab.js("window.scrollY")
        open_result()
        assert tab.js("window.scrollY") == before_jump
        assert tab.js("el('messages').querySelector('mark').textContent==='A%_<测站>' && !el('latest').hidden")
        assert tab.js("el('messages').querySelectorAll('mark').length===1 && el('prompt').value==='尚未发送的草稿'")
        assert tab.js("el('messages').querySelector('mark').getBoundingClientRect().top >= el('messages').getBoundingClientRect().top")
        assert tab.js("el('messages').querySelector('mark').getBoundingClientRect().bottom <= el('messages').getBoundingClientRect().bottom")
        if os.environ.get("QWEN_HISTORY_SCREENSHOT"):
            shot = tab.call("Page.captureScreenshot", format="png")
            Path(os.environ["QWEN_HISTORY_SCREENSHOT"]).write_bytes(base64.b64decode(shot["data"]))
        click("newer")
        assert tab.js("el('messages').children.length===80 && el('messages').textContent.includes('结果0370')")
        assert tab.js("Math.abs(el('messages').children[40].getBoundingClientRect().top-el('messages').getBoundingClientRect().top)<3")
        click("latest")
        assert tab.js("el('messages').children.length===40 && el('messages').textContent.includes('结果0999') && el('latest').hidden")
        open_result()
        tab.submit("compose", {"prompt":"从旧记录继续"})
        assert tab.js("el('messages').children.length===42 && el('messages').textContent.includes('结果0999')")
        final = api.get(path+"/history", params={"limit":2}).json()["messages"]
        assert [r["content"] for r in final] == ["从旧记录继续","观测记录已整理。"]
        print("向前展开保持原消息位置和草稿，搜索跳转到第 351 轮并高亮字面原文，向后展开、回到最新和从旧页发言通过")


if __name__ == "__main__":
    helper = Path(__file__).resolve().parents[1] / "003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
