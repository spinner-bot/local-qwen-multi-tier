"""Compare actual model inputs with gateway receipts on the pre-upgrade or current checkout."""
import argparse
import json
import tempfile
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app


class Engine:
    alive = False
    url = "http://local.test/v1"
    headers = {}

    async def start(self, tier):
        self.alive = True

    async def stop(self):
        self.alive = False


def main(legacy):
    with tempfile.TemporaryDirectory() as temp:
        accounts = Accounts(Path(temp))
        token = accounts.issue("对照")
        store = accounts.workspace(accounts.lookup(token))
        for streaming, capacity in ((False, 20), (True, 5)):
            sid = store.create_session("l1")
            for i in range(24):
                store.append_turn(sid, f"问题{i+1}", f"回答{i+1}")
            attempts = []
            def model(request):
                messages = json.loads(request.content)["messages"]
                assert messages[0]["role"] == "system" and messages[-1]["content"] == "继续"
                history = messages[1:-1]
                attempts.append(len(history)//2)
                if attempts[-1] > capacity:
                    return httpx.Response(400, json={"error":{"code":"context_length_exceeded"}})
                assert [row["content"] for row in history[::2]] == [f"问题{i+1}" for i in range(24-capacity,24)]
                if streaming:
                    event = {"choices":[{"delta":{"content":"好"}, "finish_reason":"stop"}]}
                    return httpx.Response(200, content="data: "+json.dumps(event)+"\n\ndata: [DONE]\n\n")
                return httpx.Response(200, json={"choices":[{"message":{"content":"好"}}]})

            with TestClient(create_app(accounts, Engine(), transport=httpx.MockTransport(model))) as api:
                api.headers["Authorization"] = "Bearer " + token
                if streaming:
                    api.headers["Accept"] = "application/x-ndjson"
                response = api.post("/api/sessions/"+sid+"/turns", json={"content":"继续"})
                response.raise_for_status()
                receipt = json.loads(response.content.splitlines()[-1]) if streaming else response.json()
                assert receipt["omitted_history_turns"] == 20-capacity
                if legacy:
                    assert "history_context" not in receipt
                else:
                    assert receipt["history_context"] == {"total_turns":24,"included_turns":capacity}
                print("流式" if streaming else "普通", "已有 24 轮，各次模型输入历史轮数", attempts,
                      "共省略",24-capacity,"轮；回执",json.dumps(receipt,ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--legacy", action="store_true")
    main(parser.parse_args().legacy)
