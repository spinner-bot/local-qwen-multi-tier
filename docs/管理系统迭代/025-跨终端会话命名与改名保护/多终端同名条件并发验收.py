"""Race independent authenticated HTTP edits against an in-flight session turn."""
import asyncio
import math
import runpy
import socket
import statistics
import tempfile
import time
from pathlib import Path

import httpx
import uvicorn

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT
from local_qwen.gateway import create_app


async def main():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0
    async def upstream(request):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return httpx.Response(200,json={"choices":[{"message":{"content":"受控回答"}}]})

    with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
        accounts = Accounts(Path(tmp))
        a, b = [{"Authorization":"Bearer "+accounts.issue(name)} for name in ("整理者","旁观者")]
        engine = runpy.run_path(str(REPO_ROOT/"tests/test_scheduler.py"))["FakeBackend"]()
        app = create_app(accounts,engine,transport=httpx.MockTransport(upstream))
        listener.bind(("127.0.0.1",0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app,log_level="error",access_log=False))
        worker = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(.01)
            limits = httpx.Limits(max_connections=96,max_keepalive_connections=80)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",limits=limits,timeout=20,
                                         trust_env=False,headers=a) as client:
                delays = []
                for wave in range(5):
                    entered.clear()
                    release.clear()
                    sid = (await client.post("/api/sessions",json={"model":"l1"})).json()["id"]
                    path = "/api/sessions/"+sid
                    base = "上一版"
                    (await client.patch(path,json={"title":base,"expected_title":""})).raise_for_status()
                    async def edit(title):
                        begin = time.perf_counter()
                        r = await client.patch(path,json={"title":title,"expected_title":base})
                        return title, r, (time.perf_counter()-begin)*1000
                    turn_body = {"content":f"波次 {wave}"}
                    key = {"Idempotency-Key":"turn"}
                    turn = asyncio.create_task(client.post(path+"/turns",headers=key,json=turn_body))
                    try:
                        await asyncio.wait_for(entered.wait(),4)
                        changes = [asyncio.create_task(edit(f"终端 {i}")) for i in range(32)]
                        await asyncio.wait(changes,return_when=asyncio.FIRST_COMPLETED)
                        release.set()
                        results = await asyncio.gather(*changes)
                        winner, = [title for title,r,_ in results if r.status_code == 200]
                        conflict = [r for _,r,_ in results if r.status_code == 412]
                        assert len(conflict) == 31 and all(r.json()["current_title"]==winner for r in conflict)
                        delays.extend(t for _,_,t in results)
                        replies = await asyncio.gather(*(edit(winner) for _ in range(32)))
                        assert all(r.status_code==200 and r.json()["title"]==winner for _,r,_ in replies)
                        bad = await client.patch(path,headers=b,json={"expected_title":base,"title":winner})
                        assert bad.status_code==404 and winner not in bad.text
                        assert (await turn).json()["content"]=="受控回答"
                        assert (await client.post(path+"/turns",headers=key,json=turn_body)).json()["content"]=="受控回答"
                        transcript = (await client.get(path+"/export",params={"format":"json"})).json()
                        assert len(transcript["messages"])==2 and transcript["session"]["title"]==winner
                        head = (await client.get("/api/status",params={"session_id":sid})).json()
                        assert not head["requests"] and head["session"]["title"]==winner
                        print(f"第 {wave+1} 轮，32 次竞争仅一次取得新标题，其余 31 个均收到同一现名。"
                              f"32 次目标相同的重试成功，另一个账号收到 404，会话恰有一轮。",flush=True)
                    finally:
                        release.set()
                        await turn
                assert calls==5 and engine.starts==["l1"]
                delays.sort()
                print(f"160 个竞争写请求的 TCP 往返毫秒，中位数 {statistics.median(delays):.1f}，"
                      f"P95 {delays[math.ceil(len(delays)*.95)-1]:.1f}，最大 {max(delays):.1f}。"
                      "5 次受控推理与 5 次回执重放只调用上游 5 次。",flush=True)
        finally:
            release.set()
            server.should_exit = True
            await worker


if __name__ == "__main__":
    asyncio.run(main())
