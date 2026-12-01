"""Withdraw L2 while another user starts real L1, then retry against the real L2 weights."""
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
        env = {**os.environ, **adapter["cpu_environment"](root),
               "HF_HUB_OFFLINE":"1", "QWEN_MANAGER_HOME":str(root/"state")}
        alice = admin["command"](env, "issue", "排队")
        bob = admin["command"](env, "issue", "加载")
        admin["command"](env, "access", "排队", "--models", "l2", "--limit", "1")
        admin["command"](env, "access", "加载", "--models", "l1")
        with admin["gateway"](env) as api:
            cli = [REPO_ROOT/"scripts/qwen-remote", "--url", str(api.base_url), "--json"]
            a, b = [{"Authorization":"Bearer "+token} for token in (alice, bob)]
            def start(token, args):
                return subprocess.Popen([*cli,*args], env={**env,"QWEN_MANAGER_TOKEN":token},
                                        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            def wait_for(headers, stage):
                for _ in range(200):
                    rows = api.get("/api/status",headers=headers).json()["requests"]
                    for row in rows:
                        if row["state"] == stage:
                            return row
                    time.sleep(.05)
                raise AssertionError("未观察到阶段 " + stage)
            sid = api.post("/api/sessions", headers=a, json={"model":"l2"}).json()["id"]
            conversational = ["chat","--session",sid,"--prompt","1+1等于几？只输出数字。","--stream",
                              "--request-key","retry-withdrawn"]
            with start(bob, ["chat","--model","l1","--prompt","1+1等于几？只输出数字。"]) as holder:
                loading = wait_for(b, "loading")
                too_late = api.delete("/api/queue/"+loading["id"], headers=b)
                assert too_late.status_code == 409 and too_late.json()["state"] == "loading"
                with start(alice, conversational) as waiting:
                    queued = wait_for(a, "queued")
                    rid = queued["id"]
                    assert queued["queue_position"] == 1 and queued["session_id"] == sid
                    assert api.delete("/api/queue/"+rid, headers=b).status_code == 404
                    begin = time.monotonic()
                    with start(alice, ["withdraw",rid]) as controller:
                        ack, err = controller.communicate(timeout=10)
                        assert controller.returncode == 0, err
                        assert json.loads(ack) == {"id":rid,"state":"withdrawn"}
                    out, err = waiting.communicate(timeout=4)
                    assert waiting.returncode != 0 and "撤回" in err and out == ""
                    print(f"独立终端撤回 L2，原流式终端收到 409，含进程启动耗时 {time.monotonic()-begin:.3f} 秒。", flush=True)
                assert api.get("/api/status",headers=a).json()["requests"] == []
                assert api.get("/api/sessions/"+sid,headers=a).json()["messages"] == []
                assert not (root/"state"/"l2.log").exists()
                out, err = holder.communicate(timeout=240)
                assert holder.returncode == 0 and json.loads(out)["content"].strip() == "2", (out,err)
            print("另一账号真实 4B 普通回答 2。撤回时 L2 无启动日志，原会话消息为零，个人额度已释放。", flush=True)
            with start(alice, conversational) as retry:
                out, err = retry.communicate(timeout=240)
                assert retry.returncode == 0 and json.loads(out)["content"].strip() == "2", (out,err)
            assert len(api.get("/api/sessions/"+sid,headers=a).json()["messages"]) == 2
            for _ in range(250):
                status = api.get("/api/status",headers=a).json()
                if status["model"] is None and not status["waiting"] and not status["active"]:
                    break
                time.sleep(.1)
            else:
                raise AssertionError("测试后端未回到待机")
        print("原键重试后真实 9B 流式回答 2，只保存一轮。两端口已释放。")


if __name__ == "__main__":
    main()
