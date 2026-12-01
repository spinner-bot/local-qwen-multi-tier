"""Check how many messages actually reach each offline CPU model and retain the evidence on restore."""
import json
import os
import runpy
import subprocess
import tempfile
from pathlib import Path

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT


def main():
    rounds = Path(__file__).resolve().parents[1]
    admin = runpy.run_path(str(rounds / "010-工作区备份与恢复/在线恢复验收.py"))
    cpu = runpy.run_path(str(rounds / "002-统一推理入口与按需调度/实机验收.py"))
    idle = runpy.run_path(str(rounds / "021-保留历史的跨模型分支续聊/真实模型续聊与恢复.py"))["while_idle"]
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        trace = root / "model-inputs.jsonl"
        env = {**os.environ, **cpu["cpu_environment"](root), "HF_HUB_OFFLINE":"1",
               "QWEN_MANAGER_HOME":str(root / "state"), "QWEN_TEST_CPU_INPUT_TRACE":str(trace)}
        def manage(*args):
            return admin["command"](env, *args)
        token = manage("issue", "交接")
        accounts = Accounts(root / "state")
        store = accounts.workspace(accounts.lookup(token))
        sid = store.create_session("l1")
        for i in range(23):
            store.append_turn(sid, f"值班记录 {i+1}", "收到。")
        store.append_turn(sid, "本次交接代号为青竹。", "已记录，代号是青竹。")
        def remote(api, *args, machine=True):
            flags = ["--json"] if machine else []
            run = subprocess.run([REPO_ROOT / "scripts/qwen-remote", "--url", str(api.base_url), *flags, *args],
                                 env={**env,"QWEN_MANAGER_TOKEN":token}, capture_output=True, text=True, timeout=240)
            assert run.returncode == 0, run.stderr
            return (json.loads(run.stdout) if machine else run.stdout), run.stderr
        prompt = "本次交接代号是什么？只输出两个汉字。"
        task = ["chat","--session",sid,"--prompt",prompt,"--request-key","context"]
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer " + token
            first, err = remote(api, *task, "--stream")
            assert first["content"].strip().rstrip("。") == "青竹", first
            assert first["history_context"] == {"total_turns":24,"included_turns":20}
            assert "带入历史 20/24 轮" in err
            before, _ = remote(api, "export", sid)
            assert len(before["messages"]) == 50 and before["messages"][-1]["history_context"] == first["history_context"]
            assert "带入历史 20/24 轮" in remote(api, "history", sid, machine=False)[0]
            idle(api)
            manage("backup", root/"state.zip")
            print("真实 4B 流式回答", repr(first["content"]), "，终端及历史标示 20/24，导出保留全部 50 条消息。", flush=True)
        env["QWEN_MANAGER_HOME"] = manage("restore", root/"state.zip", "--into", root)
        token = manage("rotate","交接")
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer " + token
            replay, _ = remote(api, *task, "--no-stream")
            assert replay == first and remote(api, "export", sid)[0] == before
            child = remote(api, "fork", sid, "--model", "l2")[0]["id"]
            records = remote(api, "history", child)[0]
            assert records[-1]["origin_tier"] == "l1" and records[-1]["history_context"] == first["history_context"]
            assert api.get("/api/status").json()["model"] is None
            reply, err = remote(api, "chat","--session",child,"--prompt",prompt,"--no-stream")
            assert reply["content"].strip().rstrip("。") == "青竹", reply
            assert reply["history_context"] == {"total_turns":25,"included_turns":20}
            assert "带入历史 20/25 轮" in err
            idle(api)
            print("恢复后跨协议重放和分支都保持待机；分支真实 9B 回答", repr(reply["content"]), "，带入 20/25 轮。")
        observed = [json.loads(line) for line in trace.read_text().splitlines()]
        assert observed == [{"model":tier,"message_count":42} for tier in ("l1","l2")], observed
        print("两次实际推理收到的消息数", observed, "。各含系统和当前问题两条，加 20 对问答。")


if __name__ == "__main__":
    main()
