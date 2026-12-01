"""Exercise a real Chromium tab and HTTP server with isolated accounts and a deterministic reply."""
import asyncio
import base64
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.request import urlopen

import httpx
import uvicorn
from websockets.sync.client import connect

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app


class Engine:
    alive = False
    url = "http://test/v1"
    headers = {}

    async def start(self, tier):
        self.alive = True

    async def stop(self):
        self.alive = False


class DelayedReply(httpx.AsyncByteStream):
    def __init__(self, release, closed):
        self.release = release
        self.closed = closed

    async def __aiter__(self):
        for text, reason in (("观测记录", None), ("已整理。", "stop")):
            chunk = {"choices": [{"delta": {"content": text}, "finish_reason": reason}]}
            yield ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode()
            while not self.release.is_set():
                await asyncio.sleep(.01)
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.closed.set()


class Tab:
    def __init__(self, ws):
        self.ws = ws
        self.sequence = 0

    def call(self, method, **params):
        self.sequence += 1
        self.ws.send(json.dumps({"id":self.sequence,"method":method,"params":params}))
        while True:
            message = json.loads(self.ws.recv(timeout=8))
            if message.get("id") == self.sequence:
                if "error" in message:
                    raise RuntimeError(message["error"])
                return message["result"]

    def js(self, expression):
        result = self.call("Runtime.evaluate",expression=expression,returnByValue=True)
        if result.get("exceptionDetails"):
            raise RuntimeError(result["exceptionDetails"])
        return result["result"].get("value")

    def wait(self, expression):
        for _ in range(150):
            if self.js(expression):
                return
            time.sleep(.05)
        raise AssertionError(expression)

    def submit(self, form, values):
        for field, value in values.items():
            self.js(f"document.getElementById('{field}').value={json.dumps(value)}")
        self.js(f"document.querySelector('#{form} button:last-child').click()")
        self.wait("!state.busy")


