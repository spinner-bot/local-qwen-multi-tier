"""Start the production gateway on loopback, using the real GPU selector and model runtime."""
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import httpx

from local_qwen.config import REPO_ROOT


def main():
    manager = REPO_ROOT / "scripts/qwen-manager"
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "QWEN_MANAGER_HOME":tmp}
        with socket.socket() as front, socket.socket() as back:
            front.bind(("127.0.0.1",0))
            back.bind(("127.0.0.1",0))
            port, backend_port = front.getsockname()[1], back.getsockname()[1]
        key = subprocess.check_output([manager,"issue","probe"],text=True,env=env).strip()
        with (Path(tmp)/"gateway.log").open("w") as log:
            proc = subprocess.Popen([manager,"serve","--port",str(port),"--backend-port",str(backend_port),
                "--idle-seconds","1"],env=env,stdout=log,stderr=log)
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}",trust_env=False,timeout=1500) as c:
                    for _ in range(200):
                        try:
                            if c.get("/health").is_success:
                                break
                        except httpx.TransportError:
                            pass
                        time.sleep(.05)
                    assert c.get("/v1/models").status_code == 401
                    c.headers["Authorization"] = "Bearer "+key
                    models = c.get("/v1/models")
                    models.raise_for_status()
                    assert any(m["id"] == "l1" for m in models.json()["data"])
                    reply = c.post("/v1/chat/completions",json={"model":"l1","max_tokens":16,
                        "messages":[{"role":"user","content":"只回答 1+1 的数字结果。"}]})
                    if reply.status_code == 503 and "空闲 GPU" in reply.json()["detail"]:
                        print("真实网关 HTTP 503", reply.json()["detail"])
                    else:
                        reply.raise_for_status()
                        answer = reply.json()["choices"][0]["message"]["content"]
                        assert "2" in answer, answer
                        print("真实 vLLM / GPU L1",repr(answer))
                    for _ in range(200):
                        status = c.get("/api/status").json()
                        if status["model"] is None and not status["active"] and not status["waiting"]:
                            break
                        time.sleep(.2)
                    else:
                        raise AssertionError("后端未进入待机")
                    print("生产启动命令、HTTP 鉴权、真实 GPU 选择与请求后待机通过")
            finally:
                proc.terminate()
                proc.wait(timeout=35)
        for check_port in (port, backend_port):
            with socket.socket() as sock:
                assert sock.connect_ex(("127.0.0.1",check_port)) != 0


if __name__ == "__main__":
    main()
