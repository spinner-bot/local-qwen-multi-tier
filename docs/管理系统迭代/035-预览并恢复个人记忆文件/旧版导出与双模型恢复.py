"""Restore an original v1.10 file into a second account and verify prompts with real offline CPU weights."""
import hashlib
import json
import os
import runpy
import subprocess
import tempfile
from pathlib import Path

from local_qwen.config import REPO_ROOT


def main():
    rounds = Path(__file__).resolve().parents[1]
    tools = runpy.run_path(str(rounds / "010-工作区备份与恢复/在线恢复验收.py"))
    cpu = runpy.run_path(str(rounds / "002-统一推理入口与按需调度/实机验收.py"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        old = root / "old"
        subprocess.run(["git","-c","advice.detachedHead=false","clone","--quiet","--no-hardlinks",
                        "--branch","manager-v1.10.0",REPO_ROOT,old],check=True)
        env = {**os.environ, **cpu["cpu_environment"](root), "QWEN_MANAGER_HOME":str(root/"state"),
               "LLM_RUN_DIR":str(root/"run"), "HF_HUB_OFFLINE":"1"}
        def manage(*args):
            return tools["command"](env,*args)
        a,b = [manage("issue",name) for name in ("来源","目标")]
        device = manage("device","issue","目标","平板")
        file = root / "记忆.json"
        def command(api, token, *args, repo=REPO_ROOT):
            return subprocess.run([repo/"scripts/qwen-remote","--url",str(api.base_url),"--json",*args],
                                  capture_output=True,text=True,env={**env,"QWEN_MANAGER_TOKEN":token})
        def restore(api, token, *args):
            proc = command(api,token,"import-memories",file,*args)
            assert proc.returncode == 0, proc.stderr
            return json.loads(proc.stdout)
        with tools["gateway"](env, manager=old/"scripts/qwen-manager") as api:
            api.headers["Authorization"] = "Bearer "+a
            for p,k,v in (("","我的代号","琥珀"),("迁移项目","我的代号","青竹"),("","语言","中文"),("归档项目","标签","来源")):
                api.put("/api/memories",json={"project":p,"key":k,"value":v}).raise_for_status()
            assert command(api,a,"export-memories","--output",file,repo=old).returncode == 0
            unsupported = command(api,device,"import-memories",file)
            assert unsupported.returncode != 0 and "升级网关" in unsupported.stderr
        def ask(api, model, project, wanted):
            session=api.post("/api/sessions",json={"model":model,"project":project})
            session.raise_for_status()
            reply=api.post("/api/sessions/"+session.json()["id"]+"/turns",
                           json={"content":"我的代号是什么？只输出代号。","max_tokens":12})
            reply.raise_for_status()
            answer=reply.json()["content"].strip()
            assert answer.rstrip("。")==wanted,answer
            print("真实",model,"生成",repr(answer),flush=True)
        backup = root/"backup.zip"
        with tools["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer "+b
            api.put("/api/memories",json={"key":"语言","value":"日语"}).raise_for_status()
            review = restore(api,device)
            assert (review["missing"],review["same"],review["conflicts"]) == (3,0,1)
            args=("--apply",review["revision"],"--request-key","verified-restore")
            result=restore(api,b,*args)
            assert result["added"]==3 and api.get("/api/status").json()["model"] is None
            assert {r["key"]:r["value"] for r in api.get("/api/memories").json()} == {"语言":"日语","我的代号":"琥珀"}
            assert api.get("/api/memories/export",headers={"Authorization":"Bearer "+a}).content == file.read_bytes()
            print("v1.10.0 原版导出的 4 条记忆经新终端预览，新增三条并保留目标原有语言。文件 SHA-256",
                  hashlib.sha256(file.read_bytes()).hexdigest(),flush=True)
            ask(api,"l1","","琥珀")
            manage("backup",backup)
        env["QWEN_MANAGER_HOME"]=manage("restore",backup,"--into",root)
        with tools["gateway"](env) as api:
            assert command(api,device,"import-memories",file,*args).returncode != 0
            fresh=manage("rotate","目标")
            mobile=manage("device","rotate","目标","平板")
            api.headers["Authorization"]="Bearer "+fresh
            api.delete("/api/memories",params={"project":"归档项目","key":"标签"}).raise_for_status()
            assert restore(api,mobile,*args) == result
            assert api.get("/api/memories",params={"project":"归档项目"}).json()==[]
            ask(api,"l2","迁移项目","青竹")
            print("异位恢复后旧设备失效。新设备以原键取得完整回执，主动删除的记忆保持删除，项目同名记忆仍用于推理。")


if __name__ == "__main__":
    main()
