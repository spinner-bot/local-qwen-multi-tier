"""Race named devices on a loopback gateway. Only retry busy responses with the original snapshot."""
import asyncio
import collections
import os
import runpy
import tempfile
from pathlib import Path

import httpx
from local_qwen.accounts import Accounts


async def compete(url, tokens, path, reviews):
    ready = asyncio.Event()
    tries = collections.Counter()
    async with httpx.AsyncClient(base_url=url,trust_env=False,timeout=20) as client:
        async def send(token,review):
            await ready.wait()
            for attempt in range(100):
                response = await client.post(path+"/delete",headers={"Authorization":"Bearer "+token},json=review)
                tries[response.status_code]+=1
                if response.status_code!=409:
                    return response
                await asyncio.sleep(min(.002*(attempt+1),.05))
            raise AssertionError("会话持续忙")
        jobs = [asyncio.create_task(send(token,review)) for token,review in zip(tokens,reviews,strict=True)]
        ready.set()
        results = await asyncio.gather(*jobs)
    return results,dict(sorted(tries.items()))


def main():
    admin = runpy.run_path(str(Path(__file__).resolve().parents[1]/"010-工作区备份与恢复/在线恢复验收.py"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        accounts = Accounts(root/"state")
        master = accounts.issue("并发组")
        peer = accounts.issue("另一账号")
        tokens = [accounts.issue_device("并发组",f"终端-{i}") for i in range(32)]
        store = accounts.workspace(accounts.lookup(master))
        with admin["gateway"]({**os.environ,"QWEN_MANAGER_HOME":str(root/"state")}) as api:
            api.headers["Authorization"]="Bearer "+master
            for round_n in range(1,4):
                sid = store.create_session("l1")
                path = "/api/sessions/"+sid
                empty = {"title":"","latest_id":0}
                store.append_turn(sid,"初始交接","已阅",request_key="stable",fingerprint="record")
                original = api.get("/api/status",params={"session_id":sid}).json()["session"]
                store.rename_session(sid,"已复核",original["title"])
                stale = [empty if i%2 else {"title":original["title"],"latest_id":original["latest_id"]} for i in range(32)]
                results,busy = asyncio.run(compete(str(api.base_url),tokens,path,stale))
                assert all(r.status_code==412 and r.json()["current"]["title"]=="已复核" for r in results)
                assert store.receipt(sid,"stable")["content"]=="已阅"
                fresh = {"title":"已复核","latest_id":original["latest_id"]}
                foreign = api.post(path+"/delete",headers={"Authorization":"Bearer "+peer},json=fresh)
                assert foreign.status_code==404 and "current" not in foreign.json()
                results,done = asyncio.run(compete(str(api.base_url),tokens,path,[fresh]*32))
                assert collections.Counter(r.status_code for r in results)=={204:1,404:31}
                status = api.get("/api/status").json()
                assert not status["active"] and not status["waiting"] and status["model"] is None
                print("第",round_n,"组；过期条件响应",busy,"；已核对条件响应",done,"。")
        print("三组共 96 份过期审阅全部保住数据，96 份有效审阅仅有三次实际删除。重试沿用原条件，网关始终待机。")


if __name__=="__main__":
    main()
