import json
import tempfile
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.backend import Unavailable
from local_qwen.gateway import create_app
from test_scheduler import FakeBackend


class GatewayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.accounts = Accounts(Path(tmp.name))
        self.auth = {"Authorization": "Bearer " + self.accounts.issue("alice")}
        self.engine = FakeBackend()
        self.seen = []
        def upstream(request):
            self.seen.append(request)
            data = json.loads(request.content)
            if data["stream"]:
                return httpx.Response(200, content=b'data: [DONE]\n\n')
            return httpx.Response(200, json={"choices":[{"message":{"content":"ok"}}]})
        self.client = self.enter_client(create_app(self.accounts, self.engine, transport=httpx.MockTransport(upstream)))
        self.body = {"model":"l2","messages":[{"role":"user","content":"hello"}]}

    def enter_client(self, app):
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def test_list_auth_and_validation_do_not_allocate(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.get("/v1/models").status_code, 401)
        self.assertEqual(len(self.client.get("/v1/models", headers=self.auth).json()["data"]), 6)
        for body, code in [({**self.body,"model":"missing"},404), ({**self.body,"messages":[]},422)]:
            response = self.client.post("/v1/chat/completions", headers=self.auth, json=body)
            self.assertEqual(response.status_code, code)
        self.assertEqual(self.engine.starts, [])

    def test_rejected_completions_get_unique_gateway_ids_before_scheduling(self):
        replies = [self.client.post("/v1/chat/completions", json=self.body),
                   self.client.post("/v1/chat/completions", headers=self.auth, json={}),
                   self.client.post("/v1/chat/completions", headers=self.auth, content=b"x" * (1024**2 + 1))]
        self.assertEqual([r.status_code for r in replies], [401, 422, 413])
        ids = {r.headers["X-Request-ID"] for r in replies}
        self.assertEqual(len(ids), 3)
        self.assertTrue(all(len(i) == 32 for i in ids))
        self.assertFalse(self.engine.starts)

    def test_json_and_stream_proxy_preserve_upstream_credentials(self):
        for stream in [False, True]:
            response = self.client.post("/v1/chat/completions", headers=self.auth, json={**self.body,"stream":stream})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.headers["x-request-id"])
            if stream:
                self.assertEqual(response.content, b"data: [DONE]\n\n")
            else:
                self.assertEqual(response.json()["choices"][0]["message"]["content"], "ok")
        self.assertEqual(self.engine.starts, ["l2"])
        self.assertEqual(self.seen[0].headers["Authorization"], "Bearer private")
        self.assertEqual(self.client.get("/api/status",headers=self.auth).json()["active"], 0)
        self.accounts.revoke("alice")
        self.assertEqual(self.client.post("/v1/chat/completions", headers=self.auth, json=self.body).status_code,401)

    def test_failed_load_releases_user_and_model(self):
        async def fail(tier):
            raise Unavailable("资源忙")
        self.engine.start = fail
        response = self.client.post("/v1/chat/completions", headers=self.auth, json=self.body)
        self.assertEqual(response.status_code,503)
        self.assertFalse(self.engine.alive)
        self.assertEqual(self.client.get("/api/status",headers=self.auth).json()["waiting"],0)
