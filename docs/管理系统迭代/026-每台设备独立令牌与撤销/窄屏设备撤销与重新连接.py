"""Exercise actual Chromium and the administrative and remote CLIs with independently issued tokens."""
import base64
import json
import os
import runpy
import subprocess
from pathlib import Path

from local_qwen.config import REPO_ROOT


def verify(tab, accounts, primary, url):
    sid = tab.js("state.session.id")
    owner = accounts.lookup(primary).name
    env = {**os.environ,"QWEN_MANAGER_HOME":str(accounts.root)}
    def admin(action,*args):
        return subprocess.check_output([REPO_ROOT/"scripts/qwen-manager","device",action,owner,*args],
                                       env=env,text=True).strip()
    def remote(token,*args):
        return subprocess.check_output([REPO_ROOT/"scripts/qwen-remote","--url",url,*args],
                                       env={**env,"QWEN_MANAGER_TOKEN":token},text=True).strip()
    def capture(variable):
        if os.environ.get(variable):
            shot = tab.call("Page.captureScreenshot",format="png")
            Path(os.environ[variable]).write_bytes(base64.b64decode(shot["data"]))

    tablet = admin("issue","值班平板")
    office = admin("issue","办公室电脑")
    assert tablet != office and tablet != primary
    tab.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
    tab.js("el('logout').click()")
    tab.submit("access",{"token":tablet})
    tab.wait("!el('workspace').hidden && el('runtime').textContent.includes('值班平板')")
    tab.js("el('sessions').querySelector('button').click()")
    tab.wait("!state.busy && el('messages').children.length===4")
    assert "当前设备 办公室电脑" in remote(office,"status")
    assert json.loads(remote(office,"--json","status"))["device"] == "办公室电脑"
    capture("QWEN_DEVICE_SCREENSHOT")

    # Let an already authorized search arrive after the device has been signed out.
    tab.js("""window.realFetch=window.fetch; window.fetch=async (...args)=>{
            const result=await window.realFetch(...args);
            if(String(args[0]).startsWith('/api/sessions?') && String(args[0]).includes('q=')){
                window.fetch=window.realFetch;
                const original=result.json.bind(result);
                result.json=async ()=>{
                    const rows=await original();
                    await new Promise(resolve=>window.resumeSearch=resolve);
                    return rows;
                };
            }
            return result;
        };
        el('query').value='已整理'; el('search').requestSubmit()""")
    tab.wait("typeof window.resumeSearch==='function' && state.busy")
    admin("revoke","值班平板")
    tab.wait("!el('login').hidden && !el('login-reason').hidden && el('login-reason').textContent.includes('失效')")
    tab.js("window.resumeSearch()")
    tab.wait("!state.busy && !state.token && !el('sessions').children.length && !el('messages').children.length")
    assert tab.js("el('runtime').textContent==='' && !el('memories').children.length && el('token').value===''")
    tab.wait("document.activeElement===el('token')")
    capture("QWEN_RECONNECT_SCREENSHOT")
    assert remote(office,"rename",sid,"设备交接记录") == "设备交接记录"
    replacement = admin("rotate","值班平板")
    tab.submit("access",{"token":replacement})
    tab.wait("!el('workspace').hidden && el('sessions').textContent.includes('设备交接记录') && !state.busy")
    assert tab.js("el('login-reason').hidden && el('runtime').textContent.includes('值班平板')")
    devices = admin("list")
    assert all(secret not in devices for secret in (office,tablet,replacement,primary))
    print("390px 工作台与独立终端使用不同设备令牌进入同一工作区。仅撤销平板后，前台轮询返回登录页并说明原因。",flush=True)
    print("撤销前已发出的搜索响应迟到，页面仍清空了历史和记忆。办公室终端继续改名，换发后的平板可读到新标题。",flush=True)

    long_name = "终端"+"a"*62
    long_token = admin("issue",long_name)
    tab.js("el('logout').click()")
    tab.submit("access",{"token":long_token})
    tab.wait("!state.busy && !el('workspace').hidden && el('runtime').textContent.includes('aaaa')")
    assert tab.js("innerWidth===390 && document.documentElement.scrollWidth<=390")
    print("64 字符的设备名在窄屏内换行，列表只显示名称和状态。",flush=True)


if __name__=="__main__":
    helper = Path(__file__).resolve().parents[1]/"003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
