"""Standalone remote CLI over a real loopback HTTP socket and durable session receipts."""
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx
import uvicorn

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


class RemoteClientTest(unittest.TestCase):
    def test_terminal_browser_and_restart_share_a_single_copy_of_each_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts = Accounts(Path(tmp))
            token = accounts.issue("remote")
            calls = []
            def reply(req):
                calls.append(json.loads(req.content))
                return httpx.Response(200,json={"choices":[{"message":{"content":"已收到"}}]})
            env = {**os.environ,"QWEN_MANAGER_TOKEN":token}
            def shell(*args, ok=True):
                result = subprocess.run([REPO_ROOT/"scripts/qwen-remote","--url",url,"--json",*args],
                                        env=env, text=True,stdin=subprocess.DEVNULL,capture_output=True,timeout=10)
                if ok:
                    self.assertEqual(result.returncode,0,result.stderr)
                    return json.loads(result.stdout)
                self.assertNotEqual(result.returncode,0)
                return result.stderr
            for run in range(2):
                with socket.socket() as listener:
                    listener.bind(("127.0.0.1",0))
                    url = f"http://127.0.0.1:{listener.getsockname()[1]}"
                    app = create_app(accounts,FakeBackend(),transport=httpx.MockTransport(reply))
                    server = uvicorn.Server(uvicorn.Config(app,log_level="error",access_log=False))
                    thread = threading.Thread(target=server.run,kwargs={"sockets":[listener]})
                    thread.start()
                    try:
                        for _ in range(100):
                            if server.started:
                                break
                            time.sleep(.02)
                        if run == 0:
                            shell("remember","测站","北站","--project","观测")
                            first = shell("chat","--model","l1","--project","观测","--prompt","你好")
                            sid = first["session"]
                            self.assertEqual(first["content"],"已收到")
                            self.assertIn("北站",calls[0]["messages"][0]["content"])
                            self.assertEqual(shell("sessions")[0]["id"],sid)
                        else:
                            self.assertEqual(shell("memories","--project","观测")[0]["value"],"北站")
                        args = ("chat","--session",sid,"--request-key","turn-2","--prompt")
                        self.assertEqual(shell(*args,"继续")["content"],"已收到")
                        self.assertIn("409",shell(*args,"另一问题",ok=False))
                        matches = shell("sessions", "--search", "已收到")
                        self.assertEqual([row["id"] for row in matches], [sid])
                        self.assertEqual(matches[0]["match_excerpt"], "已收到")
                        self.assertEqual(shell("sessions", "--search", "观测", "--offset", "1"), [])
                        self.assertEqual(shell("sessions", "--search", "%_"), [])
                        self.assertEqual(len(calls),2)
                        self.assertEqual([m["content"] for m in shell("history",sid)],
                                         ["你好","已收到","继续","已收到"])
                        with httpx.Client(trust_env=False,headers={"Authorization":"Bearer "+token}) as browser:
                            self.assertEqual(len(browser.get(url+"/api/sessions/"+sid).json()["messages"]),4)
                        if run:
                            branch = shell("fork",sid,"--model","l1")["id"]
                            seen = shell("status","--session",branch)["session"]
                            args = ["delete",branch,"--if-latest",str(seen["latest_id"])]
                            self.assertIn("非交互",shell("delete",branch,ok=False))
                            self.assertIn("一起提供",shell(*args,ok=False))
                            shell("rename",branch,"更新标题")
                            self.assertIn("412",shell(*args,"--if-title",seen["title"],ok=False))
                            self.assertEqual(len(shell("history",branch)),4)
                            self.assertEqual(shell(*args,"--if-title","更新标题"),{"id":branch,"deleted":True})
                            self.assertEqual(len(shell("history",sid)),4)
                            self.assertEqual(len(calls),2)
                            self.assertEqual(shell("forget","测站","--project","观测"),{"deleted":True})
                            accounts.revoke("remote")
                            self.assertIn("401",shell("models",ok=False))
                    finally:
                        server.should_exit = True
                        thread.join(10)
                        self.assertFalse(thread.is_alive())
