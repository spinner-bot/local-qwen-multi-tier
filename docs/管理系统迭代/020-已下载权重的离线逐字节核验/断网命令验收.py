"""Exercise the actual shell entry point with a disposable model inside a new net namespace."""
import csv
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def main():
    repo = Path(__file__).resolve().parents[3]
    interfaces = json.loads(subprocess.check_output(["ip", "-j", "link", "show"]))
    if [(link["ifname"], link["operstate"]) for link in interfaces] != [("lo", "DOWN")]:
        raise SystemExit("请用 unshare -n -- python3 <本文件> 在仅有未启用 lo 的网络空间中运行")
    print("network interfaces: lo (down); GPU visibility disabled")
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        for name in ("scripts/verify-models", "config/tiers.env", "src/local_qwen/artifacts.py",
                     "src/local_qwen/artifact_audit.py", "src/local_qwen/config.py", "src/local_qwen/__init__.py"):
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(repo / name, dest)
        weights = stage / "weights"
        cache = weights / ".cache/huggingface/download"
        cache.mkdir(parents=True)
        (weights / ".download_complete").touch()
        with (stage / "models.tsv").open("w") as handle:
            writer = csv.writer(handle, delimiter="\t")
            writer.writerow(["tier", "model", "local_path", "status"])
            writer.writerow(["L1", "fixture", str(weights), "planned"])
        shard = "weights.safetensors"
        index = json.dumps({"weight_map": {"a": shard, "b": shard}}).encode()
        contents = {"model.safetensors.index.json": index, "config.json": b"{}",
                    "tokenizer_config.json": b"{}", "tokenizer.json": b"{}",
                    shard: bytes(range(256)) * (36 * 1024)}
        for name, data in contents.items():
            path = weights / name
            path.write_bytes(data)
            cmd = ["sha256sum", "--"] if name == shard else ["git", "hash-object", "--no-filters", "--"]
            digest = subprocess.check_output([*cmd, path], text=True).split()[0]
            (cache / (name + ".metadata")).write_text("7" * 40 + "\n" + digest + "\n1.0\n")

        def run(flags, code, expected_status=None):
            result = subprocess.run([stage / "scripts/verify-models", *flags], cwd=stage,
                                    env={**os.environ, "HF_HUB_OFFLINE": "1", "CUDA_VISIBLE_DEVICES": ""},
                                    text=True, capture_output=True, timeout=30)
            if result.returncode != code:
                raise RuntimeError((flags, result.returncode, result.stderr))
            if expected_status is not None:
                model, = json.loads(result.stdout)["models"]
                item, = [f for f in model["files"] if f["name"] == shard]
                if "l1 [1/1] " + shard not in result.stderr:
                    raise RuntimeError("缺少逐分片的标准错误进度")
                if item["status"] != expected_status or model["verified"] != (code == 0):
                    raise RuntimeError((item, model["verified"]))
            print("verify-models", *flags, "exit", code, *([expected_status] if expected_status else []))

        deep = ["--deep", "--all", "--json", "--progress"]
        run(deep, 0, "verified")
        with (weights / shard).open("r+b") as handle:
            handle.seek(len(contents[shard]) // 2)
            handle.write(b"!")
        run(["--all"], 0)
        run(deep, 1, "mismatch")
        (weights / shard).write_bytes(contents[shard][:-1])
        run(deep, 1, "mismatch")
        (weights / shard).write_bytes(contents[shard])
        baseline = cache / (shard + ".metadata")
        backup = baseline.read_bytes()
        baseline.unlink()
        run(deep, 1, "unverified")
        baseline.write_bytes(backup)
        run(deep, 0, "verified")
        run(["--deep", "--all", "l1"], 2)
        print("PASS")


if __name__ == "__main__":
    main()
