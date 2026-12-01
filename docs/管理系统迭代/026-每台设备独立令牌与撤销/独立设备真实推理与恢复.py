"""Exercise named credentials with two live gateways, real offline CPU weights and independent CLIs."""
import json
import os
import runpy
import subprocess
import tempfile
import time
from pathlib import Path

from local_qwen.config import REPO_ROOT


def auth(token):
    return {"Authorization":"Bearer "+token}


def main():
    rounds = Path(__file__).resolve().parents[1]
    admin = runpy.run_path(str(rounds/"010-工作区备份与恢复/在线恢复验收.py"))
    adapter = runpy.run_path(str(rounds/"002-统一推理入口与按需调度/实机验收.py"))
    idle = runpy.run_path(str(rounds/"021-保留历史的跨模型分支续聊/真实模型续聊与恢复.py"))["while_idle"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = {**os.environ, **adapter["cpu_environment"](root), "HF_HUB_OFFLINE":"1",
               "QWEN_MANAGER_HOME":str(root/"state")}
        def manage(*args):
            return admin["command"](env,*args)
        def cli(api,*args):
            return [REPO_ROOT/"scripts/qwen-remote","--url",str(api.base_url),"--json",*args]
        def remote(api,token,*args):
            run = subprocess.run(cli(api,*args),env={**env,"QWEN_MANAGER_TOKEN":token},capture_output=True,
                                 text=True,timeout=220)
            assert run.returncode==0,run.stderr
            return json.loads(run.stdout)
        master = manage("issue","林")
        peer = manage("issue","周")
        manage("access","林","--models","l1,l2","--limit","1")
        laptop = manage("device","issue","林","笔记本")
        phone = manage("device","issue","林","手机")
        with admin["gateway"](env) as api:
            api.headers.update(auth(phone))
            note = api.put("/api/memories",json={"key":"代号","value":"青竹","project":"值班"})
            note.raise_for_status()
            sid = api.post("/api/sessions",json={"model":"l1","project":"值班"}).json()["id"]
            ask = ["chat","--session",sid,"--prompt","请给出已保存的两个汉字代号，只输出代号。","--request-key","turn"]
            with subprocess.Popen(cli(api,*ask),env={**env,"QWEN_MANAGER_TOKEN":laptop},text=True,
                                  stdout=subprocess.PIPE,stderr=subprocess.PIPE) as work:
                for _ in range(300):
                    status = api.get("/api/status").json()
                    if status["requests"] and status["requests"][0]["state"]=="loading":
                        break
                    time.sleep(.05)
                else:
                    raise AssertionError("未进入实机冷启动阶段")
                assert status["device"]=="手机" and status["requests"][0]["session_id"]==sid
                body = {"model":"l1","messages":[{"role":"user","content":"第二份请求"}]}
                assert api.post("/v1/chat/completions",json=body).status_code==429
                start = time.monotonic()
                manage("device","revoke","林","笔记本")
                assert api.get("/api/status",headers=auth(laptop)).status_code==401
                assert api.get("/api/status",headers=auth(master)).is_success
                assert api.get("/api/sessions/"+sid,headers=auth(peer)).status_code==404
                print(f"4B 加载期间跨设备共用额度，第二份请求收到 429。笔记本被单独撤销后，"
                      f"新请求在 {time.monotonic()-start:.3f} 秒内验证为 401，主令牌与手机仍可用。",flush=True)
                out, err = work.communicate(timeout=220)
                assert work.returncode==0,err
                answer = json.loads(out)["content"]
            assert answer.strip().rstrip("。")=="青竹",repr(answer)
            assert remote(api,phone,*ask)["content"]==answer
            export = remote(api,phone,"export",sid)
            assert len(export["messages"])==2
            idle(api)
            manage("backup",root/"state.zip")
            print("已接纳的真实 4B 问答完成，手机以原请求键取回",repr(answer),"，只保存一轮。",flush=True)

        env["QWEN_MANAGER_HOME"] = manage("restore",root/"state.zip","--into",root)
        with admin["gateway"](env) as api:
            for old in (master,phone,laptop,peer):
                assert api.get("/api/status",headers=auth(old)).status_code==401
            assert "启用" not in manage("device","list","林")
            manage("rotate","林")
            fresh = manage("device","rotate","林","手机")
            api.headers.update(auth(fresh))
            assert remote(api,fresh,"export",sid)==export
            assert remote(api,fresh,"status")["device"]=="手机"
            child = remote(api,fresh,"fork",sid,"--model","l2")["id"]
            result = remote(api,fresh,"chat","--stream","--session",child,"--prompt","项目代号是什么？只输出两个汉字。")
            assert result["content"].strip().rstrip("。")=="青竹",repr(result["content"])
            assert len(remote(api,fresh,"export",child)["messages"])==4
            idle(api)
            print("恢复后所有原凭据均失效。仅换发手机令牌，导出与备份前相同，"
                  "真实 9B 使用原项目记忆和分支历史回答",repr(result["content"]),"，后台回到待机。",flush=True)


if __name__=="__main__":
    main()
