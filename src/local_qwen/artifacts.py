from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

from .config import MODEL_REGISTRY

REQUIRED_CONFIGS = ("config.json", "tokenizer_config.json", "tokenizer.json")


def indexed_shards(index: dict) -> list[str]:
    weights = index["weight_map"]
    if not isinstance(weights, dict) or not all(
        isinstance(name, str) and name and "\0" not in name
        and not Path(name).is_absolute() and ".." not in Path(name).parts
        for name in weights.values()
    ):
        raise ValueError("weight_map 应包含有效的分片文件名")
    return sorted(set(weights.values()))


def verify_model_dir(model_dir: Path) -> list[str]:
    """Check the download marker and all checkpoint shards referenced by the index."""
    model_dir = Path(model_dir)
    errors: list[str] = []
    if not model_dir.is_dir():
        return [f"目录不存在：{model_dir}"]
    if not (model_dir / ".download_complete").is_file():
        errors.append("缺少 .download_complete 标记")
    index_path = model_dir / "model.safetensors.index.json"
    if not index_path.is_file():
        errors.append("缺少 model.safetensors.index.json")
        return errors
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
        shards = indexed_shards(index)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        errors.append(f"索引文件无效：{exc}")
        return errors
    if not shards:
        errors.append("权重索引没有分片记录")
    for shard in shards:
        candidate = model_dir / shard
        if not candidate.is_file() or candidate.stat().st_size == 0:
            errors.append(f"权重分片缺失或为空：{shard}")
    for required in REQUIRED_CONFIGS:
        path = model_dir / required
        if not path.is_file():
            errors.append(f"缺少文件：{required}")
        elif not path.stat().st_size:
            errors.append(f"配置文件为空：{required}")
    return errors


def _registry() -> list[dict[str, str]]:
    with MODEL_REGISTRY.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验本地模型权重和分片完整性")
    parser.add_argument("tiers", nargs="*", help="层级，如 l1 l2；省略时检查非 optional 模型")
    parser.add_argument("--deep", action="store_true", help="根据本地下载记录逐文件核验内容摘要")
    parser.add_argument("--json", action="store_true", help="输出深度核验的逐文件 JSON 报告")
    parser.add_argument("--progress", action="store_true", help="逐分片在标准错误显示进度（交互时自动显示）")
    parser.add_argument("--all", action="store_true", help="同时检查注册表中的可选模型")
    args = parser.parse_args(argv)
    if args.all and args.tiers:
        parser.error("--all 与指定层级不能同时使用")
    if (args.json or args.progress) and not args.deep:
        parser.error("--json 和 --progress 仅用于 --deep")
    rows = _registry()
    selected = {name.lower() for name in args.tiers}
    if selected:
        rows = [row for row in rows if row.get("tier", "").lower() in selected]
        found = {row.get("tier", "").lower() for row in rows}
        missing = selected - found
        if missing:
            parser.error(f"未知层级：{', '.join(sorted(missing))}")
    elif not args.all:
        rows = [row for row in rows if row.get("status", "").lower() != "optional"]
    if args.deep:
        from .artifact_audit import audit_model_dir

        reports = []
        for row in rows:
            tier = row["tier"].lower()
            def progress(done, total, name):
                print(f"{tier} [{done}/{total}] {name}", file=sys.stderr, flush=True)

            report = audit_model_dir(Path(row["local_path"]),
                                     on_shard=progress if args.progress or sys.stderr.isatty() else None)
            reports.append({"tier": tier, "model": row["model"], **report})
            output = sys.stderr if args.json else sys.stdout
            status = "OK" if report["verified"] else "FAIL"
            print(f"{status} {tier}: {report['indexed_shards']} 个索引分片，"
                  f"读取 {report['bytes_read']} 字节，{report['elapsed_seconds']:.2f} 秒",
                  file=output, flush=True)
            for error in report["errors"]:
                print(f"  {error}", file=output)
            for item in report["files"]:
                if item["status"] != "verified":
                    print(f"  {item['name']} {item['status']} {item.get('detail', '')}", file=output)
        if args.json:
            print(json.dumps({"schema_version": 1, "models": reports}, ensure_ascii=False, indent=2))
        return int(not reports or not all(report["verified"] for report in reports))
    failed = False
    for row in rows:
        tier = row.get("tier", "?").lower()
        errors = verify_model_dir(Path(row["local_path"]))
        if errors:
            failed = True
            print(f"FAIL {tier}: " + "；".join(errors))
        else:
            print(f"OK   {tier}: {row['local_path']}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
