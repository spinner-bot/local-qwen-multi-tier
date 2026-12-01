"""Disconnect the actual remote client after generation and before SQLite can commit."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT
from local_qwen.gateway import create_app
from local_qwen.store import ConversationStore

sys.path.insert(0, str(REPO_ROOT / "tests"))
from test_scheduler import FakeBackend
from test_turn_stream import Chunks, DONE, event


def main():
    with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
        accounts = Accounts(Path(tmp)/"state")
        token = accounts.issue("断线演练")
        store = accounts.workspace(accounts.lookup(token))
        calls = []
        def backend(req):
            streaming = json.loads(req.content)["stream"]
            calls.append(streaming)
            if streaming:
                return httpx.Response(200, stream=Chunks([event("跨端答复", "stop"), DONE]))
            return httpx.Response(200, json={"choices":[{"message":{"content":"跨端答复"}}]})

        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_app(accounts, FakeBackend(), transport=httpx.MockTransport(backend))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets":[listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.04)
            assert server.started
            with httpx.Client(base_url=url, headers={"Authorization":"Bearer "+token}, timeout=8) as api:
                for mode in ("--no-stream", "--stream"):
                    sid = store.create_session("l1")
                    route = "/api/sessions/" + sid
                    cli = [REPO_ROOT/"scripts/qwen-remote", "--url", url, "--json", "chat", "--session", sid,
                           "--request-key", "commit-retry", "--prompt", "继续", mode]
                    env = {**os.environ, "QWEN_MANAGER_TOKEN":token}
                    entered = threading.Event()
                    original = ConversationStore.append_turn
                    def writing(instance, *args, **kwargs):
                        entered.set()
                        return original(instance, *args, **kwargs)
                    prior_calls = len(calls)
                    with closing(sqlite3.connect(store.path)) as writer, patch.object(ConversationStore, "append_turn", writing):
                        writer.execute("BEGIN IMMEDIATE")
                        with subprocess.Popen(cli, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as client:
                            try:
                                assert entered.wait(3), "未进入提交阶段"
                            finally:
                                client.terminate()
                                client.wait(timeout=3)
                        for _ in range(70):
                            if not api.get("/api/status").json()["requests"]:
                                break
                            time.sleep(.02)
                        else:
                            raise AssertionError("断线后调度资源未释放")
                        assert api.delete(route).status_code == 409
                        assert api.post(route+"/turns", headers={"Idempotency-Key":"commit-retry"},
                                        json={"content":"继续"}).status_code == 409
                        assert api.get(route).json()["messages"] == []
                        writer.rollback()
                        for _ in range(100):
                            if len(api.get(route).json()["messages"]) == 2:
                                break
                            time.sleep(.03)
                        else:
                            raise AssertionError("写锁释放后未完成提交")
                    retry_cli = [*cli[:-1], "--stream" if mode == "--no-stream" else "--no-stream"]
                    replay = json.loads(subprocess.check_output(retry_cli, env=env, text=True, stderr=subprocess.PIPE))
                    assert replay["content"] == "跨端答复" and len(calls)-prior_calls == 1
                    assert len(api.get(route).json()["messages"]) == 2
                    print(f"{mode}: CLI 在落库时断线，额度已释放。待提交时删除与同键再发均得 409；"
                          "解锁后跨格式同键取回应答，模型调用 1 次，历史 2 条。", flush=True)
        finally:
            server.should_exit = True
            thread.join(8)
            assert not thread.is_alive(), "测试网关仍在运行"


if __name__ == "__main__":
    main()
