"""Run store, CLI and concurrent network clients on temporary loopback ports. No inference needed."""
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
from pathlib import Path

import ijson

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT


def digest_rows(file):
    digest = hashlib.sha256()
    count = 0
    with file.open("rb") as source:
        for row in ijson.items(source, "messages.item"):
            row.pop("id")
            digest.update(json.dumps(row, ensure_ascii=False, sort_keys=True).encode()+b"\n")
            count += 1
    return count,digest.hexdigest()


def main():
    rounds = Path(__file__).resolve().parents[1]
    gateway = runpy.run_path(str(rounds/"010-工作区备份与恢复/在线恢复验收.py"))["gateway"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = {**os.environ,"QWEN_MANAGER_HOME":str(root/"state")}
        accounts = Accounts(root/"state")
        token = accounts.issue("长记录")
        device = accounts.issue_device("长记录","第二终端")
        store = accounts.workspace(accounts.lookup(token))
        sid = store.create_session("l1","长记录")
        turns = 25000
        with sqlite3.connect(store.path) as db:
            def rows():
                for i in range(turns):
                    yield sid,"user",f"{i}号观测题："+"测试数值，"*20,"旧时间",None,None,None
                    yield sid,"assistant",f"{i}号答复："+"白天晴朗，夜间有风。"*25,"旧时间","length",i,min(i,20)
            db.executemany("""INSERT INTO messages(session_id,role,content,created_at,finish_reason,history_total_turns,
                              history_included_turns) VALUES(?,?,?,?,?,?,?)""",rows())
        source,copy = root/"导出.json",root/"复核.json"
        with gateway(env) as api:
            url = str(api.base_url)
            auth = {"Authorization":"Bearer "+token,"Content-Type":"application/json"}
            api.headers.update(auth)
            def cli(*args):
                run = subprocess.run([REPO_ROOT/"scripts/qwen-remote","--url",url,"--json",*args],
                                     env={**env,"QWEN_MANAGER_TOKEN":token},text=True,capture_output=True,timeout=150)
                assert run.returncode == 0,run.stderr
                return json.loads(run.stdout) if run.stdout.strip() else None
            cli("export",sid,"--output",source)
            start = time.monotonic()
            restored = cli("import",source,"--request-key","large")["id"]
            elapsed = time.monotonic()-start
            cli("export",restored,"--output",copy)
            first,replayed = digest_rows(source),digest_rows(copy)
            assert first == replayed and first[0] == turns*2 and restored != sid
            print(f"真实 CLI 导出及恢复 {turns:,} 轮 / {first[0]:,} 条 / {source.stat().st_size:,} 字节。")
            print(f"上传、验证、事务写入及 CLI 往返耗时 {elapsed:.3f} 秒；忽略重新分配的编号，逐条摘要 {first[1]}。")
            tiny = store.create_session("l1")
            small = api.get("/api/sessions/"+tiny+"/export?format=json").content
            entered,release = threading.Event(),threading.Event()
            def slow():
                yield small[:10]
                entered.set()
                assert release.wait(20)
                yield small[10:]
            with ThreadPoolExecutor(12) as pool:
                waiting = pool.submit(api.post,"/api/sessions/import",content=slow())
                try:
                    assert entered.wait(5)
                    assert api.get("/api/status").json()["model"] is None
                    assert len(store.list_sessions()) == 3
                finally:
                    release.set()
                assert waiting.result().status_code == 201
                def send(i):
                    t = token if i%2 else device
                    result = api.post("/api/sessions/import",headers={"Authorization":"Bearer "+t,
                                      "Idempotency-Key":"shared-key"},content=small)
                    return result.status_code,result.json()["id"]
                attempts = list(pool.map(send,range(32)))
            assert sorted(code for code,_ in attempts) == [200]*31+[201]
            assert len({identity for _,identity in attempts}) == 1 and len(store.list_sessions()) == 5
            def damaged():
                with source.open("rb") as stream:
                    yield from iter(lambda:stream.read(128*1024),b"")
                yield b'{"extra":1}'
            assert api.post("/api/sessions/import",content=damaged()).status_code == 422
            assert len(store.list_sessions()) == 5 and api.get("/api/status").json()["model"] is None
            with sqlite3.connect(store.path) as db:
                assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                assert not db.execute("PRAGMA foreign_key_check").fetchall()
            print("慢速分块上传期间可以读取网关状态，工作区尚未出现新会话。")
            print("两枚设备凭证并发 32 次同键导入，1 次 201、31 次 200、同一副本。大文件末尾追加无效对象得到 422；会话数、数据库完整性、外键及模型待机均通过。")


if __name__=="__main__":
    main()
