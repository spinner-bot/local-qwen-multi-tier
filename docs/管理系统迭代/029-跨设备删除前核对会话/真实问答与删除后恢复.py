"""Two isolated device credentials, a real offline generation, and a restored branch."""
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
        env = {**os.environ, **adapter["cpu_environment"](root),"HF_HUB_OFFLINE":"1","QWEN_MANAGER_HOME":str(root/"state")}
        def manage(*args):
            return admin["command"](env,*args)
        manage("issue","值班")
        phone = manage("device","issue","值班","平板")
        desktop = manage("device","issue","值班","桌面")
        def cli(api,*args):
            return [REPO_ROOT/"scripts/qwen-remote","--url",str(api.base_url),"--json",*args]
        def remote(api,token,*args):
            run = subprocess.run(cli(api,*args),env={**env,"QWEN_MANAGER_TOKEN":token},text=True,
                                 capture_output=True,timeout=250)
            assert run.returncode==0,run.stderr
            return json.loads(run.stdout)
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer "+phone
            sid = api.post("/api/sessions",json={"model":"l1"}).json()["id"]
            route = "/api/sessions/"+sid
            review = {"title":"","latest_id":0}
            args = ["chat","--session",sid,"--stream","--prompt","本次交接代号为青竹。只回复收到。","--request-key","report"]
            with subprocess.Popen(cli(api,*args),env={**env,"QWEN_MANAGER_TOKEN":desktop},
                                  stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) as model:
                for _ in range(300):
                    if any(r["state"]=="loading" for r in api.get("/api/status").json()["requests"]):
                        break
                    time.sleep(.05)
                else:
                    raise AssertionError("未观测到冷启动")
                assert api.post(route+"/delete",json=review).status_code==409
                answer,err = model.communicate(timeout=240)
                assert model.returncode==0 and json.loads(answer)["content"].strip(),err
            conflict = api.post(route+"/delete",json=review)
            assert conflict.status_code==412 and conflict.json()["code"]=="session_changed"
            head = conflict.json()["current"]
            assert head["latest_id"]>0 and head["title"]
            original = remote(api,phone,"export",sid)
            assert len(original["messages"])==2
            idle(api)
            child = remote(api,phone,"fork",sid,"--model","l2")["id"]
            manage("backup",root/"before.zip")
            remote(api,desktop,"rename",sid,"复核后的交接")
            assert api.post(route+"/delete",json={"title":head["title"],"latest_id":head["latest_id"]}).status_code==412
            gone = remote(api,phone,"delete",sid,"--if-title","复核后的交接","--if-latest",str(head["latest_id"]))
            assert gone=={"id":sid,"deleted":True} and api.get(route).status_code==404
            assert len(remote(api,desktop,"export",child)["messages"])==2
            assert api.get("/api/status").json()["model"] is None
            print("真实 4B 冷启动期间核对删除收到 409。流式回答提交后，平板旧条件收到 412；只改标题也收到 412。",flush=True)
            print("核对后由独立 CLI 删除临时源会话，分支保留问答，网关保持待机。",flush=True)
        env["QWEN_MANAGER_HOME"] = manage("restore",root/"before.zip","--into",root)
        fresh = manage("rotate","值班")
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer "+fresh
            assert remote(api,fresh,"export",sid)==original
            reply = remote(api,fresh,"chat","--session",child,"--prompt","交接代号是什么？只输出两个汉字。")
            assert reply["content"].strip().rstrip("。")=="青竹", reply
            idle(api)
            print("从删除前备份恢复源会话，导出逐项一致；恢复的 9B 分支实际回答",repr(reply["content"]),"。")


if __name__=="__main__":
    main()
