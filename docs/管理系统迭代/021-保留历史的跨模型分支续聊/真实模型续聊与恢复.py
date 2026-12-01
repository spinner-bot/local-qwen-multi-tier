"""Carry a real L1 conversation into a restored L2 branch using the standalone client."""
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
    admin = runpy.run_path(str(rounds / "010-工作区备份与恢复/在线恢复验收.py"))
    adapter = runpy.run_path(str(rounds / "002-统一推理入口与按需调度/实机验收.py"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = {**os.environ, **adapter["cpu_environment"](root), "HF_HUB_OFFLINE": "1",
               "QWEN_MANAGER_HOME": str(root / "state")}
        token = admin["command"](env, "issue", "模型交接")
        admin["command"](env, "access", "模型交接", "--models", "l1,l2")
        def remote(api, *args):
            result = subprocess.run([REPO_ROOT / "scripts/qwen-remote", "--url", str(api.base_url),
                                     "--json", *args], env={**env, "QWEN_MANAGER_TOKEN": token},
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if result.returncode:
                raise RuntimeError(result.stderr)
            return json.loads(result.stdout)

        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer " + token
            start = time.monotonic()
            first = remote(api, "chat", "--model", "l1", "--project", "材料整理", "--prompt",
                           "本次对话的代号是琥珀。请记住，现在只回复收到。")
            print("真实 L1 首次问答", repr(first["content"]), round(time.monotonic()-start, 2), "秒", flush=True)
            source = first["session"]
            original = remote(api, "export", source)
            assert len(original["messages"]) == 2 and first["content"].strip()
            while_idle(api)
            args = ["fork", source, "--model", "l2", "--request-key", "switch-to-l2"]
            child = remote(api, *args)
            assert child["project"] == "材料整理" and child["tier"] == "l2" and child["id"] != source
            assert remote(api, *args)["id"] == child["id"]
            assert api.get("/api/status").json()["model"] is None
            assert remote(api, "export", source) == original
            before = remote(api, "export", child["id"])
            def contents(transcript):
                return [{k:v for k,v in row.items() if k in {"role", "content", "created_at"}} for row in transcript["messages"]]
            assert contents(before) == contents(original)
            assert [row.get("origin_tier") for row in before["messages"]] == [None, "l1"]
            assert admin["command"](env, "backup", root / "state.zip") == str(root / "state.zip")
            print("待机时创建分支并重试，源标题、项目、两条消息的角色/正文/时间逐项核对；在线备份完成。", flush=True)

        env["QWEN_MANAGER_HOME"] = admin["command"](env, "restore", root / "state.zip", "--into", root)
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer " + token
            assert api.get("/api/sessions").status_code == 401
            token = admin["command"](env, "rotate", "模型交接")
            api.headers["Authorization"] = "Bearer " + token
            assert remote(api, *args)["id"] == child["id"]
            assert remote(api, "export", child["id"]) == before
            api.delete("/api/sessions/" + source).raise_for_status()
            assert len(api.get("/api/sessions").json()) == 1
            assert not api.get("/api/memories").json()
            assert not api.get("/api/memories", params={"project":"材料整理"}).json()
            start = time.monotonic()
            reply = remote(api, "chat", "--session", child["id"], "--stream", "--request-key",
                           first["request_key"], "--prompt", "第一条消息中给出的两个汉字代号是什么？只输出代号。")
            print("恢复后真实 L2 流式回答", repr(reply["content"]), round(time.monotonic()-start, 2), "秒", flush=True)
            assert reply["content"].strip().strip("。") == "琥珀"
            final = remote(api, "export", child["id"])
            assert len(final["messages"]) == 4 and final["messages"][:2] == before["messages"]
            assert final["session"]["tier"] == "l2" and "origin_tier" not in final["messages"][-1]
            while_idle(api)
        print("删除源会话后分支仍能续聊，从上下文取回代号。旧令牌已失效，测试网关与后台端口均已释放。")


def while_idle(api):
    for _ in range(250):
        state = api.get("/api/status").json()
        if state["model"] is None and not state["active"] and not state["waiting"]:
            return
        time.sleep(.1)
    raise RuntimeError("模型未回到待机")


if __name__ == "__main__":
    main()
