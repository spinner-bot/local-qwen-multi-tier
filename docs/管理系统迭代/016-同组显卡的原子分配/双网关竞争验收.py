"""Synchronize two production gateways at the allocator lock and inspect their actual leases."""
import fcntl
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from local_qwen.config import REPO_ROOT


ADAPTER = """
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

port = sys.argv[sys.argv.index("--port") + 1]
model = sys.argv[sys.argv.index("--served-model-name") + 1]
root = Path(os.environ["QWEN_TEST_ROOT"])
cards = os.environ["CUDA_VISIBLE_DEVICES"]

class Handler(BaseHTTPRequestHandler):
    def reply(self, data):
        assert self.headers["Authorization"] == "Bearer " + os.environ["VLLM_API_KEY"]
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_GET(self):
        self.reply({"data": [{"id": model}]})

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        (root / ("running-" + port)).write_text(cards)
        while not (root / "finish").exists():
            time.sleep(.02)
        self.reply({"choices": [{"message": {"role": "assistant", "content": cards}}]})

HTTPServer(("127.0.0.1", int(port)), Handler).serve_forever()
"""


def wait_for(check, message):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(.05)
    raise AssertionError(message)


def main():
    helpers = Path(__file__).resolve().parents[1] / "010-工作区备份与恢复/在线恢复验收.py"
    admin = runpy.run_path(str(helpers))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        lease = root / "leases"
        lease.mkdir()
        (root / "python").symlink_to(sys.executable)
        def executable(name, source):
            path = root / name
            path.write_text(source)
            path.chmod(0o700)
            return str(path)
        adapter = executable("vllm", "#!" + sys.executable + "\n" + ADAPTER)
        executable("nvidia-smi", "#!/bin/sh\ncase \"$*\" in *memory.used*) echo 50;; esac\n")
        executable("flock", "#!/bin/sh\nif [ \"$1\" = -x ]; then echo waiting >> \"$QWEN_TEST_ROOT/arrivals\"; fi\n"
                   + "exec " + shutil.which("flock") + ' "$@"\n')
        env = {**os.environ, "VLLM_BIN":adapter, "LLM_GPU_POOL":"0,1,4,5", "QWEN_TEST_ROOT":tmp,
               "QWEN_GPU_LEASE_DIR":str(lease), "PATH":tmp+":"+os.environ["PATH"]}
        first, second = ({**env, "QWEN_MANAGER_HOME":str(root / name)} for name in ("a", "b"))
        keys = [admin["command"](home, "issue", "用户") for home in (first, second)]
        with admin["gateway"](first) as a, admin["gateway"](second) as b:
            clients = (a, b)
            for client, key in zip(clients, keys):
                client.headers["Authorization"] = "Bearer " + key
            payload = {"model":"l3q", "messages":[{"role":"user","content":"核对所分配的卡组"}]}
            with (lease / "allocator.lock").open("a") as guard, ThreadPoolExecutor(2) as workers:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX)
                    jobs = [workers.submit(client.post, "/v1/chat/completions", json=payload) for client in clients]
                    arrivals = root / "arrivals"
                    wait_for(lambda: arrivals.exists() and len(arrivals.read_text().splitlines()) == 2,
                             "两网关未同时到达分配锁")
                    fcntl.flock(guard, fcntl.LOCK_UN)
                    wait_for(lambda: len(list(root.glob("running-*"))) == 2, "等待中的网关未同时成功启动")
                    observed = {path.read_text() for path in root.glob("running-*")}
                    assert observed == {"0,1", "4,5"}, observed
                    for client in clients:
                        rows = client.get("/api/models").json()["data"]
                        match, = [row for row in rows if row["id"] == "l3q"]
                        assert (match["gpu_capacity"], match["runtime"]) == ("insufficient", "warm")
                    # Foreground mode uses an explicit port and the same allocation path as direct llm-up.
                    direct = subprocess.run([REPO_ROOT/"scripts/llm-up", "l3q", "--foreground"],
                        env={**env, "QWEN_BACKEND_PORT":"0"}, capture_output=True, text=True, timeout=10)
                    assert direct.returncode == 75 and "同组" in direct.stderr, (direct.returncode, direct.stderr)
                    print("两个生产网关同时排在同一把分配锁前；两个 TP2 请求分别取得 0,1 和 4,5。")
                    print("两个目录均显示 L3Q 已加载、当前同组余量不足，直接启动返回 75。")
                finally:
                    fcntl.flock(guard, fcntl.LOCK_UN)
                    (root / "finish").touch()
                replies = [job.result(timeout=15) for job in jobs]
                for reply in replies:
                    reply.raise_for_status()
                assert {reply.json()["choices"][0]["message"]["content"] for reply in replies} == {"0,1", "4,5"}
            wait_for(lambda: all(client.get("/api/status").json()["model"] is None for client in clients),
                     "空闲回收未完成")
            command = [REPO_ROOT/"scripts/llm-select-gpus", "--inspect"]
            free = subprocess.check_output(command, env=env, text=True).splitlines()
            assert free == ["0 idle", "1 idle", "4 idle", "5 idle"], free
            denied = a.post("/v1/chat/completions", json={**payload, "model":"l5"})
            assert denied.status_code == 503 and "同组 4 张空闲 GPU" in denied.json()["detail"]
            print("两个问答均完成，空闲回收后四个租约全部释放；空闲卡分为两组时，实际 L5 网关请求返回 503。")
        print("使用模拟设备和确定性推理后端；两个生产网关及其后端端口均已关闭。")


if __name__ == "__main__":
    main()
