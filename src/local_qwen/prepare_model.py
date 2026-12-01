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


def inspect_snapshot(directory):
    report = audit_model_dir(directory, require_marker=False)
    for error in report["errors"]:
        print(error, flush=True)
    for item in report["files"]:
        if item["status"] != "verified":
            print(" ".join(filter(None, (item["name"], item["status"], item.get("detail")))), flush=True)
    print(f"摘要核验读取 {report['bytes_read']} 字节，索引分片 {report['indexed_shards']} 个", flush=True)
    return report


def prepare(args, directory_fd):
    directory = args.directory
    marker = directory / ".download_complete"
    if marker.is_file() and not args.deep:
        if not verify_model_dir(directory) and (directory / "tokenizer.json").is_file():
            print(f"{args.tier} 本地就绪（快速检查）", flush=True)
            return True

    # An interrupted preparation can leave a complete snapshot without its marker.
    metadata = directory / ".cache" / "huggingface" / "download" / (INDEX + ".metadata")
    snapshot_options = ["--exclude", ".download_complete"]
    if metadata.is_file():
        local = inspect_snapshot(directory)
        if local["verified"]:
            if not marker.is_file():
                marker.touch(exist_ok=False)
            print(f"{args.tier} 已离线核对摘要，本地就绪", flush=True)
            return True
        if any(item["status"] == "changed" for item in local["files"]):
            print(f"{args.tier} 核验期间文件被修改，请稍后重试", flush=True)
            return False
        if local["revision"]:
            snapshot_options.extend(["--revision", local["revision"]])

    marker.unlink(missing_ok=True)
    free_gib = shutil.disk_usage(directory).free // 2**30
    if free_gib < args.size_gib*2:
        print(f"{args.tier} 所在卷剩余 {free_gib} GiB，准备下载需要 {args.size_gib*2} GiB", flush=True)
        return False
    print(f"{args.tier} 开始或继续下载 {args.repo} 到 {directory}", flush=True)
    command = [args.hub, "download", "--local-dir", str(directory), "--max-workers", "4"]
    def download(options, files=()):
        # Keep the directory lock alive in the child even if the supervisor exits.
        return subprocess.run([*command, *options, "--", args.repo, *files],
                              pass_fds=(directory_fd,)).returncode == 0

    if not download(snapshot_options):
        print(f"{args.tier} 下载失败，已有分片保留，可重跑续传", flush=True)
        return False
    report = inspect_snapshot(directory)
    attempted = set()
    # A hub cache hit may reuse a locally damaged file. Recover the index first
    # so that subsequent file selections always come from its verified contents.
    while not report["verified"] and report["revision"]:
        if any(item["status"] == "changed" for item in report["files"]):
            break
        broken = {item["name"] for item in report["files"] if item["status"] == "mismatch"}
        if INDEX in broken:
            broken = {INDEX}
        if not broken or broken & attempted:
            break
        attempted.update(broken)
        print(f"{args.tier} 在同一版本重取摘要不符的文件：{', '.join(sorted(broken))}", flush=True)
        if not download(["--revision", report["revision"], "--force-download"], sorted(broken)):
            return False
        report = inspect_snapshot(directory)
    if not report["verified"]:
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
