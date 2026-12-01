"""Drive the production gateway over loopback using a controllable model backend."""
import asyncio
import json
import socket
import tempfile
from pathlib import Path

import httpx
import uvicorn

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app


class Engine:
    url = "http://test/v1"
    headers = {}
    alive = False

    def __init__(self):
        self.starts = []

    async def start(self, tier):
        self.starts.append(tier.name)
        self.alive = True

    async def stop(self):
        self.alive = False


async def until(check):
    async with asyncio.timeout(10):
        while True:
            result = await check()
            if result:
                return result
            await asyncio.sleep(.01)


async def exercise(client, headers, gate, engine):
    async def submit(user, model):
        return await client.post("/v1/chat/completions", headers=headers[user],
                                 json={"model":model,"messages":[{"role":"user","content":"测试"}]})

    async def status(user):
        response = await client.get("/api/status", headers=headers[user])
        response.raise_for_status()
        return response.json()

    async def population(active, waiting):
        report = await status(0)
        return report["active"] == active and report["waiting"] == waiting

    tasks = [asyncio.create_task(submit(0, "l1"))]
    try:
        await until(lambda: population(1, 0))
        # Eight requests per account, with one L1 holder and 31 L2 waiters.
        tasks.extend(asyncio.create_task(submit(i % 4, "l2")) for i in range(1, 32))
        await until(lambda: population(1, 31))
        reports = await asyncio.gather(*(status(i) for i in range(5)))
        records = [r for report in reports for r in report["requests"]]
        assert [len(report["requests"]) for report in reports] == [8,8,8,8,0]
        assert len({r["id"] for r in records}) == 32
        assert sorted(r["queue_position"] for r in records if r["state"] == "queued") == list(range(1,32))
        assert (await submit(0, "l2")).status_code == 429
        assert (await submit(4, "l2")).status_code == 429
        print("32 个在途请求，4 个身份各可见自己的 8 项，第五个身份可见 0 项；排队 1–31 连续，超额返回 429")
        cancelled = tasks[4:12]
        for task in cancelled:
            task.cancel()
        ended = await asyncio.gather(*cancelled, return_exceptions=True)
        assert all(isinstance(result, asyncio.CancelledError) for result in ended)
        await until(lambda: population(1, 23))
        reports = await asyncio.gather(*(status(i) for i in range(4)))
        assert all(len(report["requests"]) == 6 for report in reports)
        remaining = [r for report in reports for r in report["requests"] if r["state"] == "queued"]
        assert sorted(r["queue_position"] for r in remaining) == list(range(1, 24))
        ids = {r["id"] for report in reports for r in report["requests"]}
        replacement = asyncio.create_task(submit(4, "l2"))
        tasks.append(replacement)
        await until(lambda: population(1, 24))
        new, = (await status(4))["requests"]
        assert new["queue_position"] == 24
        ids.add(new["id"])
        print("8 个排队连接关闭后，原四个账号各余 6 项，队列缩至 1–23，第五个身份的新请求排第 24 位")
        gate.set()
        results = await asyncio.gather(*(task for task in tasks if task not in cancelled))
        assert all(response.status_code == 200 for response in results)
        assert {response.headers["X-Request-ID"] for response in results} == ids
        assert engine.starts == ["l1", "l2"]
        assert await population(0, 0)

        async def idle():
            return (await status(0))["model"] is None
        await until(idle)
        print("25 个保留请求全部完成，状态编号与响应一致，模型共启动两次，回到待机")
    finally:
        gate.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def main():
    with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
        accounts = Accounts(Path(tmp))
        headers = []
        for i in range(5):
            name = f"user{i}"
            headers.append({"Authorization":"Bearer "+accounts.issue(name)})
            accounts.configure(name, limit=8)
        gate = asyncio.Event()
        engine = Engine()

        async def backend(req):
            if json.loads(req.content)["model"] == "l1":
                await gate.wait()
            return httpx.Response(200, json={"choices":[{"message":{"content":"完成"}}]})

        app = create_app(accounts, engine, transport=httpx.MockTransport(backend), idle=.2)
        listener.bind(("127.0.0.1", 0))
        url = "http://127.0.0.1:" + str(listener.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        server_task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(.01)
            async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=20) as client:
                await exercise(client, headers, gate, engine)
        finally:
            server.should_exit = True
            await server_task


if __name__ == "__main__":
    asyncio.run(main())
