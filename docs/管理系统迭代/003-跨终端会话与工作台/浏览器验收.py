"""Exercise a real Chromium tab and HTTP server with isolated accounts and a deterministic reply."""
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
        reply = {"choices":[{"message":{"content":"观测记录已整理。"}}]}
        app = create_app(accounts, Engine(), transport=httpx.MockTransport(lambda _:httpx.Response(200,json=reply)))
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
                tab.wait("document.readyState==='complete' && typeof state==='object'")
                tab.submit("access",{"token":alice})
                tab.wait("!document.getElementById('workspace').hidden")
                tab.submit("create",{"project":"观测","model":"l1"})
                tab.wait("!document.getElementById('compose').hidden")
                tab.submit("save",{"scope":"观测","key":"测站","value":"北站"})
                tab.wait("document.getElementById('memories').textContent.includes('北站')")
                tab.submit("compose",{"prompt":"整理今天的观测记录"})
                tab.wait("document.getElementById('messages').textContent.includes('观测记录已整理')")
                tab.call("Page.reload")
                tab.wait("typeof state==='object' && !document.getElementById('login').hidden")
                tab.submit("access",{"token":alice})
                tab.js("document.querySelector('#sessions button').click()")
                tab.wait("document.querySelectorAll('.message').length===2 && !state.busy")
                tab.js("el('scope').value='观测'; el('scope').dispatchEvent(new Event('change'))")
                tab.wait("el('memories').textContent.includes('北站') && !state.busy")
                tab.call("Emulation.setDeviceMetricsOverride",width=1280,height=800,deviceScaleFactor=1,mobile=False)
                if os.environ.get("QWEN_SCREENSHOT"):
                    shot = tab.call("Page.captureScreenshot",format="png")
                    Path(os.environ["QWEN_SCREENSHOT"]).write_bytes(base64.b64decode(shot["data"]))
                tab.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
                tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390")
                tab.js("el('logout').click()")
                tab.submit("access",{"token":bob})
                tab.wait("!el('workspace').hidden && !state.busy")
                assert tab.js("el('sessions').children.length===0 && el('memories').children.length===0")
                print("Chromium 登录、建会话、写项目记忆、发送、刷新续聊、跨用户隔离、390px 布局全部通过（测试后端）")
        finally:
            browser.terminate()
            browser.wait(10)
            server.should_exit = True
            worker.join(10)


if __name__ == "__main__":
    main()
