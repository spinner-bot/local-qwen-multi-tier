"""Compare the gateway's persisted measurements with the token IDs from real local generations."""
import json
import os
import runpy
import subprocess
import tempfile
from pathlib import Path

from local_qwen.config import REPO_ROOT


def main():
    rounds = Path(__file__).resolve().parents[1]
    admin = runpy.run_path(str(rounds/"010-工作区备份与恢复/在线恢复验收.py"))
    cpu = runpy.run_path(str(rounds/"002-统一推理入口与按需调度/实机验收.py"))
    idle = runpy.run_path(str(rounds/"021-保留历史的跨模型分支续聊/真实模型续聊与恢复.py"))["while_idle"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        trace = root/"token-ids.jsonl"
        env = {**os.environ, **cpu["cpu_environment"](root), "QWEN_MANAGER_HOME":str(root/"state"),
               "HF_HUB_OFFLINE":"1","QWEN_TEST_CPU_TOKEN_TRACE":str(trace)}
        def manage(*args):
            return admin["command"](env,*args)
        manage("issue","甲")
        phone,desk = [manage("device","issue","甲",d) for d in ("平板","桌面")]
        b = manage("issue","乙")
        def cli(api,t,*args):
            out = subprocess.run([REPO_ROOT/"scripts/qwen-remote","--url",str(api.base_url),"--json",*args],
                                 env={**env,"QWEN_MANAGER_TOKEN":t},capture_output=True,text=True,timeout=260)
            assert out.returncode==0,out.stderr
            return json.loads(out.stdout)
        def receipts():
            result=[]
            for line in trace.read_text().splitlines():
                row=json.loads(line)
                p,c=len(row["input_ids"]),len(row["output_ids"])
                result.append({"prompt_tokens":p,"completion_tokens":c,"total_tokens":p+c})
            return result
        with admin["gateway"](env) as api:
            api.headers["Authorization"]="Bearer "+phone
            sid=api.post("/api/sessions",json={"model":"l1","project":"交接"}).json()["id"]
            args=("chat","--session",sid,"--prompt","本次代号为青竹。只回复收到。","--request-key","first")
            first=cli(api,phone,*args)
            assert first["usage"]==receipts()[0]
            replay=cli(api,desk,*args,"--stream")
            assert replay["usage"]==first["usage"] and len(receipts())==1
            second=cli(api,desk,"chat","--stream","--session",sid,"--prompt","本次代号是什么？只回复两个汉字。")
            assert second["content"].strip().rstrip("。")=="青竹" and second["usage"]==receipts()[1]
            history=cli(api,phone,"history",sid)
            assert [r["usage"] for r in history if r["role"]=="assistant"]==receipts()
            total=cli(api,phone,"usage","--days","1")["totals"]
            measured=receipts()
            assert total=={"requests":2,"reported_requests":2,**{key:sum(r[key] for r in measured) for key in measured[0]}}
            print("真实 4B 普通、流式工作区问答逐条对照 tokenizer 输入和生成输出序列，输入/输出 token",
                  [(m["prompt_tokens"],m["completion_tokens"]) for m in measured],"；跨设备重放未新增生成。",flush=True)
            idle(api)
            api.headers["Authorization"]="Bearer "+b
            body={"model":"l2","messages":[{"role":"user","content":"只回复好的。"}],"max_tokens":8}
            plain=api.post("/v1/chat/completions",json=body)
            plain.raise_for_status()
            assert plain.json()["usage"]==receipts()[2]
            wire=api.post("/v1/chat/completions",json={**body,"stream":True,"stream_options":{"include_usage":True}})
            wire.raise_for_status()
            events=[json.loads(line[6:]) for line in wire.text.splitlines() if line.startswith("data: {")]
            assert events[-1]["usage"]==receipts()[3] and "data: [DONE]" in wire.text
            unknown=api.post("/v1/chat/completions",json={**body,"stream":True})
            assert unknown.is_success and '"usage"' not in unknown.text
            actual=receipts()
            assert len(actual)==5
            report=cli(api,b,"usage")["totals"]
            assert report=={"requests":3,"reported_requests":2,**{key:actual[2][key]+actual[3][key] for key in actual[2]}}
            assert cli(api,desk,"usage")["totals"]==total
            print("真实 9B 原生普通和请求用量的 SSE 均与 token 序列一致。第三次原生 SSE 沿用调用方选项，归入缺回执。乙的汇总",report,flush=True)
            idle(api)
            api.headers["Authorization"]="Bearer "+phone
            fork=cli(api,desk,"fork",sid,"--model","l2")["id"]
            assert [r["usage"] for r in cli(api,phone,"history",fork) if r["role"]=="assistant"]==measured
            api.delete("/api/sessions/"+sid).raise_for_status()
            backup=root/"workspace.zip"
            manage("backup",backup)
        env["QWEN_MANAGER_HOME"]=manage("restore",backup,"--into",root)
        a=manage("rotate","甲")
        b=manage("rotate","乙")
        with admin["gateway"](env) as api:
            assert cli(api,a,"usage")["totals"]==total and cli(api,b,"usage")["totals"]==report
            assert cli(api,a,"history",fork)[-1]["usage"]==measured[-1]
            print("分支继承原回答回执，删除源会话后总量保持。异位恢复并换发凭据，双方个人统计和历史逐项一致。")


if __name__=="__main__":
    main()
