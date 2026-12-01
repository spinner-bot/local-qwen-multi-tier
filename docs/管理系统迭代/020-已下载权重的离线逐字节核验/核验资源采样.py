"""Sample a running Linux offline audit, including its earlier memory high-water mark."""
import argparse
import csv
import os
import select
import sys
from datetime import datetime, timezone
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("pid", type=int)
    parser.add_argument("--interval", type=int, default=30)
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("采样秒数必须为正数")
    proc = Path("/proc") / str(args.pid)
    # The pidfd identifies the original process even if its numeric PID is reused.
    fd = os.pidfd_open(args.pid)
    try:
        cmd = (proc / "cmdline").read_bytes().split(b"\0")
        if b"local_qwen.artifacts" not in cmd or b"--deep" not in cmd:
            parser.error("目标进程不是本项目深度核验命令")
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        tick = os.sysconf("SC_CLK_TCK")
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(["utc", "elapsed_s", "process_cpu_s", "rss_kib", "peak_rss_kib",
                         "logical_read_bytes", "storage_read_bytes", "system_load_1m"])
        while not poller.poll(0):
            try:
                stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
                status = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines())
                io = dict(line.split(": ") for line in (proc / "io").read_text().splitlines())
                uptime = float(Path("/proc/uptime").read_text().split()[0])
                row = [datetime.now(timezone.utc).isoformat(), round(uptime - int(stat[19]) / tick, 2),
                       round((int(stat[11]) + int(stat[12])) / tick, 2),
                       int(status["VmRSS"].split()[0]), int(status["VmHWM"].split()[0]),
                       int(io["rchar"]), int(io["read_bytes"]), os.getloadavg()[0]]
            except (FileNotFoundError, ProcessLookupError, KeyError):
                if poller.poll(200):
                    break
                raise
            writer.writerow(row)
            sys.stdout.flush()
            if poller.poll(args.interval * 1000):
                break
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
