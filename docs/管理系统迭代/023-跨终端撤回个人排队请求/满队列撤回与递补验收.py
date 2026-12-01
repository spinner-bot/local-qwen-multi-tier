"""Exercise the real HTTP gateway at its 32-request capacity with a controlled upstream."""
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
from local_qwen.config import REPO_ROOT
from local_qwen.gateway import create_app


async def wave(api, headers, entered, release, seen):
    def post(who, tier, text):
        return api.post("/v1/chat/completions", headers=headers[who], json={
            "model": tier, "messages": [{"role": "user", "content": text}]})

    async def status(who):
        response = await api.get("/api/status", headers=headers[who])
        response.raise_for_status()
        return response.json()

    async def snapshot(count):
        async with asyncio.timeout(10):
            while True:
                first, second = await asyncio.gather(status(1), status(2))
                rows = sorted([(r["queue_position"], who, r["id"])
                               for who, data in ((1, first), (2, second)) for r in data["requests"]])
                if len(rows) == count and first["waiting"] == second["waiting"] == count:
                    assert [position for position, _, _ in rows] == list(range(1, count+1))
                    return [(who, rid) for _, who, rid in rows]
                await asyncio.sleep(.01)

    async def withdraw(who, rid):
        start = time.perf_counter()
        response = await api.delete("/api/queue/"+rid, headers=headers[who])
        elapsed = (time.perf_counter()-start)*1000
        assert response.json() == {"id": rid, "state": "withdrawn"}
        assert response.status_code == 200
        return elapsed

    async def overflow():
        response = await post(0, "l2", "overflow")
        assert response.status_code == 429 and response.json()["code"] == "queue_full"
        assert int(response.headers["Retry-After"]) > 0

    jobs = {}
    def submit(label, owner):
        jobs[label] = asyncio.create_task(post(owner, "l2", label))

    entered.clear()
    release.clear()
    seen.clear()
    holder = asyncio.create_task(post(0, "l1", "holder"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        for i in range(31):
            submit(f"original-{i}", 1+i%2)
        initial = await snapshot(31)
        await asyncio.gather(*(overflow() for _ in range(8)))
        # Probe another user's actual ID and an absent ID with the same credentials.
        owner, rid = initial[0]
        foreign, unknown = await asyncio.gather(
            api.delete("/api/queue/"+rid, headers=headers[3-owner]),
            api.delete("/api/queue/missing", headers=headers[3-owner]))
        assert foreign.status_code == unknown.status_code == 404 and foreign.json() == unknown.json()
        dropped = initial[::2]
        kept = initial[1::2]
        delays = await asyncio.gather(*(withdraw(who, rid) for who, rid in dropped))
        assert await snapshot(len(kept)) == kept
        for i in range(len(dropped)):
            submit(f"replacement-{i}", 1+i%2)
        filled = await snapshot(31)
        assert filled[:len(kept)] == kept and len(set(filled)) == 31
        assert not set(dropped).intersection(filled)
        await overflow()
        assert seen == ["holder"]
        release.set()
        replies = await asyncio.gather(*jobs.values())
        admitted_ids = {rid for _, rid in filled}
        withdrawn_ids = {rid for _, rid in dropped}
        expected_upstream = {"holder"}
        received_ids = set()
        for label, response in zip(jobs, replies):
            rid = response.headers["X-Request-ID"]
            assert rid not in received_ids
            received_ids.add(rid)
            if rid in withdrawn_ids:
                assert response.status_code == 409 and response.json()["code"] == "request_withdrawn"
            else:
                assert rid in admitted_ids and response.status_code == 200
                assert response.json()["choices"][0]["message"]["content"] == label
                expected_upstream.add(label)
        assert received_ids == withdrawn_ids | admitted_ids
        assert set(seen) == expected_upstream and len(seen) == len(expected_upstream) == 32
        assert (await holder).status_code == 200
        for who in range(3):
            final = await status(who)
            assert (final["active"], final["waiting"], final["requests"]) == (0, 0, [])
        return delays
    finally:
        release.set()
        await asyncio.gather(holder, *jobs.values(), return_exceptions=True)


async def main():
    entered, release = asyncio.Event(), asyncio.Event()
    seen = []
    async def reply(request):
        body = json.loads(request.content)
        text = body["messages"][-1]["content"]
        seen.append(text)
        if body["model"] == "l1":
            entered.set()
            await release.wait()
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

    with tempfile.TemporaryDirectory() as root, socket.socket() as listener:
        accounts = Accounts(Path(root))
        headers = []
        for name in ("占用模型", "终端甲", "终端乙"):
            headers.append({"Authorization": "Bearer "+accounts.issue(name)})
            accounts.configure(name, limit=32)
        engine = runpy.run_path(str(REPO_ROOT/"tests/test_scheduler.py"))["FakeBackend"]()
        app = create_app(accounts, engine, transport=httpx.MockTransport(reply))
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        service = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(.01)
            limits = httpx.Limits(max_connections=128, max_keepalive_connections=80)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", limits=limits,
                                         timeout=20, trust_env=False) as api:
                all_delays = []
                for i in range(3):
                    delays = await wave(api, headers, entered, release, seen)
                    all_delays.extend(delays)
                    print(f"第 {i+1} 轮：32 个在途，9 个超额返回 429，16 个撤回、16 个递补。"
                          f"保留者队列顺序一致，全部原请求回执已配对，结束时三账号在途均为零。")
                all_delays.sort()
                p95 = all_delays[math.ceil(len(all_delays)*.95)-1]
                print(f"48 次并发撤回 HTTP 往返（毫秒）：中位数 {statistics.median(all_delays):.1f}，"
                      f"P95 {p95:.1f}，最大值 {max(all_delays):.1f}。")
                assert engine.starts == ["l1", "l2"]*3
                print("共检查 144 个已接纳原请求及 27 个满额回执。受控后端每轮仅启动 L1、L2 各一次。")
        finally:
            release.set()
            server.should_exit = True
            await service


if __name__ == "__main__":
    asyncio.run(main())
