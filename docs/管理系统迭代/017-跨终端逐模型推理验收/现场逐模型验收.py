"""Run the standalone checker against a temporary production gateway over a loopback connection."""
import argparse
import json
import os
import runpy
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from local_qwen.config import REPO_ROOT, load_tiers


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("backend", choices=("gpu", "cpu"))
    parser.add_argument("tiers", nargs="*")
    args = parser.parse_args()
    rounds = Path(__file__).resolve().parents[1]
    admin = runpy.run_path(str(rounds / "010-工作区备份与恢复/在线恢复验收.py"))
    registry = load_tiers()
    cpu = args.backend == "cpu"
    available = [name for name, tier in registry.items() if not cpu or tier.format == "bf16"]
    tiers = args.tiers or available
    if not set(tiers) <= set(available) or len(tiers) != len(set(tiers)):
        parser.error("请使用该后端支持的层级，每个层级指定一次")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = {**os.environ, "QWEN_MANAGER_HOME": str(root / "state")}
        if cpu:
            adapter = runpy.run_path(str(rounds / "002-统一推理入口与按需调度/实机验收.py"))
            env.update(adapter["cpu_environment"](root))
            env["LLM_GPU_POOL"] = "0,1"  # Simulated selector only. The adapter disables CUDA.
        token = admin["command"](env, "issue", "验收")
        admin["command"](env, "access", "验收", "--models", ",".join(tiers))
        with admin["gateway"](env) as api:
            api.headers["Authorization"] = "Bearer " + token
            cli = [REPO_ROOT/"scripts/qwen-remote", "--url", str(api.base_url), "--json", "check", "--all"]
            result = subprocess.run(cli, env={**env, "QWEN_MANAGER_TOKEN":token}, stdout=subprocess.PIPE, text=True)
            report = json.loads(result.stdout)
            report["backend"] = "transformers_cpu" if cpu else "vllm_gpu"
            print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
            rows = report["results"]
            assert [row["id"] for row in rows] == [name for name in registry if name in tiers]
            ids = []
            for row in rows:
                assert row["weights"] == "ready"
                if row["status"] == "passed":
                    arithmetic, stream = row["checks"]
                    assert arithmetic["answer"].strip() == "2" and stream["answer"].strip() == "琥珀"
                    assert 0 <= stream["first_content_ms"] <= stream["elapsed_ms"]
                    ids.extend([arithmetic["request_id"], stream["request_id"]])
            assert len(ids) == len(set(ids))
            assert api.get("/api/sessions").json() == []
            assert api.get("/api/memories").json() == []
            for _ in range(300):
                state = api.get("/api/status").json()
                if state["model"] is None and not state["active"] and not state["waiting"]:
                    break
                time.sleep(.1)
            else:
                raise RuntimeError("验收网关未回到待机")
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())
