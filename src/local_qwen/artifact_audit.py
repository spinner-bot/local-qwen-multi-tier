"""Offline content verification against the local downloader's per-file baselines."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from datetime import datetime, timezone
from pathlib import Path

from .artifacts import REQUIRED_CONFIGS, indexed_shards

INDEX = "model.safetensors.index.json"
REQUIRED = REQUIRED_CONFIGS
OPTIONAL = (
    "generation_config.json", "configuration.json", "preprocessor_config.json",
    "video_preprocessor_config.json", "merges.txt", "vocab.json", "chat_template.jinja",
)
CHUNK = 4 * 1024 * 1024


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _open_regular(path):
    # O_NONBLOCK also lets a misplaced FIFO be diagnosed without waiting for a writer.
    handle = os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb")
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        handle.close()
        raise ValueError("需要普通文件")
    return handle


def _baseline(path, stamps):
    with _open_regular(path) as handle:
        info = os.fstat(handle.fileno())
        stamps[path] = _stamp(info)
        if info.st_size > 4096:
            raise ValueError("下载记录无效")
        lines = handle.read(4097).decode("utf-8").splitlines()
    if len(lines) < 2 or not re.fullmatch("[0-9a-f]{40}", lines[0]):
        raise ValueError("下载记录缺少有效的版本")
    if not re.fullmatch("[0-9a-f]{40}([0-9a-f]{24})?", lines[1]):
        raise ValueError("下载记录中的摘要格式未知")
    return lines[0], lines[1]


def _inspect(root, cache, name, revision, stamps):
    result = {"name": name, "bytes_read": 0}
    payload = bytearray()
    path = root / name
    metadata = cache / (name + ".metadata")
    try:
        file_revision, expected = _baseline(metadata, stamps)
    except (OSError, ValueError) as exc:
        result.update(status="unverified", detail=f"无法使用下载记录：{exc}")
        return result, payload
    result.update(revision=file_revision, expected=expected,
                  algorithm="sha256" if len(expected) == 64 else "git-blob-sha1")
    if revision and file_revision != revision:
        result.update(status="unverified", detail="文件与权重索引的下载版本不同")
        return result, payload
    try:
        with _open_regular(path) as handle:
            info = os.fstat(handle.fileno())
            stamps[path] = _stamp(info)
            digest = hashlib.sha256() if len(expected) == 64 else hashlib.sha1()
            if len(expected) == 40:
                digest.update(f"blob {info.st_size}\0".encode("ascii"))
            while chunk := handle.read(CHUNK):
                digest.update(chunk)
                result["bytes_read"] += len(chunk)
                if name == INDEX:
                    payload.extend(chunk)
        actual = digest.hexdigest()
        result.update(actual=actual, status="verified" if actual == expected else "mismatch")
    except FileNotFoundError:
        result.update(status="missing", detail="缺少文件")
    except (OSError, ValueError) as exc:
        result.update(status="unverified", detail=f"读取失败：{exc}")
    return result, payload


def audit_model_dir(root: Path, *, on_shard=None, require_marker=True) -> dict:
    root = Path(root)
    start = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat()
    cache = root / ".cache" / "huggingface" / "download"
    errors = []
    tracked = []
    files = []
    marker = root / ".download_complete"
    marker_stamp = None
    if require_marker:
        try:
            marker_info = marker.stat()
            if not stat.S_ISREG(marker_info.st_mode):
                raise ValueError("下载完成标记无效")
            marker_stamp = _stamp(marker_info)
        except (OSError, ValueError):
            errors.append("缺少有效的 .download_complete 标记")

    def check(name, revision):
        stamps = {}
        item, contents = _inspect(root, cache, name, revision, stamps)
        files.append(item)
        tracked.append((item, stamps))
        return item, contents

    index, contents = check(INDEX, None)
    shards = []
    if index["status"] == "verified":
        try:
            shards = indexed_shards(json.loads(contents))
            if not shards:
                raise ValueError("没有分片记录")
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(f"权重索引无效：{exc}")
    else:
        errors.append("权重索引未通过摘要核验，无法确定分片集合")
    optional = [name for name in OPTIONAL if (root / name).exists()
                or (cache / (name + ".metadata")).exists()]
    shard_names = set(shards)
    checked_shards = 0
    for name in dict.fromkeys([*REQUIRED, *optional, *shards]):
        if name != INDEX:
            item, _ = check(name, index.get("revision"))
            if item["status"] == "verified" and not item["bytes_read"]:
                if name in shard_names:
                    item.update(status="invalid", detail="索引引用的分片为空")
                elif name in REQUIRED:
                    item.update(status="invalid", detail="必需配置文件为空")
            if name in shard_names and on_shard is not None:
                checked_shards += 1
                on_shard(checked_shards, len(shards), name)

    # Check earlier shards and baselines again after reading the final shard.
    for item, stamps in tracked:
        for path, stamp in stamps.items():
            try:
                if _stamp(path.stat()) == stamp:
                    continue
            except OSError:
                pass
            item.update(status="changed", detail="核验期间文件或下载记录发生变化")
            break
    if marker_stamp is not None:
        try:
            if _stamp(marker.stat()) != marker_stamp:
                errors.append("核验期间下载完成标记发生变化")
        except OSError:
            errors.append("核验期间下载完成标记发生变化")
    return {
        "started_at": started_at,
        "elapsed_seconds": round(time.monotonic() - start, 4),
        "verified": not errors and all(item["status"] == "verified" for item in files),
        "revision": index.get("revision"), "indexed_shards": len(shards),
        "bytes_read": sum(item["bytes_read"] for item in files),
        "files": files, "errors": errors,
    }
