"""Run two private accounts over real TCP with a deterministic inference backend."""
import asyncio
import json
import os
import runpy
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT
from local_qwen.gateway import create_app


COUNTS={"prompt_tokens":9,"completion_tokens":2,"total_tokens":11}


def sse(event):
    return ("data: "+json.dumps(event)+"\n\n").encode()


class Interrupted(httpx.AsyncByteStream):
    def __init__(self, closed):
        self.closed=closed

    async def __aiter__(self):
        try:
            yield sse({"choices":[{"delta":{"content":"第一段"},"finish_reason":None}]})
            await asyncio.Event().wait()
        finally:
            self.closed.set()


async def load(url, devices):
    async with httpx.AsyncClient(base_url=url,trust_env=False,timeout=35) as api:
        async def run(token,index):
            auth={"Authorization":"Bearer "+token}
            sid=(await api.post("/api/sessions",headers=auth,json={"model":"l1"})).json()["id"]
            turn="/api/sessions/"+sid+"/turns"
            for i in range(4):
                key={**auth,"Idempotency-Key":"retry-"+str(i)}
                for live in (i%2,1-i%2):
                    headers={**key,"Accept":"application/x-ndjson"} if live else key
                    response=await api.post(turn,headers=headers,json={"content":"工作区问题"})
                    response.raise_for_status()
                    answer=json.loads(response.content.splitlines()[-1]) if live else response.json()
                    assert answer["usage"]==COUNTS
                body={"model":"l1","messages":[{"role":"user","content":"单次调用"}],"stream":index%3!=1}
                if index%3==2:
                    body["stream_options"]={"include_usage":True}
                result=await api.post("/v1/chat/completions",headers=auth,json=body)
                result.raise_for_status()
                if body["stream"]:
                    assert "[DONE]" in result.text
        await asyncio.gather(*(run(t,i) for group in devices for i,t in enumerate(group)))


def main():
    rounds=Path(__file__).resolve().parents[1]
    admin=runpy.run_path(str(rounds/"010-工作区备份与恢复/在线恢复验收.py"))
    Engine=runpy.run_path(str(rounds/"003-跨终端会话与工作台/浏览器验收.py"))["Engine"]
    with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
        root=Path(tmp)
        old=root/"v1.9"
        subprocess.run(["git","clone","--quiet","--no-hardlinks","--branch","manager-v1.9.0",
                        "-c","advice.detachedHead=false",REPO_ROOT,old],check=True)
        accounts=Accounts(root/"state")
        names=("甲","乙")
        masters=[accounts.issue(n) for n in names]
        devices=[[accounts.issue_device(n,str(i)) for i in range(12)] for n in names]
        for name in names:
            accounts.configure(name,limit=32)
        paths=[accounts.workspace_path(accounts.lookup(t)) for t in masters]
        with admin["gateway"]({**os.environ,"QWEN_MANAGER_HOME":str(accounts.root)},manager=old/"scripts/qwen-manager") as api:
            for token,path in zip(masters,paths,strict=True):
                api.headers["Authorization"]="Bearer "+token
                assert api.get("/api/usage").status_code==404
                api.post("/api/sessions",json={"model":"l1"}).raise_for_status()
                with sqlite3.connect(path) as db:
                    assert "prompt_tokens" not in {r[1] for r in db.execute("PRAGMA table_info(messages)")}
        ready=threading.Event()
        ready.set()
        closed=threading.Event()
        def reply(request):
            body=json.loads(request.content)
            if body["messages"][-1]["content"]=="在首段断开":
                return httpx.Response(200,stream=Interrupted(closed))
            if not body["stream"]:
                return httpx.Response(200,json={"choices":[{"message":{"content":"答"}}],"usage":COUNTS})
            wire=sse({"choices":[{"delta":{"content":"答"},"finish_reason":"stop"}]})
            if body.get("stream_options",{}).get("include_usage"):
                wire+=sse({"choices":[],"usage":COUNTS})
            return httpx.Response(200,content=wire+b"data: [DONE]\n\n")
        app=create_app(accounts,Engine(ready),idle=1,transport=httpx.MockTransport(reply))
        server=uvicorn.Server(uvicorn.Config(app,log_level="error",access_log=False))
        listener.bind(("127.0.0.1",0))
        url=f"http://127.0.0.1:{listener.getsockname()[1]}"
        worker=threading.Thread(target=server.run,kwargs={"sockets":[listener]},daemon=True)
        worker.start()
        try:
            for _ in range(200):
                if server.started: break
                time.sleep(.02)
            assert server.started
            begin=time.monotonic()
            asyncio.run(load(url,devices))
            print(f"24 台设备、两个账号、每台 4 组工作区提交/重放和原生调用，共 288 次 HTTP 推理或重放，耗时 {time.monotonic()-begin:.2f} 秒。")
            for token,path in zip(masters,paths,strict=True):
                with httpx.Client(base_url=url,headers={"Authorization":"Bearer "+token},trust_env=False) as api:
                    report=api.get("/api/usage").json()
                    counts=report["totals"]
                    assert counts=={"requests":96,"reported_requests":80,"prompt_tokens":720,"completion_tokens":160,"total_tokens":880},counts
                    assert {r["source"]:r["requests"] for r in report["by_model"]}=={"api":48,"workspace":48}
                    for route in ("/v1/chat/completions","/api/sessions/"+api.get("/api/sessions").json()[0]["id"]+"/turns"):
                        body=({"model":"l1","stream":True,"messages":[{"role":"user","content":"在首段断开"}]}
                              if route.startswith("/v1") else {"content":"在首段断开"})
                        closed.clear()
                        with api.stream("POST",route,headers={"Accept":"application/x-ndjson"},json=body) as response:
                            response.raise_for_status()
                            assert next(response.iter_bytes())
                        assert closed.wait(5)
                    assert api.get("/api/usage").json()==report
                with sqlite3.connect(path) as db:
                    assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
            print("两份 v1.9.0 工作区升级后分别得到 96 次完成、80 次有回执、720 输入和 160 输出。双入口首段断开均未计数，两个数据库完整性通过。")
        finally:
            server.should_exit=True
            worker.join(15)
            assert not worker.is_alive()


if __name__=="__main__":
    main()
