"""Use a phone-width Chromium and a separate device CLI on an isolated live gateway."""
import base64
import json
import os
import runpy
import subprocess
from pathlib import Path

from local_qwen.config import REPO_ROOT


def verify(tab, accounts, token, url):
    sid = tab.js("state.session.id")
    owner = accounts.lookup(token)
    other = accounts.issue_device(owner.name,"桌面")
    store = accounts.workspace(owner)
    def cli(*args):
        run = subprocess.run([REPO_ROOT/"scripts/qwen-remote","--url",url,"--json",*args],
                             env={**os.environ,"QWEN_MANAGER_TOKEN":other},text=True,capture_output=True,check=True)
        return json.loads(run.stdout)
    tab.call("Emulation.setDeviceMetricsOverride",width=390,height=844,deviceScaleFactor=1,mobile=True)
    tab.wait("innerWidth===390 && document.documentElement.scrollWidth<=390")
    tab.js("el('remove').click()")
    tab.wait("el('delete-dialog').open && document.activeElement===el('delete-cancel')")
    for event in ("keyDown","keyUp"):
        tab.call("Input.dispatchKeyEvent",type=event,key="Escape",code="Escape",windowsVirtualKeyCode=27)
    tab.wait("!el('delete-dialog').open")
    assert len(cli("history",sid))==4
    tab.js("""el('prompt').value='下一班次的提问';el('max-tokens').value='512';
              el('key').value='未保存的记忆名';el('value').value='未保存的记忆值';el('remove').click()""")
    old = tab.js("({...deleteReview})")
    summary = tab.js("el('delete-summary').textContent")
    assert "观测记录已整理。" in summary
    if capture := os.environ.get("QWEN_DELETE_DIALOG_SCREENSHOT"):
        Path(capture).write_bytes(base64.b64decode(tab.call("Page.captureScreenshot",format="png")["data"]))
    added = cli("chat","--session",sid,"--prompt","桌面新增交接","--no-stream")
    assert added["content"]=="终端回答已保存。"
    cli("rename",sid,"桌面刚核对的标题")
    tab.wait("el('title').textContent==='桌面刚核对的标题' && el('delete-dialog').open")
    assert tab.js("({...deleteReview})")==old and tab.js("el('delete-summary').textContent")==summary
    tab.submit("delete-session",{})
    tab.wait("!el('delete-dialog').open && !el('delete-change').hidden && !state.busy")
    assert tab.js("el('messages').textContent.includes('桌面新增交接') && el('title').textContent==='桌面刚核对的标题'")
    assert tab.js("el('prompt').value==='下一班次的提问' && el('max-tokens').value==='512' && el('value').value==='未保存的记忆值'")
    assert tab.js("document.activeElement===el('delete-change')")
    assert len(cli("history",sid))==6
    if capture := os.environ.get("QWEN_DELETE_SCREENSHOT"):
        Path(capture).write_bytes(base64.b64decode(tab.call("Page.captureScreenshot",format="png")["data"]))
    print("390px 确认框默认聚焦取消，Escape 保留会话。桌面追加并改名，后台同步后确认框仍使用打开时的条件。",flush=True)
    print("冲突后显示最新标题及问答，消息草稿、512 token 预算与未保存的记忆都在。",flush=True)

    for i in range(24):
        store.append_turn(sid,f"班次附件{i}", "已核对")
    tab.submit("search",{"query":"桌面新增交接"})
    tab.js("el('sessions').querySelector('button').click()")
    tab.wait("!state.busy && !el('latest').hidden && el('messages').querySelector('mark')!==null")
    tab.js("el('remove').click()")
    tab.submit("delete-session",{})
    tab.wait("!state.busy && !el('delete-change').hidden && el('messages').textContent.includes('班次附件23')")
    assert len(cli("history",sid))==54
    tab.js("el('remove').click()")
    tab.submit("delete-session",{})
    tab.wait("state.session===null && el('pending').textContent.includes('草稿') && !state.busy")
    assert store.session(sid) is None
    assert tab.js("el('prompt').value==='下一班次的提问' && el('max-tokens').value==='512'")
    print("从较早搜索结果删除时先回到最新 40 条，54 条消息完整保留；再次明确确认后删除，输入草稿仍可用于新会话。")
    tab.submit("create",{"model":"l1","project":"单独复验"})
    scratch = tab.js("state.session.id")
    assert tab.js("el('prompt').value==='下一班次的提问'")
    tab.js("""clearTimeout(state.timer);el('remove').click();
              (()=>{const original=window.fetch.bind(window);
              window.fetch=async (...args)=>{
                  if(String(args[0]).endsWith('/delete')){
                      window.fetch=original;
                      return new Response('null',{status:200});
                  }
                  return original(...args);
              };})()""")
    tab.submit("delete-session",{})
    tab.wait("el('delete-dialog').open && el('delete-error').textContent.includes('未确认删除')")
    assert store.session(scratch) is not None
    tab.js("""(()=>{const original=window.fetch.bind(window);
              window.fetch=async (...args)=>{
                  const reply=await original(...args);
                  if(String(args[0]).endsWith('/delete') && reply.status===204){
                      window.fetch=original;
                      throw new TypeError('回执丢失');
                  }
                  return reply;
              };})()""")
    tab.submit("delete-session",{})
    tab.wait("el('delete-dialog').open && el('delete-error').textContent.includes('回执丢失')")
    assert store.session(scratch) is None
    tab.submit("delete-session",{})
    tab.wait("!el('delete-dialog').open && !state.session && el('prompt').value==='下一班次的提问'")
    print("异常的 200 回包没有导致界面宣布删除。真实 204 回执丢失后再核对，页面收敛到已删除状态并保留草稿。")


if __name__=="__main__":
    helper = Path(__file__).resolve().parents[1]/"003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify)
