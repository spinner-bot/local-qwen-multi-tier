"""Exercise a real remote CLI and offline weights, then replay both wire formats from backup."""
import json
import os
import runpy
import subprocess
import tempfile
from pathlib import Path

from local_qwen.config import REPO_ROOT


def main():
    rounds = Path(__file__).resolve().parents[1]
    adapter = runpy.run_path(str(rounds / "002-统一推理入口与按需调度/实机验收.py"))
    admin = runpy.run_path(str(rounds / "010-工作区备份与恢复/在线恢复验收.py"))
    idle = runpy.run_path(str(rounds / "021-保留历史的跨模型分支续聊/真实模型续聊与恢复.py"))["while_idle"]
    prompt = "请从一到二十逐项列出，每项单独一行并解释。"
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        env = {**os.environ, **adapter["cpu_environment"](root), "HF_HUB_OFFLINE": "1",
               "QWEN_MANAGER_HOME": str(root / "state")}
        def manage(*args):
            return admin["command"](env, *args)
        token = manage("issue", "验收")
        def cli(api, *args):
            process = subprocess.run([REPO_ROOT / "scripts/qwen-remote", "--url", str(api.base_url), *args],
                                     env={**env, "QWEN_MANAGER_TOKEN": token}, text=True,
                                     capture_output=True, timeout=240)
            assert process.returncode == 0, process.stderr
            return process.stdout, process.stderr
        def ask(api, session, mode):
            stdout, stderr = cli(api, "--json", "chat", mode, "--session", session, "--prompt", prompt,
                                 "--max-tokens", "3", "--request-key", "limited")
            reply = json.loads(stdout)
            assert reply["finish_reason"] == "length" and reply["content"].strip()
            assert "达到输出上限" in stderr
            return reply

        saved = []
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer " + token
            for tier, mode in (("l1", "--stream"), ("l2", "--no-stream")):
                session = api.post("/api/sessions", json={"model": tier}).json()["id"]
                reply = ask(api, session, mode)
                history, _ = cli(api, "history", session)
                transcript, _ = cli(api, "--json", "export", session)
                rows = json.loads(transcript)["messages"]
                assert len(rows) == 2 and rows[1]["finish_reason"] == "length"
                assert rows[1]["content"] == reply["content"] and "达到输出上限" in history
                idle(api)
                print(tier, mode, "真实 CPU BF16 推理，3 个输出 token，截断正文", repr(reply["content"]),
                      "，历史和导出均保留标记，模型退出。", flush=True)
                saved.append((session, mode, reply, transcript))
            archive = root / "backup.zip"
            manage("backup", archive)
        env["QWEN_MANAGER_HOME"] = manage("restore", archive, "--into", root)
        token = manage("rotate", "验收")
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer " + token
            for session, first_mode, reply, before in saved:
                other_mode = "--no-stream" if first_mode == "--stream" else "--stream"
                assert ask(api, session, other_mode) == reply
                assert cli(api, "--json", "export", session)[0] == before
                branch = json.loads(cli(api, "--json", "fork", session, "--model", "l1")[0])["id"]
                copied = json.loads(cli(api, "--json", "history", branch)[0])
                assert len(copied) == 2 and copied[-1]["finish_reason"] == "length"
                assert copied[-1]["content"] == reply["content"]
                assert api.get("/api/status").json()["model"] is None
            print("新进程恢复后分别以相反协议重放，两份导出逐字节相同，分支保留截断，网关保持待机。")


if __name__ == "__main__":
    main()
