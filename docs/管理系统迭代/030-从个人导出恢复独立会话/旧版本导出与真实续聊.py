"""Move an actual v1.5 conversation between two isolated workspaces and resume on real CPU weights."""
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
        old = root/"old"
        subprocess.run(["git", "clone", "--quiet", "--no-hardlinks", "--branch", "manager-v1.5.0",
                        "-c", "advice.detachedHead=false", REPO_ROOT, old], check=True)
        env = {**os.environ, **cpu["cpu_environment"](root), "HF_HUB_OFFLINE":"1",
               "QWEN_MANAGER_HOME":str(root/"state")}
        archive = root/"旧会话.json"

        def remote(api, token, *args, client=REPO_ROOT, ok=True):
            result = subprocess.run([client/"scripts/qwen-remote", "--url", str(api.base_url), "--json", *args],
                                    env={**env, "QWEN_MANAGER_TOKEN":token}, text=True, capture_output=True, timeout=260)
            if ok:
                assert result.returncode == 0, result.stderr
                return json.loads(result.stdout) if result.stdout.strip() else None
            assert result.returncode != 0 and not result.stdout
            return result.stderr

        a = admin["command"](env, "issue", "甲")
        b = admin["command"](env, "issue", "乙")
        admin["command"](env, "access", "乙", "--models", "l2")
        with admin["gateway"](env, manager=old/"scripts/qwen-manager") as api:
            api.headers["Authorization"] = "Bearer "+a
            route = api.post("/api/sessions", json={"model":"l1", "project":"交接"}).json()["id"]
            api.put("/api/memories", json={"key":"甲的私有记忆","value":"独立标记","project":"交接"}).raise_for_status()
            reply = remote(api, a, "chat", "--session", route, "--prompt", "本次交接代号为青竹。只回复收到。", client=old)
            remote(api, a, "export", route, "--output", archive, client=old)
            before = json.loads(archive.read_bytes())
            assert len(before["messages"]) == 2 and before["messages"][-1]["content"] == reply["content"]
            assert "独立标记" not in archive.read_text()
            assert "405" in remote(api, a, "import", archive, ok=False)
            idle(api)
            print("v1.5.0 网关与配套 CLI 在 CPU 使用本地 4B 权重产生并导出问答，回答",repr(reply["content"]))
        flags = ("import", archive, "--model", "l2", "--request-key", "restore-handoff")
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer "+b
            assert "403" in remote(api, b, "import", archive, ok=False)
            fork = remote(api, b, *flags)["id"]
            restored = remote(api, b, "export", fork)
            assert fork != route and restored["session"] == {**before["session"], "id":fork, "tier":"l2"}
            for source, row in zip(before["messages"], restored["messages"], strict=True):
                expected = {**source, "id":row["id"]}
                if row["role"] == "assistant":
                    expected["origin_tier"] = "l1"
                assert row == expected, (row,expected)
            assert api.get("/api/sessions/"+route).status_code == 404
            assert not api.get("/api/memories?project=交接").json()
            api.headers["Authorization"] = "Bearer "+a
            assert api.get("/api/sessions/"+fork).status_code == 404
            assert remote(api, a, "export", route) == before
            assert api.get("/api/status").json()["model"] is None
            admin["command"](env, "backup", root/"state.zip")
            print("乙只有 l2 权限。原模型恢复返回 403；改用 l2 保留原文、时间及回答来源。双方均无法读取对方会话。")
        env["QWEN_MANAGER_HOME"] = admin["command"](env, "restore", root/"state.zip", "--into", root)
        b = admin["command"](env, "rotate", "乙")
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer "+b
            assert remote(api, b, *flags)["id"] == fork
            assert remote(api, b, "export", fork) == restored
            assert api.get("/api/status").json()["model"] is None
            reply = remote(api, b, "chat", "--session", fork, "--prompt", "交接代号是什么？只输出两个汉字。")
            assert reply["content"].strip().rstrip("。") == "青竹", reply
            idle(api)
            print("管理员备份异位恢复并轮换凭证，同键仍指向原副本。真实 9B 离线续聊回答",repr(reply["content"]),"，随后自动卸载。")


if __name__ == "__main__":
    main()
