"""Verify both history counts on a live mobile-width workbench and an independent CLI."""
import base64
import json
import os
import runpy
import subprocess
from pathlib import Path

import httpx
from local_qwen.config import REPO_ROOT


def main():
    prompt = "提炼最近的交接要点"
    lengths = []
    def model(data):
        if data["messages"][-1]["content"] != prompt:
            return None
        pairs = (len(data["messages"])-2)//2
        lengths.append(pairs)
        if pairs > 5:
            return httpx.Response(400,json={"error":{"code":"context_length_exceeded"}})
        assert data["stream"] and pairs == 5
        final = {"choices":[{"delta":{"content":"北站已交接"},"finish_reason":"length"}]}
        return httpx.Response(200, content="data: "+json.dumps(final)+"\n\ndata: [DONE]\n\n")

    def verify(tab, accounts, token, url):
        sid = tab.js("state.session.id")
        store = accounts.workspace(accounts.lookup(token))
        for index in range(22):
            store.append_turn(sid,f"记录{index+1}", "交接完成。")
        tab.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
        tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390")
        tab.submit("compose",{"prompt":prompt})
        tab.wait("el('messages').lastChild.firstChild.textContent.includes('带入历史 5/24 轮')")
        assert lengths == [20,10,5]
        assert tab.js("el('messages').lastChild.firstChild.textContent.includes('达到输出上限')")
        assert tab.js("el('messages').lastChild.lastChild.textContent==='北站已交接'")
        def remote(*args):
            result = subprocess.run([REPO_ROOT/"scripts/qwen-remote","--url",url,*args],
                                    env={**os.environ,"QWEN_MANAGER_TOKEN":token},text=True,
                                    capture_output=True,check=True,timeout=20)
            return result.stdout,result.stderr
        assert "带入历史 5/24 轮" in remote("history",sid)[0]
        out, err = remote("--json","chat","--no-stream","--session",sid,"--prompt","补充下一班次记录")
        assert json.loads(out)["history_context"] == {"total_turns":25,"included_turns":20}
        assert "带入历史 20/25 轮" in err
        tab.wait("el('messages').lastChild.firstChild.textContent.includes('带入历史 20/25 轮')")
        tab.call("Page.reload")
        tab.wait("typeof state==='object' && !el('login').hidden")
        tab.submit("access",{"token":token})
        tab.js("el('sessions').querySelector('button').click()")
        tab.wait("!state.busy && el('messages').children.length===40")
        assert tab.js("el('messages').textContent.includes('带入历史 5/24 轮') && el('messages').textContent.includes('带入历史 20/25 轮')")
        tab.js("el('older').click()")
        tab.wait("!state.busy && el('messages').children.length===52 && el('older').hidden")
        tab.submit("search", {"query":"记录3"})
        tab.js("el('sessions').querySelector('button').click()")
        tab.wait("!state.busy && !el('latest').hidden && el('messages').querySelector('mark')!==null")
        tab.js("el('latest').click()")
        tab.wait("!state.busy && el('messages').textContent.includes('带入历史 5/24 轮')")
        if shot := os.environ.get("QWEN_CONTEXT_SCREENSHOT"):
            tab.js("el('messages').scrollTop=el('messages').scrollHeight; el('send').scrollIntoView({block:'end'})")
            Path(shot).write_bytes(base64.b64decode(tab.call("Page.captureScreenshot",format="png")["data"]))
        print("390px 浏览器提交时收到 5/24 与输出截断双提示。独立终端查看历史后追加回答，普通请求带入 20/25 轮。")
        print("已打开的浏览器自动读到终端追加的范围；重新登录、查看更早记录和回到最新后，两项证据仍能同时看到。")

    base = Path(__file__).resolve().parents[1]/"003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(base))["main"](verify,upstream_reply=model)


if __name__ == "__main__":
    main()
