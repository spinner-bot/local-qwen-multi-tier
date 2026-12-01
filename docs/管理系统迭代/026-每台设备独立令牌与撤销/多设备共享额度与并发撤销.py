"""Load the real gateway over TCP while modifying device credentials in its online account database."""
import asyncio
import json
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
from local_qwen.backup import backup, restore
from local_qwen.config import REPO_ROOT
from local_qwen.gateway import create_app


async def main():
    held = 0
    calls = 0
    entered, release = asyncio.Event(), asyncio.Event()
    async def infer(request):
        nonlocal held, calls
        calls += 1
        if json.loads(request.content)["messages"][0]["content"]=="hold":
            held += 1
            if held==4:
                entered.set()
            try:
                await release.wait()
            finally:
                held -= 1
        return httpx.Response(200,json={"choices":[{"message":{"content":"ok"}}]})

    with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
        root = Path(tmp)
        accounts = Accounts(root/"manager")
        master = accounts.issue("林")
        accounts.issue("周")
        peer = accounts.issue_device("周","屏幕0")
        accounts.configure("林",limit=4,models="l1")
        names = [f"屏幕{i}" for i in range(32)]
        keys = [accounts.issue_device("林",name) for name in names]
        engine = runpy.run_path(str(REPO_ROOT/"tests/test_scheduler.py"))["FakeBackend"]()
        app = create_app(accounts,engine,transport=httpx.MockTransport(infer))
        listener.bind(("127.0.0.1",0))
        server = uvicorn.Server(uvicorn.Config(app,log_level="error",access_log=False))
        worker = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(.01)
            url = f"http://127.0.0.1:{listener.getsockname()[1]}"
            limits = httpx.Limits(max_connections=96,max_keepalive_connections=72)
            async with httpx.AsyncClient(base_url=url,limits=limits,timeout=20,trust_env=False) as client:
                def auth(key):
                    return {"Authorization":"Bearer "+key}
                async def ask(key,prompt):
                    return await client.post("/v1/chat/completions",headers=auth(key),
                                             json={"model":"l1","messages":[{"role":"user","content":prompt}]})
                async def status(key):
                    start = time.perf_counter()
                    response = await client.get("/api/status",headers=auth(key))
                    return response, (time.perf_counter()-start)*1000

                delays = []
                for wave in range(3):
                    entered.clear()
                    release.clear()
                    active = [asyncio.create_task(ask(key,"hold")) for key in keys[:4]]
                    try:
                        await asyncio.wait_for(entered.wait(),8)
                        excess = await asyncio.gather(*(ask(key,"excess") for key in keys[4:]))
                        assert all(r.status_code==429 and r.json()["code"]=="queue_full" for r in excess)
                        assert (await ask(peer,"other")).is_success
                        arch = root/f"round-{wave}.zip"
                        *removed, _ = await asyncio.gather(
                            *(asyncio.to_thread(accounts.revoke_device,"林",n) for n in names[::2]),
                            asyncio.to_thread(backup,accounts.root,arch))
                        assert all(removed)
                        checks = await asyncio.gather(*(status(key) for key in keys))
                        for i,(r,elapsed) in enumerate(checks):
                            if i%2:
                                assert r.is_success and r.json()["device"]==names[i] and len(r.json()["requests"])==4
                            else:
                                assert r.status_code==401
                            delays.append(elapsed)
                        sr, _ = await status(peer)
                        assert sr.is_success and sr.json()["user"]=="周" and not sr.json()["requests"]
                        assert (await status(master))[0].is_success

                        old = list(keys)
                        keys = await asyncio.gather(*(asyncio.to_thread(accounts.issue_device,"林",n,rotate=True)
                                                     for n in names))
                        previous = await asyncio.gather(*(status(key) for key in old))
                        assert all(r.status_code==401 for r,_ in previous)
                        fresh = await asyncio.gather(*(status(key) for key in keys))
                        assert [r.json()["device"] for r,_ in fresh]==names
                        recovered = Accounts(await asyncio.to_thread(restore,arch,root))
                        assert len(recovered.list_devices("林"))==32
                        assert not any(d["enabled"] for d in recovered.list_devices("林"))
                        assert all(recovered.lookup(k) is None for k in (*keys,*old,master,peer))
                    finally:
                        release.set()
                        results = await asyncio.gather(*active)
                    assert all(r.is_success for r in results)
                    assert not (await status(keys[0]))[0].json()["requests"]
                    print(f"第 {wave+1} 轮。32 台设备共同限额 4，额外 28 份请求均为 429，另一账号成功。"
                          "并发撤销 16 台后，旧凭据按设备准确返回 16 个 401 和 16 个 200。"
                          "换发 32 台后新凭据全部可用，原在途工作均完成，在线备份恢复后所有设备默认停用。",flush=True)
                assert calls==15 and engine.starts==["l1"]
                delays.sort()
                print(f"96 次并发状态读取（含 401 与 200）的本机 TCP 往返毫秒，"
                      f"中位数 {statistics.median(delays):.1f}，P95 {delays[math.ceil(len(delays)*.95)-1]:.1f}，"
                      f"最大 {max(delays):.1f}。受控上游共接收 15 次推理，加载一次。",flush=True)
        finally:
            release.set()
            server.should_exit = True
            await worker


if __name__=="__main__":
    asyncio.run(main())
