"""Seed a workspace with the actual R027 gateway and replay its receipt after the migration."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT
from local_qwen.gateway import create_app


class Engine:
    url = "http://local.test/v1"
    headers = {}
    alive = False

    async def start(self, tier):
        self.alive = True

    async def stop(self):
        self.alive = False


def seed(state):
    accounts = Accounts(state)
    token = accounts.issue("旧回执")
    store = accounts.workspace(accounts.lookup(token))
    sid = store.create_session("l1")
    for i in range(24):
        store.append_turn(sid, f"旧问题{i}", f"旧回答{i}")
    def model(request):
        if len(json.loads(request.content)["messages"]) > 22:
            return httpx.Response(400, json={"error":{"code":"context_length_exceeded"}})
        return httpx.Response(200,json={"choices":[{"message":{"content":"旧确认"}}]})
    with TestClient(create_app(accounts, Engine(), transport=httpx.MockTransport(model))) as api:
        result = api.post("/api/sessions/"+sid+"/turns",json={"content":"旧问题"},
                          headers={"Authorization":"Bearer "+token,"Idempotency-Key":"old"}).json()
    assert result == {"role":"assistant","content":"旧确认","omitted_history_turns":10}
    return token, sid, result


def upgrade():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        old = root / "r027"
        subprocess.run(["git","clone","--quiet","--no-hardlinks",REPO_ROOT,old],check=True)
        subprocess.run(["git","-C",old,"checkout","--quiet","--detach","ec32c4e6c52ebe8b2f361f2e0acea169a66541be"],check=True)
        state = root/"state"
        output = subprocess.check_output([sys.executable,Path(__file__).resolve(),"seed",state],
                                         cwd=old,env={**os.environ,"PYTHONPATH":str(old/"src")},text=True)
        token, sid, old_reply = json.loads(output)
        requests = []
        def model(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200,json={"choices":[{"message":{"content":"新确认"}}]})
        with TestClient(create_app(Accounts(state), Engine(), transport=httpx.MockTransport(model))) as api:
            api.headers["Authorization"] = "Bearer " + token
            route = "/api/sessions/" + sid
            for media in ("application/json","application/x-ndjson"):
                response = api.post(route+"/turns", headers={"Idempotency-Key":"old","Accept":media},json={"content":"旧问题"})
                response.raise_for_status()
                if media == "application/json":
                    assert response.json() == old_reply
                else:
                    assert json.loads(response.content.splitlines()[-1]) == {"type":"done","omitted_history_turns":10}
            assert not requests
            old_rows = api.get(route+"/export?format=json").json()["messages"]
            assert len(old_rows)==50 and all("history_context" not in r for r in old_rows)
            new_reply = api.post(route+"/turns",json={"content":"新问题"}).json()
            assert len(requests)==1 and new_reply["history_context"] == {"total_turns":25,"included_turns":20}
            rows = api.get(route+"/export?format=json").json()["messages"]
            assert rows[:50] == old_rows and rows[-1]["history_context"] == new_reply["history_context"]
            print("真实 R027 网关写入 24 轮后的旧回执。升级后普通与流式重放均保留原缩窗计数 10，模型调用 0 次。")
            print("50 条旧消息没有附加推测的历史范围。新增无请求键的问答记录 20/25，旧消息逐项相同。")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "seed":
        print(json.dumps(seed(Path(sys.argv[2]))))
    else:
        upgrade()
