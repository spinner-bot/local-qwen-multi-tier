"""Run real TCP imports for a large account, competing devices, and one remaining slot in a scope."""
import hashlib
import json
import os
import runpy
import sqlite3
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx
from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT


def archive(rows):
    return json.dumps({"format":"local-qwen-memories","schema_version":1,"memories":rows},
                      ensure_ascii=False).encode()


def main():
    helper=Path(__file__).resolve().parents[1]/"010-工作区备份与恢复/在线恢复验收.py"
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        registry=Accounts(root/"state")
        src,dest,race=[registry.issue(name) for name in ("原件","大文件","并发")]
        tokens=[registry.issue_device("并发",str(i)) for i in range(16)]
        source=registry.workspace(registry.lookup(src))
        def rows():
            for p in range(1024):
                for k in range(8):
                    yield str(p),str(k),f"{p}-{k} "+'恢复归档 «中文»\n🙂' * 80
        with closing(sqlite3.connect(source.path)) as db, db:
            db.executemany("INSERT INTO project_memories VALUES(?,?,?)",rows())
        file=root/"large.json"
        env={**os.environ,"QWEN_MANAGER_HOME":str(registry.root)}
        def cli(url,token,*args):
            res=subprocess.run([REPO_ROOT/"scripts/qwen-remote","--url",url,"--json",*args],
                               env={**env,"QWEN_MANAGER_TOKEN":token},capture_output=True,text=True,timeout=90)
            assert res.returncode==0,res.stderr
            return res.stdout
        with runpy.run_path(str(helper))["gateway"](env) as api:
            url=str(api.base_url)
            cli(url,src,"export-memories","--output",file)
            started=time.perf_counter()
            review=json.loads(cli(url,dest,"import-memories",file))
            reviewed=time.perf_counter()
            assert review["missing"] == 8192 and review["can_apply"]
            assert not registry.workspace_path(registry.lookup(dest)).exists()
            result=json.loads(cli(url,dest,"import-memories",file,"--apply",review["revision"],"--request-key","large"))
            finished=time.perf_counter()
            assert result["added"]==8192 and not result["conflicts"]
            restored=root/"after.json"
            cli(url,dest,"export-memories","--output",restored)
            def digest(path):
                with path.open("rb") as src_file:
                    return hashlib.file_digest(src_file,"sha256").hexdigest()
            assert digest(file)==digest(restored)
            print(f"1024 个无会话项目、8,192 条记忆、{file.stat().st_size:,} 字节，终端预览 {reviewed-started:.3f} 秒、"
                  f"确认 {finished-reviewed:.3f} 秒。恢复后完整导出 SHA-256 {digest(file)}。",flush=True)

            route="/api/memories/import"
            def post(data,token,**options):
                headers={"Content-Type":"application/json","Authorization":"Bearer "+token}
                params={}
                if options:
                    headers["Idempotency-Key"]=options["key"]
                    params={"mode":"apply","revision":options["rev"]}
                return api.post(route,content=data,headers=headers,params=params)
            fixtures=[]
            for mode in ("原键","不同键"):
                data=archive([{"project":mode,"key":"代号","value":mode}])
                rev=post(data,race).json()["revision"]
                barrier=threading.Barrier(16)
                def worker(i):
                    barrier.wait(15)
                    key="shared" if mode=="原键" else "distinct-"+str(i)
                    res=post(data,tokens[i],key=key,rev=rev)
                    return res.status_code,res.json()
                with ThreadPoolExecutor(16) as pool:
                    out=list(pool.map(worker,range(16)))
                codes=[code for code,_ in out]
                if mode=="原键":
                    assert codes.count(200)==16 and all(row==out[0][1] for _,row in out),codes
                else:
                    assert codes.count(200)==1 and codes.count(412)==15,codes
                print(mode,"16 设备同一预览竞争，HTTP 200 / 412",codes.count(200),"/",codes.count(412))
            store=registry.workspace(registry.lookup(race))
            for i in range(31):
                store.remember(str(i),"已占用","限额")
            for i in range(2):
                blob=archive([{"project":"限额","key":"竞争"+str(i),"value":"申请"}])
                fixtures.append((blob,post(blob,race).json()["revision"]))
            barrier=threading.Barrier(2)
            def fill(i):
                blob,rev=fixtures[i]
                barrier.wait(5)
                return post(blob,tokens[i],key="last-slot"+str(i),rev=rev).status_code
            with ThreadPoolExecutor(2) as pool:
                assert sorted(pool.map(fill,range(2)))==[200,412]
            assert len(store.memories("限额"))==32
            with closing(sqlite3.connect(store.path)) as db:
                assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
                assert db.execute("SELECT count(*) FROM memory_import_receipts").fetchone()==(3,)
            assert api.get("/api/status",headers={"Authorization":"Bearer "+race}).json()["model"] is None
            print("两个不同文件同时竞争最后一个名额，只有一个提交，范围内恰好 32 条。三次已提交批次各有一个回执，数据库完整，模型待机。")


if __name__=="__main__":
    main()