def main():
    exe = os.environ.get("CHROMIUM") or str(next(Path.home().glob(".cache/ms-playwright/chromium-*/chrome-linux64/chrome")))
    with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
        root = Path(tmp)
        accounts = Accounts(root / "state")
        alice, bob = accounts.issue("林"), accounts.issue("周")
        accounts.configure("林", limit=1)
        release, closed = threading.Event(), threading.Event()

        def backend(request):
            assert json.loads(request.content)["stream"] is True
            return httpx.Response(200, stream=DelayedReply(release, closed))

        app = create_app(accounts, Engine(), transport=httpx.MockTransport(backend))
        listener.bind(("127.0.0.1",0))
        url = "http://127.0.0.1:"+str(listener.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(app,log_level="error",access_log=False))
        worker = threading.Thread(target=server.run,kwargs={"sockets":[listener]},daemon=True)
        worker.start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(.02)
        profile = root / "browser"
        browser = subprocess.Popen([exe,"--headless","--no-sandbox","--disable-gpu","--no-first-run",
            "--disable-background-networking","--remote-debugging-port=0","--user-data-dir="+str(profile),url],
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            discovery = profile / "DevToolsActivePort"
            for _ in range(100):
                if discovery.exists() and discovery.stat().st_size:
                    break
                time.sleep(.05)
            port = discovery.read_text().splitlines()[0]
            with urlopen("http://127.0.0.1:"+port+"/json/list") as data:
                target = next(t for t in json.load(data) if t["type"] == "page")
            with connect(target["webSocketDebuggerUrl"],proxy=None) as ws:
                tab = Tab(ws)
                tab.call("Emulation.setDeviceMetricsOverride",width=1280,height=800,deviceScaleFactor=1,mobile=False)
                tab.wait("document.readyState==='complete' && typeof state==='object'")
                tab.submit("access",{"token":alice})
                tab.wait("!document.getElementById('workspace').hidden")
                tab.submit("create",{"project":"观测","model":"l1"})
                tab.wait("!document.getElementById('compose').hidden")
                tab.submit("save",{"scope":"观测","key":"测站","value":"北站"})
                tab.wait("document.getElementById('memories').textContent.includes('北站')")
                tab.js("el('prompt').value='整理今天的观测记录'; el('compose').requestSubmit()")
                tab.wait("state.busy && el('messages').textContent.includes('观测记录') && el('pending').textContent==='正在回答…'")
                assert tab.js("el('messages').lastChild.textContent === 'Qwen观测记录'")
                key = tab.js("state.retry.key")
                if os.environ.get("QWEN_STREAM_SCREENSHOT"):
                    tab.wait("el('runtime').textContent.includes('l1')")
                    shot = tab.call("Page.captureScreenshot", format="png")
                    Path(os.environ["QWEN_STREAM_SCREENSHOT"]).write_bytes(base64.b64decode(shot["data"]))
                route = "/api/sessions/" + tab.js("state.session.id")
                with httpx.Client(base_url=url, headers={"Authorization": "Bearer " + alice},
                                  trust_env=False) as api:
                    assert api.get(route).json()["messages"] == []
                    assert api.get("/api/status").json()["active"] == 1
                    assert api.post(route+"/turns", json={"content":"另一终端"}).status_code == 409
                    assert api.delete(route).status_code == 409
                    assert api.post("/v1/chat/completions", json={"model":"l1",
                        "messages":[{"role":"user","content":"额度"}]}).status_code == 429
                    tab.js("el('cancel').click()")
                    tab.wait("!state.busy && el('messages').children.length===0")
                    assert tab.js("el('prompt').value==='整理今天的观测记录' && state.retry.key") == key
                    assert closed.wait(3), "断开时未关闭模型响应"
                    for _ in range(100):
                        if api.get("/api/status").json()["active"] == 0:
                            break
                        time.sleep(.01)
                    else:
                        raise AssertionError("断开后额度未释放")
                    assert api.get(route).json()["messages"] == []
                    release.set()
                    tab.submit("compose", {})
                    recovered = api.get(route).json()["messages"]
                    assert [row["content"] for row in recovered] == ["整理今天的观测记录", "观测记录已整理。"]
                    replay = api.post(route+"/turns", headers={"Idempotency-Key":key},
                                      json={"content":"整理今天的观测记录"})
                    assert replay.json()["content"] == "观测记录已整理。"
                    assert len(api.get(route).json()["messages"]) == 2
                print("Chromium 收到首段时历史为空，生成中互斥和额度生效，取消释放额度并保留草稿，同键重试只保存一轮")
                tab.wait("document.getElementById('messages').textContent.includes('观测记录已整理')")
                tab.call("Page.reload")
                tab.wait("typeof state==='object' && !document.getElementById('login').hidden")
                tab.submit("access",{"token":alice})
                tab.submit("search", {"query":"没有这句话"})
                tab.wait("!el('no-matches').hidden && el('sessions').children.length === 0")
                tab.submit("search", {"query":"已整理"})
                tab.wait("el('sessions').children.length===1 && el('sessions').querySelector('small').textContent.includes('已整理。')")
                tab.js("document.querySelector('#sessions button').click()")
                tab.wait("document.querySelectorAll('.message').length===2 && !state.busy")
                tab.js("el('scope').value='观测'; el('scope').dispatchEvent(new Event('change'))")
                tab.wait("el('memories').textContent.includes('北站') && !state.busy")
                if os.environ.get("QWEN_SCREENSHOT"):
                    shot = tab.call("Page.captureScreenshot",format="png")
                    Path(os.environ["QWEN_SCREENSHOT"]).write_bytes(base64.b64decode(shot["data"]))
                if os.environ.get("QWEN_SEARCH_SCREENSHOT"):
                    shot = tab.call("Page.captureScreenshot", format="png")
                    Path(os.environ["QWEN_SEARCH_SCREENSHOT"]).write_bytes(base64.b64decode(shot["data"]))
                tab.submit("compose", {"prompt":"继续整理"})
                tab.wait("el('messages').children.length===4 && state.query==='已整理' && !state.busy")
                tab.js("el('clear-search').click()")
                tab.wait("state.query==='' && el('query').value==='' && el('sessions').children.length===1 && !state.busy")
                tab.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
                tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390")
                tab.js("el('logout').click()")
                tab.submit("access",{"token":bob})
                tab.wait("!el('workspace').hidden && !state.busy")
                assert tab.js("el('sessions').children.length===0 && el('memories').children.length===0")
                tab.submit("search", {"query":"已整理"})
                tab.wait("!el('no-matches').hidden && !state.busy")
                print("Chromium 正文检索、无结果提示、点击结果续聊、清除过滤和换号隔离通过")
                print("Chromium 登录、建会话、写项目记忆、发送、刷新续聊、跨用户隔离、390px 布局全部通过（测试后端）")
        finally:
            release.set()
            browser.terminate()
            browser.wait(10)
            server.should_exit = True
            worker.join(10)


if __name__ == "__main__":
    main()
