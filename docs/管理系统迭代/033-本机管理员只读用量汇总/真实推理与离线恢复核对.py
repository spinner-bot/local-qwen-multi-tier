"""Compare local administrator totals to tokenizer sequences and two personal clients."""
import json
import os
import runpy
import subprocess
import tempfile
from pathlib import Path

from local_qwen.config import REPO_ROOT


def main():
    directory = Path(__file__).resolve().parents[1]
    admin = runpy.run_path(str(directory / "010-工作区备份与恢复/在线恢复验收.py"))
    cpu = runpy.run_path(str(directory / "002-统一推理入口与按需调度/实机验收.py"))
    wait_idle = runpy.run_path(str(directory / "021-保留历史的跨模型分支续聊/真实模型续聊与恢复.py"))["while_idle"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        trace = root / "trace.jsonl"
        env = {**os.environ, **cpu["cpu_environment"](root), "QWEN_MANAGER_HOME": str(root / "state"),
               "QWEN_TEST_CPU_TOKEN_TRACE": str(trace), "HF_HUB_OFFLINE": "1", "LLM_RUN_DIR": str(root / "run")}
        env.pop("QWEN_MANAGER_TOKEN", None)

        def manage(*args):
            return admin["command"](env, *args)

        def report(*args):
            return json.loads(manage("usage", "--json", *args))

        master = manage("issue", "工作台")
        device = manage("device", "issue", "工作台", "平板")
        native = manage("issue", "程序")
        manage("issue", "备用")
        assert report()["coverage"]["no_workspace"] == 3
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer " + device
            route = "/api/sessions/" + api.post("/api/sessions", json={"model": "l1"}).json()["id"] + "/turns"
            body = {"content": "请只回答一个字，好。", "max_tokens": 8}
            key = {"Idempotency-Key": "admin-usage-1"}
            answer = api.post(route, json=body, headers=key)
            answer.raise_for_status()
            api.headers["Authorization"] = "Bearer " + master
            assert api.post(route, json=body, headers=key).json() == answer.json()
            wait_idle(api)
            api.headers["Authorization"] = "Bearer " + native
            body = {"model": "l2", "messages": [{"role": "user", "content": "请回复收到。"}],
                    "max_tokens": 8, "stream": True}
            for counts in (True, False):
                options = {"stream_options": {"include_usage": True}} if counts else {}
                stream = api.post("/v1/chat/completions", json={**body, **options})
                stream.raise_for_status()
                assert "[DONE]" in stream.text and ('"usage"' in stream.text) == counts
            wait_idle(api)
            observed = report()
            through = observed["through_date"]
            expected = []
            for name, token in (("工作台", device), ("程序", native)):
                command = [REPO_ROOT / "scripts/qwen-remote", "--url", str(api.base_url),
                           "--json", "usage", "--through", through]
                personal = json.loads(subprocess.check_output(command, text=True, env={**env, "QWEN_MANAGER_TOKEN": token}))
                scoped = report("--user", name, "--through", through)
                assert scoped["totals"] == personal["totals"] and scoped["by_model"] == personal["by_model"]
                expected.extend(personal["by_model"])
            assert observed["by_model"] == expected
            rows = [json.loads(line) for line in trace.read_text().splitlines()]
            assert [row["model"] for row in rows] == ["l1", "l2", "l2"]
            for item, row in zip(expected, rows[:2], strict=True):
                assert item["prompt_tokens"] == len(row["input_ids"]) and item["completion_tokens"] == len(row["output_ids"])
            assert observed["totals"]["requests"] == 3 and observed["totals"]["reported_requests"] == 2
            assert api.get("/api/status").json()["model"] is None
            print("4B 工作区一次提交和跨设备重放，9B 原生 SSE 两次（一次请求回执）。")
            print("逐项核对两份个人报告及模型实际 token 序列：", observed["by_model"])
            print("站点汇总：", observed["totals"], "查询后模型仍待机。")
            manage("revoke", "程序")
            archive = root / "accounts.zip"
            manage("backup", archive)
        before = report("--through", through)
        assert {r["name"]: r["enabled"] for r in before["accounts"]} == {"工作台": True, "程序": False, "备用": True}
        env["QWEN_MANAGER_HOME"] = manage("restore", archive, "--into", root)
        restored = report("--through", through)
        assert all(not item["enabled"] for item in restored["accounts"])
        assert restored == {**before, "accounts": [{**row, "enabled": False} for row in before["accounts"]]}
        print("网关退出后离线读取，恢复后的三账号全部未换发令牌；覆盖状态、模型明细、账号小计、全站数字逐项通过。")


if __name__ == "__main__":
    main()
