"""Compare the saved all-tier audit with registry, index, metadata and independent binaries."""
import argparse
import csv
import json
import subprocess
from pathlib import Path


def verify(condition, message):
    if not condition:
        raise ValueError(message)


def main():
    parser = argparse.ArgumentParser(description="使用 git hash-object 与 sha256sum 抽核六层报告")
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[3]
    report = json.loads(args.report.read_text())
    verify(report["schema_version"] == 1, "未知报告版本")
    with (repo / "models.tsv").open() as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    models = report["models"]
    verify([r["tier"].lower() for r in rows] == [m["tier"] for m in models], "模型集合不同")
    total_bytes = total_shards = total_files = 0
    for row, model in zip(rows, models):
        root = Path(row["local_path"])
        tier = row["tier"]
        verify(model["verified"] and not model["errors"], f"{tier} 核验未通过")
        index = "model.safetensors.index.json"
        shards = set(json.loads((root / index).read_text())["weight_map"].values())
        files = {item["name"]: item for item in model["files"]}
        verify(len(files) == len(model["files"]), f"{tier} 文件重复")
        verify(shards <= files.keys() and model["indexed_shards"] == len(shards), f"{tier} 缺分片")
        size = 0
        for name, item in files.items():
            size += (root / name).stat().st_size
            metadata = root / ".cache/huggingface/download" / (name + ".metadata")
            revision, digest = metadata.read_text().splitlines()[:2]
            verify(item["status"] == "verified" and item["actual"] == item["expected"] == digest
                   and item["revision"] == model["revision"] == revision
                   and item["bytes_read"] == (root / name).stat().st_size, f"{tier} {name}")
        verify(size == model["bytes_read"], f"{tier} 字节统计不同")
        sample = min(shards, key=lambda name: ((root / name).stat().st_size, name))
        # Choose a shard, the exact routing index and a Git-tracked runtime config.
        for name in (sample, index, "config.json"):
            item = files[name]
            command = (["git", "hash-object", "--no-filters", "--"] if
                       item["algorithm"] == "git-blob-sha1" else ["sha256sum", "--"])
            digest = subprocess.check_output([*command, str(root / name)], text=True).split()[0]
            verify(digest == item["actual"], f"{tier} 独立程序摘要不符：{name}")
            print(f"{tier} {command[0]} {name} {digest}", flush=True)
        print(f"{tier} OK: {len(shards)} shards, {len(files)} files, {size} bytes", flush=True)
        total_bytes += size
        total_files += len(files)
        total_shards += len(shards)
    print(f"TOTAL: {len(models)} models, {total_shards} shards, {total_files} files, {total_bytes} bytes")


if __name__ == "__main__":
    main()
