"""Prepare one model directory, publishing readiness only after verifying the downloaded bytes."""
import argparse
import fcntl
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .artifact_audit import INDEX, audit_model_dir
from .artifacts import verify_model_dir


def verified(directory):
    report = audit_model_dir(directory, require_marker=False)
    for error in report["errors"]:
        print(error, flush=True)
    for item in report["files"]:
        if item["status"] != "verified":
            print(item["name"], item["status"], item.get("detail", ""), flush=True)
    return report["verified"]


def prepare(args, directory_fd):
    directory = args.directory
    marker = directory / ".download_complete"
    if marker.is_file() and not args.deep:
        if not verify_model_dir(directory) and (directory / "tokenizer.json").is_file():
            print(f"{args.tier} 本地就绪（快速检查）", flush=True)
            return True

    # An interrupted preparation can leave a complete snapshot without its marker.
    metadata = directory / ".cache" / "huggingface" / "download" / (INDEX + ".metadata")
    if metadata.is_file() and verified(directory):
        if not marker.is_file():
            marker.touch(exist_ok=False)
        print(f"{args.tier} 已离线核对摘要，本地就绪", flush=True)
        return True

    marker.unlink(missing_ok=True)
    free_gib = shutil.disk_usage(directory).free // 2**30
    if free_gib < args.size_gib*2:
        print(f"{args.tier} 所在卷剩余 {free_gib} GiB，准备下载需要 {args.size_gib*2} GiB", flush=True)
        return False
    print(f"{args.tier} 开始或继续下载 {args.repo} 到 {directory}", flush=True)
    command = [args.hub, "download", args.repo, "--local-dir", str(directory), "--max-workers", "4"]
    if subprocess.run(command, pass_fds=(directory_fd,)).returncode:
        print(f"{args.tier} 下载失败，已有分片保留，可重跑续传", flush=True)
        return False
    if not verified(directory):
        print(f"{args.tier} 下载后的内容未通过摘要核验，尚未就绪", flush=True)
        return False
    marker.touch(exist_ok=False)
    print(f"{args.tier} 下载内容已核对，本地就绪", flush=True)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tier")
    parser.add_argument("repo")
    parser.add_argument("directory", type=Path)
    parser.add_argument("size_gib", type=int)
    parser.add_argument("hub")
    parser.add_argument("--deep", action="store_true")
    args = parser.parse_args(argv)
    try:
        args.directory.mkdir(parents=True, exist_ok=True)
        directory_fd = os.open(args.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
            return 0 if prepare(args, directory_fd) else 1
        finally:
            os.close(directory_fd)
    except OSError as exc:
        print(f"{args.tier} 准备失败：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
