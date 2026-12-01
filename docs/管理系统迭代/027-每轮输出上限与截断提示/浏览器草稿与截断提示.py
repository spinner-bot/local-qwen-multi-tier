"""Drive Chromium through budget validation, lost receipts, history refresh and a changed draft."""
import base64
import json
import os
import runpy
from pathlib import Path

import httpx


def main():
    calls = []
    prompt = "逐项列出观测计划"
    def reply(data):
        if data["messages"][-1]["content"] != prompt:
            return None
        calls.append(data["max_tokens"])
        assert data["stream"]
        answer = "一" if data["max_tokens"] == 1 else "一、"
        choice = {"delta":{"content":answer}, "finish_reason":"length"}
        return httpx.Response(200, headers={"Content-Type":"text/event-stream"},
                              content="data: "+json.dumps({"choices":[choice]})+"\n\ndata: [DONE]\n\n")

    def verify(tab, accounts, token, url):
        tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390")
        for invalid in ("0", "8193", "1.5", ""):
            tab.submit("compose", {"prompt":prompt, "max-tokens":invalid})
            assert tab.js("!el('max-tokens').checkValidity() && el('prompt').value.length>0")
        assert not calls

        def lose_receipt():
            tab.js("""const originalFetch=window.fetch.bind(window);
                window.fetch=async (...args)=>{
                    const response=await originalFetch(...args);
                    if(String(args[0]).endsWith('/turns')){
                        window.fetch=originalFetch;
                        await response.text();
                        throw new TypeError('测试连接中断');
                    }
                    return response;
                }""".replace("const originalFetch", "var originalFetch"))
        lose_receipt()
        tab.submit("compose", {"prompt":prompt, "max-tokens":"1"})
        assert tab.js("state.retry.maxTokens===1 && el('max-tokens').value==='1'")
        tab.submit("compose", {})
        tab.wait("!state.busy && !state.retry && el('messages').lastChild.firstChild.textContent.includes('达到输出上限')")
        assert calls == [1]
        assert tab.js("el('messages').children.length===6 && el('max-tokens').value==='1024'")
        assert tab.js("el('messages').lastChild.lastChild.textContent==='一'")

        lose_receipt()
        tab.submit("compose", {"prompt":prompt, "max-tokens":"1"})
        assert tab.js("state.retry.maxTokens===1")
        tab.submit("compose", {"max-tokens":"2"})
        assert calls == [1,1,2]
        tab.wait("el('messages').children.length===10 && !state.retry")
        sid = tab.js("state.session.id")
        tab.call("Page.reload")
        tab.wait("typeof state==='object' && !el('login').hidden")
        tab.submit("access", {"token":token})
        tab.js("el('sessions').querySelector('button').click()")
        tab.wait("el('messages').children.length===10 && !state.busy")
        assert tab.js("Array.from(el('messages').querySelectorAll('b')).filter(e=>e.textContent.includes('达到输出上限')).length===3")
        assert tab.js("el('messages').lastChild.lastChild.textContent==='一、' && state.session.id") == sid
        if screenshot := os.environ.get("QWEN_LIMIT_SCREENSHOT"):
            tab.js("el('messages').scrollTop=el('messages').scrollHeight; el('send').scrollIntoView({block:'end'})")
            Path(screenshot).write_bytes(base64.b64decode(tab.call("Page.captureScreenshot", format="png")["data"]))
        print("390px 浏览器阻止四种无效预算；已提交而回执丢失时保留草稿，原预算重试没有重复推理。")
        print("同一草稿改变预算后可发送新请求；刷新重新登录后，三条助手消息仍有截断提示，正文保持原样。")

    base = Path(__file__).resolve().parents[1] / "003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(base))["main"](verify, upstream_reply=reply)


if __name__ == "__main__":
    main()
