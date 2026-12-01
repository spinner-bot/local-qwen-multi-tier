"""Rename through the standalone client during a real offline cold start, then restore and continue."""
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
    idle = runpy.run_path(str(rounds/"021-保留历史的跨模型分支续聊/真实模型续聊与恢复.py"))["while_idle"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = {**os.environ, **adapter["cpu_environment"](root), "HF_HUB_OFFLINE":"1",
               "QWEN_MANAGER_HOME":str(root/"state")}
        token = admin["command"](env,"issue","整理记录")
        foreign = admin["command"](env,"issue","其他")
        def cli(api,*args):
            return [REPO_ROOT/"scripts/qwen-remote","--url",str(api.base_url),"--json",*args]
        def remote(api,*args):
            p = subprocess.run(cli(api,*args),env={**env,"QWEN_MANAGER_TOKEN":token},capture_output=True,
                               text=True,timeout=220)
            assert p.returncode == 0, p.stderr
            return json.loads(p.stdout)
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer "+token
            source = api.post("/api/sessions",json={"model":"l1","project":"观测站"}).json()["id"]
            args = ["chat","--session",source,"--request-key","first","--prompt","今日的代号是青竹。只回复收到。"]
            with subprocess.Popen(cli(api,*args),env={**env,"QWEN_MANAGER_TOKEN":token},
                                  stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) as model:
                for _ in range(200):
                    rows = api.get("/api/status").json()["requests"]
                    if rows and rows[0]["state"] == "loading":
                        break
                    time.sleep(.04)
                else:
                    raise AssertionError("未观察到真实模型加载阶段")
                begin = time.monotonic()
                assert remote(api,"rename",source,"夜班交接","--if-title","")["title"] == "夜班交接"
                print(f"真实 4B 冷启动中，另一终端从空标题改为夜班交接，用时 {time.monotonic()-begin:.3f} 秒。",flush=True)
                answer, err = model.communicate(timeout=220)
                assert model.returncode == 0 and json.loads(answer)["content"].strip(), err
            assert remote(api,*args)["content"] == json.loads(answer)["content"]
            archive = remote(api,"export",source)
            assert archive["session"]["title"] == "夜班交接" and len(archive["messages"]) == 2
            denied = api.patch("/api/sessions/"+source,headers={"Authorization":"Bearer "+foreign},
                               json={"title":"尝试改名","expected_title":"夜班交接"})
            assert denied.status_code == 404
            print("真实 4B 首次回答",repr(json.loads(answer)["content"]),"。同键重试后标题仍在，只落库一轮。",flush=True)
            idle(api)
            branch = remote(api,"fork",source,"--model","l2")["id"]
            assert remote(api,"export",branch)["session"]["title"] == "夜班交接"
            assert remote(api,"rename",branch,"夜班复核")["title"] == "夜班复核"
            assert remote(api,"export",source) == archive
            assert api.get("/api/status").json()["model"] is None
            admin["command"](env,"backup",root/"snapshot.zip")
        env["QWEN_MANAGER_HOME"] = admin["command"](env,"restore",root/"snapshot.zip","--into",root)
        token = admin["command"](env,"rotate","整理记录")
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer "+token
            assert remote(api,"export",source) == archive
            assert remote(api,"sessions","--search","夜班复核")[0]["id"] == branch
            reply = remote(api,"chat","--session",branch,"--stream","--prompt","之前说的两个汉字代号是什么？只输出代号。")
            assert reply["content"].strip().rstrip("。") == "青竹", reply["content"]
            restored = remote(api,"export",branch)
            assert restored["session"]["title"] == "夜班复核" and len(restored["messages"]) == 4
            idle(api)
            print("备份恢复后，真实 9B 以分支上下文回答",repr(reply["content"]),"。源名和分支名各自保留，后台回到待机。",flush=True)


if __name__ == "__main__":
    main()
