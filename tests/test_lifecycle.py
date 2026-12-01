import asyncio
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from local_qwen.http_limits import RequestLimits


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_cancels_active_work(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def endpoint(scope, receive, send):
            self.assertEqual((await receive())["body"], b"hello")
            try:
                entered.set()
                await asyncio.sleep(5)
            finally:
                cancelled.set()
        events = asyncio.Queue()
        await events.put({"type":"http.request", "body":b"hello"})
        task = asyncio.create_task(RequestLimits(endpoint)({"type":"http","method":"POST"},events.get,None))
        await asyncio.wait_for(entered.wait(), 1)
        await events.put({"type":"http.disconnect"})
        await asyncio.wait_for(task, 1)
        self.assertTrue(cancelled.is_set())

    async def test_chunked_limit(self):
        async def endpoint(*args):
            self.fail("oversized data reached endpoint")
        events = asyncio.Queue()
        await events.put({"type":"http.request","body":b"123","more_body":True})
        await events.put({"type":"http.request","body":b"45"})
        sent = []
        async def send(message):
            sent.append(message)
        await RequestLimits(endpoint, 4)({"type":"http","method":"POST"}, events.get, send)
        self.assertEqual(sent[0]["status"],413)


class SupervisorTests(unittest.TestCase):
    def test_owner_pipe_closure_reaps_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            mark = Path(tmp) / "pid"
            child = "import os,time,sys; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
            with subprocess.Popen([sys.executable, "-m", "local_qwen.supervisor",
                                   sys.executable, "-c",child,str(mark)], stdin=subprocess.PIPE) as proc:
                try:
                    for _ in range(100):
                        if mark.exists() and mark.stat().st_size:
                            break
                        time.sleep(.02)
                    pid = int(mark.read_text())
                finally:
                    proc.stdin.close()
                proc.wait(timeout=20)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
