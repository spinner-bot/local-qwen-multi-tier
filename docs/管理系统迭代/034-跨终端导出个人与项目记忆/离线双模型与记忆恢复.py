"""Download before and after a side-by-side restore, then verify real inference uses the saved scopes."""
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
    admin = runpy.run_path(str(rounds / "010-工作区备份与恢复/在线恢复验收.py"))
    cpu = runpy.run_path(str(rounds / "002-统一推理入口与按需调度/实机验收.py"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = {**os.environ, **cpu["cpu_environment"](root), "QWEN_MANAGER_HOME": str(root / "state"),
               "LLM_RUN_DIR": str(root / "run"), "HF_HUB_OFFLINE": "1"}
        def manage(*args):
            return admin["command"](env, *args)
        master = manage("issue", "本人")
        device = manage("device", "issue", "本人", "平板")
        outsider = manage("issue", "他人")

        def remote(api, token):
            return subprocess.check_output([REPO_ROOT / "scripts/qwen-remote", "--url", str(api.base_url),
                                            "export-memories"], env={**env, "QWEN_MANAGER_TOKEN": token})

        def ask(api, model, project, expected):
            session = api.post("/api/sessions", json={"project": project, "model": model})
            session.raise_for_status()
            answer = api.post("/api/sessions/" + session.json()["id"] + "/turns",
                              json={"content": "我的代号是什么？只输出代号。", "max_tokens": 12})
            answer.raise_for_status()
            text = answer.json()["content"].strip()
            assert text.rstrip("。") == expected, (model, text)
            return text

        route = "/api/memories/export"
        archive = root / "account-backup.zip"
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer " + master
            for project, value in (("", "琥珀"), ("迁移项目", "青竹")):
                api.put("/api/memories", json={"project": project, "key": "我的代号", "value": value}).raise_for_status()
            assert api.get("/api/projects").json() == []
            original = remote(api, device)
            assert json.loads(original)["memories"] == [
                {"project": "", "key": "我的代号", "value": "琥珀"},
                {"project": "迁移项目", "key": "我的代号", "value": "青竹"}]
            assert api.get(route).content == original and api.get("/api/status").json()["model"] is None
            assert json.loads(remote(api, outsider))["memories"] == []
            print("没有创建任何会话时，设备终端和网关导出了两种范围的显式记忆。")
            print("4B 在无项目会话引用个人代号，生成", repr(ask(api, "l1", "", "琥珀")))
            assert remote(api, device) == original
            manage("backup", archive)
        env["QWEN_MANAGER_HOME"] = manage("restore", archive, "--into", root)
        with admin["gateway"](env) as api:
            for token in (master, device, outsider):
                assert api.get(route, headers={"Authorization": "Bearer " + token}).status_code == 401
            api.headers["Authorization"] = "Bearer " + manage("rotate", "本人")
            new_device = manage("device", "rotate", "本人", "平板")
            assert api.get(route).content == original and remote(api, new_device) == original
            assert api.get("/api/status").json()["model"] is None
            answer = ask(api, "l2", "迁移项目", "青竹")
            assert remote(api, new_device) == original
            print("异位恢复后三个旧令牌均返回 401。新签发的主令牌和设备令牌得到相同文件。")
            print("9B 在恢复后的项目会话引用同名项目代号，生成", repr(answer))
            print("推理及恢复前后导出均为", len(original), "字节，SHA-256", hashlib.sha256(original).hexdigest())


if __name__ == "__main__":
    main()
