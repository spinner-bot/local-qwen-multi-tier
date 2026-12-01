"""Run via managed Python with PYTHONPATH=src. CPU inference adapter for a busy GPU host."""
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.gateway import create_app


CPU_ADAPTER = r'''#!/usr/bin/env python3
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
os.environ["CUDA_VISIBLE_DEVICES"] = ""
import torch
from transformers import AutoModelForImageTextToText, AutoTokenizer, TextStreamer
torch.set_num_threads(4)
path = sys.argv[2]
tier = sys.argv[sys.argv.index("--served-model-name") + 1]
port = int(sys.argv[sys.argv.index("--port") + 1])
tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
model = AutoModelForImageTextToText.from_pretrained(path, dtype="auto", local_files_only=True).eval()
def token_receipt(inputs, ids):
    path = os.environ.get("QWEN_TEST_CPU_TOKEN_TRACE")
    if not path:
        return {}
    prompt = inputs["input_ids"].shape[1]
    usage = {"prompt_tokens":prompt, "completion_tokens":ids.shape[1]-prompt, "total_tokens":ids.shape[1]}
    with open(path, "a", encoding="utf-8") as file:
        file.write(json.dumps({"model":tier, "input_ids":inputs["input_ids"][0].tolist(),
                               "output_ids":ids[0,prompt:].tolist()})+"\n")
    return {"usage":usage}

def finish_reason(ids):
    eos = model.generation_config.eos_token_id
    stop_ids = eos if isinstance(eos, list) else [eos]
    return "stop" if int(ids[0, -1]) in stop_ids else "length"

class AnswerStream(TextStreamer):
    def __init__(self, output):
        super().__init__(tokenizer, skip_prompt=True, skip_special_tokens=True)
        self.output = output
    def on_finalized_text(self, text, stream_end=False):
        if text:
            chunk = {"model":tier, "choices":[{"delta":{"content":text},"finish_reason":None}]}
            self.output.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode())
            self.output.flush()

class Handler(BaseHTTPRequestHandler):
    def reply(self, body):
        assert self.headers["Authorization"] == "Bearer " + os.environ["VLLM_API_KEY"]
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())
    def do_GET(self):
        self.reply({"data":[{"id":tier}]})
    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if trace := os.environ.get("QWEN_TEST_CPU_INPUT_TRACE"):
            with open(trace, "a", encoding="utf-8") as output:
                output.write(json.dumps({"model":tier, "message_count":len(data["messages"])})+"\n")
        prompt = tokenizer.apply_chat_template(data["messages"], tokenize=False,
            add_generation_prompt=True, enable_thinking=False)
        inputs = tokenizer(prompt, return_tensors="pt")
        if data.get("stream"):
            assert self.headers["Authorization"] == "Bearer " + os.environ["VLLM_API_KEY"]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.end_headers()
            with torch.inference_mode():
                ids = model.generate(**inputs, max_new_tokens=min(data.get("max_tokens", 12), 12),
                                     do_sample=False, streamer=AnswerStream(self.wfile))
            finished = {"model":tier, "choices":[{"delta":{},"finish_reason":finish_reason(ids)}]}
            self.wfile.write(("data: " + json.dumps(finished) + "\n\n").encode())
            measured = token_receipt(inputs, ids)
            if measured and data.get("stream_options", {}).get("include_usage"):
                event = {"model":tier, "choices":[], **measured}
                self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        with torch.inference_mode():
            ids = model.generate(**inputs, max_new_tokens=min(data.get("max_tokens", 12), 12), do_sample=False)
        answer = tokenizer.decode(ids[0,inputs["input_ids"].shape[1]:], skip_special_tokens=True)
        self.reply({"model":tier, **token_receipt(inputs, ids),
                    "choices":[{"message":{"role":"assistant","content":answer},"finish_reason":finish_reason(ids)}]})
HTTPServer(("127.0.0.1",port),Handler).serve_forever()
'''


def cpu_environment(root):
    (root / "python").symlink_to(sys.executable)
    adapter = root / "vllm"
    adapter.write_text(CPU_ADAPTER.replace("/usr/bin/env python3", sys.executable))
    adapter.chmod(0o700)
    # Simulate an available device for selector logic. The adapter uses CPU only.
    smi = root / "nvidia-smi"
    smi.write_text("#!/bin/sh\ncase \"$*\" in *--query-gpu=memory.used*) echo 0;; esac\n")
    smi.chmod(0o700)
    return {"VLLM_BIN": str(adapter), "PATH": str(root) + ":" + os.environ["PATH"],
            "LLM_GPU_POOL": "0", "QWEN_GPU_LEASE_DIR": str(root / "leases"), "CUDA_VISIBLE_DEVICES": ""}


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with patch.dict(os.environ, cpu_environment(root)):
            accounts = Accounts(root / "state")
            auth = {"Authorization":"Bearer " + accounts.issue("验收")}
            try:
                with TestClient(create_app(accounts, backend_port=port, idle=1)) as client:
                    response = client.post("/v1/chat/completions", headers=auth,
                        json={"model":"l1","messages":[{"role":"user","content":"只输出 1+1 的阿拉伯数字结果。"}]})
                    response.raise_for_status()
                    answer = response.json()["choices"][0]["message"]["content"].strip()
                    assert "2" in answer, answer
                    print("L1 CPU 实际回答", repr(answer))
                    client.put("/api/memories", headers=auth, json={"project":"验收",
                               "key":"用户代号","value":"琥珀"}).raise_for_status()
                    session = client.post("/api/sessions", headers=auth,
                                          json={"project":"验收","model":"l1"})
                    session.raise_for_status()
                    route = "/api/sessions/"+session.json()["id"]
                    turn = client.post(route+"/turns", headers={**auth, "Accept":"application/x-ndjson"},
                                       json={"content":"我的代号是什么？请只输出代号。"})
                    turn.raise_for_status()
                    events = [json.loads(line) for line in turn.content.splitlines()]
                    assert events[-1]["type"] == "done" and events[-1]["omitted_history_turns"] == 0, events
                    assert all(row["type"] == "delta" for row in events[:-1])
                    recalled = "".join(row["text"] for row in events[:-1])
                    assert "琥珀" in recalled, recalled
                    print("L1 从项目记忆流式回答",repr(recalled),"增量数",len(events)-1)
                    assert client.get(route,headers=auth).json()["messages"][-1]["content"] == recalled
                    for _ in range(100):
                        if client.get("/api/status", headers=auth).json()["model"] is None:
                            break
                        time.sleep(.2)
                    else:
                        raise AssertionError("空闲模型未回收")
                with socket.socket() as sock:
                    assert sock.connect_ex(("127.0.0.1",port)) != 0, "后台端口未释放"
                print("真实权重、离线启动器、私有后端鉴权、API 返回和空闲后端退出通过")
            except BaseException:
                log = accounts.root / "l1.log"
                if log.exists():
                    print(log.read_text()[-2000:], file=sys.stderr)
                raise


if __name__ == "__main__":
    main()
