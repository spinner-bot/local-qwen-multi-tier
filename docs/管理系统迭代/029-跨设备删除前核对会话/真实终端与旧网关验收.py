"""Drive a real PTY through confirmation and try the new client against the actual previous release."""
import json
import os
import pty
import runpy
import select
import subprocess
import tempfile
import time
from pathlib import Path

from local_qwen.accounts import Accounts
from local_qwen.config import REPO_ROOT


def main():
    admin = runpy.run_path(str(Path(__file__).resolve().parents[1]/"010-工作区备份与恢复/在线恢复验收.py"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        old = root/"v1.8"
        subprocess.run(["git","clone","--quiet","--no-hardlinks","--branch","manager-v1.8.0","-c",
                        "advice.detachedHead=false",REPO_ROOT,old],check=True)
        accounts = Accounts(root/"state")
        token = accounts.issue("终端验收")
        store = accounts.workspace(accounts.lookup(token))
        sid = store.create_session("l1")
        store.append_turn(sid,"交接标题","末条含编号 A-01")
        env = {**os.environ,"QWEN_MANAGER_HOME":str(root/"state"),"QWEN_MANAGER_TOKEN":token}
        def argv(api,*args):
            return [REPO_ROOT/"scripts/qwen-remote","--url",str(api.base_url),"--json",*args]
        def batch(api,*args):
            return subprocess.run(argv(api,*args),env=env,stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=20)
        def terminal(api,reply,before_confirm=None):
            master, slave = pty.openpty()
            try:
                with subprocess.Popen(argv(api,"delete",sid),env=env,stdin=slave,stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as child:
                    try:
                        prefix = b""
                        deadline = time.monotonic()+10
                        while "输入 y 确认删除".encode() not in prefix:
                            remaining = deadline-time.monotonic()
                            if remaining<=0 or not select.select([child.stderr],[],[],remaining)[0]:
                                raise AssertionError("确认提示未出现")
                            chunk = os.read(child.stderr.fileno(),4096)
                            assert chunk,"终端提前退出"
                            prefix += chunk
                        if before_confirm:
                            before_confirm()
                        os.write(master,(reply+"\n").encode())
                        out,err = child.communicate(timeout=10)
                        return child.returncode,out.decode(),(prefix+err).decode()
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.wait(5)
            finally:
                os.close(slave)
                os.close(master)

        with admin["gateway"](env,manager=old/"scripts/qwen-manager") as api:
            old_head = json.loads(batch(api,"status","--session",sid).stdout)["session"]
            fail = batch(api,"delete",sid,"--if-title",old_head["title"],"--if-latest",str(old_head["latest_id"]))
            assert fail.returncode==1 and "未提供核对删除接口" in fail.stderr and not fail.stdout
            assert len(json.loads(batch(api,"history",sid).stdout))==2
            print("新 CLI 连接真实 v1.8 网关，删除命令明确失败，原会话仍可完整读取。",flush=True)
        with admin["gateway"](env) as api:
            for flags in ([],["--if-title","交接标题"],["--if-latest","2"],["--if-title","","--if-latest","-1"]):
                fail = batch(api,"delete",sid,*flags)
                assert fail.returncode!=0 and not fail.stdout
            code,out,err = terminal(api,"")
            assert code==0 and json.loads(out)=={"id":sid,"deleted":False}
            assert "交接标题" in err and "末条含编号 A-01" in err and len(store.history(sid))==2
            code,out,err = terminal(api,"y",lambda:store.append_turn(sid,"另一端新增","需保留"))
            assert code==1 and not out and "412" in err and "最新消息编号" in err and len(store.history(sid))==4
            code,out,err = terminal(api,"Y")
            assert code==0 and json.loads(out)=={"id":sid,"deleted":True} and "需保留" in err
            assert store.session(sid) is None
            print("真实伪终端在标准错误显示审阅标题和最新消息。回车取消；提示期间写入新问答，再输入 y 得到 412。")
            print("重新运行命令看到新回答后确认删除。非交互缺少任一条件以及负编号均失败。")


if __name__=="__main__":
    main()
