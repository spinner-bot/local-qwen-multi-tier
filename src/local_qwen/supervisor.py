"""Keep a model process group alive while the manager owns its input pipe."""
import os
import select
import signal
import subprocess
import sys
import time


def main():
    child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        while child.poll() is None:
            ready, _, _ = select.select([sys.stdin.buffer], [], [], 0.25)
            if ready and not os.read(sys.stdin.fileno(), 1):
                break
    finally:
        try:
            os.killpg(child.pid, signal.SIGTERM)
            for _ in range(60):
                child.poll()
                try:
                    os.killpg(child.pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.25)
            else:
                os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
    return child.returncode


if __name__ == "__main__":
    sys.exit(main())
