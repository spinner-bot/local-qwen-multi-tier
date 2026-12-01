"""Stream an actual L1 CPU answer from the standalone client and replay its receipt."""
import json
import os
import runpy
import subprocess
import tempfile
import time
from pathlib import Path

from local_qwen.config import REPO_ROOT


def main():
    rounds = Path(__file__).resolve().parents[1]
    admin = runpy.run_path(str(rounds/"010-工作区备份与恢复/在线恢复验收.py"))
    adapter = runpy.run_path(str(rounds/"002-统一推理入口与按需调度/实机验收.py"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = {**os.environ, **adapter["cpu_environment"](root), "QWEN_MANAGER_HOME":str(root/"state")}
        token = admin["command"](env, "issue", "终端测试")
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer " + token
            api.put("/api/memories", json={"project":"终端", "key":"用户代号", "value":"琥珀"}).raise_for_status()
            response = api.post("/api/sessions", json={"model":"l1", "project":"终端"})
            response.raise_for_status()
            sid = response.json()["id"]
            cli = [REPO_ROOT/"scripts/qwen-remote", "--url", str(api.base_url)]
            args = ["chat", "--session", sid, "--request-key", "cpu-stream", "--prompt", "我的代号是什么？只输出代号。"]
            cli_env = {**env, "QWEN_MANAGER_TOKEN":token}
            text = subprocess.check_output([*cli, *args, "--stream"], env=cli_env, text=True, stderr=subprocess.PIPE)
            assert text.strip() == "琥珀", repr(text)
            for _ in range(200):
                if api.get("/api/status").json()["model"] is None:
                    break
                time.sleep(.1)
            else:
                raise AssertionError("模型未回收")
            for flag in ("--no-stream", "--stream"):
                reply = json.loads(subprocess.check_output([*cli, "--json", *args, flag],
                                                           env=cli_env, stderr=subprocess.PIPE))
                assert reply["content"].strip() == "琥珀" and reply["request_key"] == "cpu-stream"
                assert api.get("/api/status").json()["model"] is None
            history = api.get("/api/sessions/"+sid).json()["messages"]
            assert len(history) == 2 and history[-1]["content"].strip() == "琥珀"
            print("真实 4B 权重按项目记忆从远程终端流式回答", repr(text))
            print("模型回收后，整段与流式重放均复用同一回执；历史只保留一个问题和一个回答。")
        print("隔离网关已退出，测试前后端口已释放。")


if __name__ == "__main__":
    main()
