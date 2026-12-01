"""Exercise a real browser, standalone qwen-remote process and one shared gateway."""
import json
import os
import runpy
import subprocess
import time
from pathlib import Path

import httpx
from local_qwen.config import REPO_ROOT


def evaluate(tab, expression):
    result = tab.call("Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True)
    if result.get("exceptionDetails"):
        raise RuntimeError(result["exceptionDetails"])
    return result["result"].get("value")


def verify(tab, accounts, token, url):
    env = {**os.environ, "QWEN_MANAGER_TOKEN":token}
    store = accounts.workspace(accounts.lookup(token))

    def new():
        tab.submit("create", {"model":"l1", "project":"同步"})
        return tab.js("state.session.id")

    def remote(sid, prompt):
        proc = subprocess.run([REPO_ROOT/"scripts/qwen-remote", "--url", url, "--json", "chat", "--session", sid,
                               "--prompt", prompt], env=env, capture_output=True, text=True, check=True)
        assert json.loads(proc.stdout)["content"] == "终端回答已保存。"

    def rendered():
        return tab.js("Array.from(el('messages').children, node=>node.lastChild.textContent)")

    sid = new()
    tab.js("el('prompt').value='保留的草稿'; performance.clearResourceTimings()")
    start = time.monotonic()
    remote(sid, "异地终端第一问")
    tab.wait("el('messages').children.length===2")
    elapsed = time.monotonic() - start
    assert rendered() == ["异地终端第一问", "终端回答已保存。"]
    assert tab.js("el('prompt').value==='保留的草稿' && el('title').textContent==='异地终端第一问'")
    evaluate(tab, "refreshStatus()")
    reads = tab.js("performance.getEntriesByType('resource').map(e=>new URL(e.name)).filter(u=>u.pathname==="
                   +json.dumps("/api/sessions/"+sid)+" && u.searchParams.has('after')).length")
    assert reads == 1, reads
    cli = [REPO_ROOT/"scripts/qwen-remote", "--url", url]
    head = json.loads(subprocess.check_output([*cli, "--json", "status", "--session", sid], env=env))["session"]
    assert head["id"] == sid and head["latest_id"] == tab.js("state.lastMessage")
    assert "最新消息" in subprocess.check_output([*cli, "status", "--session", sid], env=env, text=True)
    print(f"真实终端首轮提交后，前台浏览器在 {elapsed:.2f} 秒内自动显示；草稿保留，空闲复查未重读历史")

    tab.js("clearTimeout(state.timer)")
    remote(sid, "在网页发送之前提交")
    tab.submit("compose", {"prompt":"网页接续"})
    assert rendered() == ["异地终端第一问", "终端回答已保存。", "在网页发送之前提交", "终端回答已保存。",
                          "网页接续", "观测记录已整理。"]
    evaluate(tab, "refreshStatus()")
    assert len(rendered()) == 6

    tab.js("""window.originalFetch=window.fetch.bind(window);
        window.fetch=async (...args)=>{
          if (String(args[0]).includes('?after=')) {
            window.fetch=originalFetch;
            return new Response('{"detail":"中断测试"}', {status:503});
          }
          return originalFetch(...args);
        }""")
    tab.submit("compose", {"prompt":"确认后同步中断"})
    assert tab.js("el('messages').querySelectorAll('[data-provisional]').length===2")
    evaluate(tab, "refreshStatus()")
    assert len(rendered()) == 8 and rendered()[-2:] == ["确认后同步中断","观测记录已整理。"]
    assert tab.js("el('messages').querySelector('[data-provisional]')===null")
    print("本机与远端交错提交保持数据库顺序，成功回答后的增量读取失败也能恢复，重复轮询没有重复消息")

    tab.js("clearTimeout(state.timer)")
    remote(sid, "迟到的旧会话")
    tab.js("""window.fetch=async (...args)=>{
        const result=await originalFetch(...args);
        if (String(args[0]).includes('?after=')) {
          window.fetch=originalFetch;
          await new Promise(resolve=>{window.releaseOld=resolve});
        }
        return result;
    }; window.oldSync=refreshStatus(); void 0""")
    tab.wait("typeof window.releaseOld==='function'")
    active = new()
    tab.js("el('prompt').value='切换后的草稿'; releaseOld()")
    evaluate(tab, "oldSync")
    assert rendered() == [] and tab.js("el('prompt').value==='切换后的草稿'")
    print("切换到新会话再放行旧会话响应，新视图和草稿均保持正确")

    for i in range(45):
        store.append_turn(active, f"积压记录{i:02d}", f"积压回答{i:02d}")
    evaluate(tab, "refreshStatus()")
    assert len(rendered()) == 40 and rendered()[0] == "积压记录25" and rendered()[-1] == "积压回答44"
    tab.js("el('messages').scrollTop=100; window.readerY=el('messages').scrollTop")
    remote(active, "阅读旧消息时新增")
    evaluate(tab, "refreshStatus()")
    assert tab.js("!el('latest').hidden && el('messages').scrollTop===readerY && el('prompt').value==='切换后的草稿'")
    assert rendered()[-1] == "积压回答44"
    tab.js("el('latest').click()")
    tab.wait("!state.busy && el('latest').hidden")
    assert rendered()[-2:] == ["阅读旧消息时新增","终端回答已保存。"]
    print("积压 90 条时只展示最新 40 条，阅读旧记录时保留滚动位置与草稿，回到最新可见远端新增")

    store.clear_history(active)
    evaluate(tab, "refreshStatus()")
    assert rendered() == [] and tab.js("state.lastMessage===0 && el('prompt').value==='切换后的草稿'")
    with httpx.Client(base_url=url, headers={"Authorization":"Bearer "+token}, trust_env=False) as client:
        client.delete("/api/sessions/"+active).raise_for_status()
    evaluate(tab, "refreshStatus()")
    assert tab.js("!state.session && !el('compose').hidden && el('send').hidden && el('prompt').value==='切换后的草稿'")
    new()
    assert tab.js("el('prompt').value==='切换后的草稿' && !el('send').hidden")
    tab.submit("compose", {})
    assert rendered() == ["切换后的草稿", "观测记录已整理。"]
    print("远端删除后清除旧历史，保留草稿，新建会话可直接发出")


if __name__ == "__main__":
    helper = Path(__file__).resolve().parents[1] / "003-跨终端会话与工作台/浏览器验收.py"
    runpy.run_path(str(helper))["main"](verify_more=verify)
