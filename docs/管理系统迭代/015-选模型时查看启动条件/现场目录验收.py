"""Read the production gateway on the shared host and compare the standalone CLI to its API."""
import json
import os
import runpy
import subprocess
import tempfile
from pathlib import Path

from local_qwen.config import REPO_ROOT, load_tiers


def main():
    helper = Path(__file__).resolve().parents[1] / "010-工作区备份与恢复/在线恢复验收.py"
    admin = runpy.run_path(str(helper))
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "QWEN_MANAGER_HOME": tmp}
        token = admin["command"](env, "issue", "目录验收")
        with admin["gateway"](env) as api:
            assert api.get("/api/models").status_code == 401
            api.headers["Authorization"] = "Bearer " + token
            assert api.get("/api/status").json()["model"] is None
            response = api.get("/api/models")
            response.raise_for_status()
            data = response.json()
            tiers = load_tiers()
            assert list(tiers) == [row["id"] for row in data["data"]]
            for row in data["data"]:
                tier = tiers[row["id"]]
                assert row["checkpoint"] == tier.local_path.name and row["required_gpus"] == tier.tp
                assert row["weights"] == "ready" and row["runtime"] == "standby"
            cli = [REPO_ROOT / "scripts/qwen-remote", "--url", str(api.base_url), "--json", "models", "--details"]
            remote = json.loads(subprocess.check_output(cli, env={**env, "QWEN_MANAGER_TOKEN": token}, text=True))
            if remote["sampled_at"] == data["sampled_at"]:
                assert remote == data
            assert [r["id"] for r in remote["data"]] == list(tiers)
            status = api.get("/api/status").json()
            assert status["model"] is None and status["active"] == status["waiting"] == 0
            assert not list(Path(tmp).glob("*.log"))
            assert not (Path(tmp) / "gpu-leases").exists()
        # The gateway fixture also checks that both ports have been released.
        print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
