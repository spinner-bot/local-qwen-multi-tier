"""Exercise the administrator CLI, two production gateways, SQLite snapshots and real L1 CPU weights."""
import os
import runpy
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from local_qwen.config import REPO_ROOT


MANAGER = REPO_ROOT / "scripts/qwen-manager"


def command(env, *args):
    return subprocess.check_output([MANAGER, *args], env=env, text=True).strip()


@contextmanager
def gateway(env, *, manager=MANAGER):
    with socket.socket() as first, socket.socket() as second:
        first.bind(("127.0.0.1", 0))
        second.bind(("127.0.0.1", 0))
        port, backend = first.getsockname()[1], second.getsockname()[1]
    proc = subprocess.Popen([manager, "serve", "--port", str(port), "--backend-port", str(backend),
                             "--idle-seconds", "1"], env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=300) as client:
            for _ in range(200):
                if proc.poll() is not None:
                    raise RuntimeError("网关启动失败")
                try:
                    if client.get("/health").is_success:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(.05)
            else:
                raise AssertionError("网关没有就绪")
            yield client
    finally:
        proc.terminate()
        proc.wait(timeout=35)
    for number in (port, backend):
        with socket.socket() as sock:
            assert sock.connect_ex(("127.0.0.1", number)) != 0


def main():
    helper = Path(__file__).resolve().parents[1] / "002-统一推理入口与按需调度/实机验收.py"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = {**os.environ, **runpy.run_path(str(helper))["cpu_environment"](root),
               "QWEN_MANAGER_HOME": str(root / "live")}
        old = command(env, "issue", "验收")
        command(env, "access", "验收", "--models", "l1", "--limit", "2")
        prompt = {"content": "我的代号是什么？请只输出代号。"}
        key = {"Idempotency-Key": "restore-check"}
        archive = root / "workspace.zip"
        with gateway(env) as live:
            live.headers["Authorization"] = "Bearer " + old
            saved = live.put("/api/memories", json={"project":"迁移", "key":"用户代号", "value":"琥珀"})
            saved.raise_for_status()
            revision = saved.json()["revision"]
            session = live.post("/api/sessions", json={"model":"l1", "project":"迁移"})
            session.raise_for_status()
            route = "/api/sessions/" + session.json()["id"]
            before = live.post(route+"/turns", headers=key, json=prompt)
            before.raise_for_status()
            assert "琥珀" in before.json()["content"]
            original = live.get(route+"/export?format=json")
            original.raise_for_status()
            assert original.json()["messages"][-1]["content"] == before.json()["content"]
            assert command(env, "backup", archive) == str(archive)
            assert live.get(route).is_success
            live.put("/api/memories", json={"project":"迁移", "key":"用户代号", "value":"备份后的值"}).raise_for_status()
            print("真实 L1 CPU 保存回答", repr(before.json()["content"]), "源网关在线完成备份并继续服务")
        restored = command(env, "restore", archive, "--into", root)
        env["QWEN_MANAGER_HOME"] = restored
        assert "已撤销" in command(env, "users")
        with gateway(env) as recovered:
            recovered.headers["Authorization"] = "Bearer " + old
            assert recovered.get(route).status_code == 401
            assert recovered.get(route+"/export?format=json").status_code == 401
            recovered.headers["Authorization"] = "Bearer " + command(env, "rotate", "验收")
            transcript = recovered.get(route+"/export?format=json")
            transcript.raise_for_status()
            assert transcript.content == original.content
            print("恢复后导出的真实 L1 会话与备份前逐字节相同，旧令牌无法下载")
            assert recovered.get("/api/status").json()["user_limit"] == 2
            assert [m["id"] for m in recovered.get("/v1/models").json()["data"]] == ["l1"]
            restored_note = recovered.get("/api/memories", params={"project":"迁移"}).json()[0]
            assert restored_note["value"] == "琥珀" and restored_note["revision"] == revision
            replay = recovered.post(route+"/turns", headers=key, json=prompt)
            assert replay.json() == before.json()
            assert len(recovered.get(route).json()["messages"]) == 2
            assert recovered.get("/api/status").json()["model"] is None
            later = recovered.post(route+"/turns", json={"content":"请再次输出我的代号。"})
            later.raise_for_status()
            assert "琥珀" in later.json()["content"]
            assert len(recovered.get(route).json()["messages"]) == 4
            print("恢复后旧令牌返回 401，新令牌拥有原权限，历史幂等重放未加载模型")
            print("恢复后 L1 CPU 续聊",repr(later.json()["content"]),"会话共两轮")
            condition = {"X-Memory-Revision":revision}
            change = {"project":"迁移", "key":"用户代号", "value":"海蓝"}
            updated = recovered.put("/api/memories", headers=condition, json=change)
            updated.raise_for_status()
            assert updated.json()["revision"] != revision
            assert recovered.put("/api/memories", headers=condition, json={**change, "value":"旧草稿"}).status_code == 412
            fresh = recovered.post("/api/sessions", json={"model":"l1", "project":"迁移"})
            fresh.raise_for_status()
            answer = recovered.post("/api/sessions/"+fresh.json()["id"]+"/turns", json=prompt)
            answer.raise_for_status()
            assert "海蓝" in answer.json()["content"]
            print("恢复保留内容版本，过期修改返回 412，新会话 L1 CPU 从更新后的项目记忆回答",repr(answer.json()["content"]))
        print("源网关和恢复网关均已退出，测试端口均已释放")


if __name__ == "__main__":
    main()
