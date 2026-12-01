import asyncio
import unittest

from local_qwen.config import get_tier
from local_qwen.scheduler import Capacity, Scheduler


class FakeBackend:
    url = "http://model.test/v1"
    headers = {"Authorization": "Bearer private"}
    alive = False

    def __init__(self):
        self.starts = []

    async def start(self, tier):
        self.starts.append(tier.name)
        await asyncio.sleep(.01)
        self.alive = True

    async def stop(self):
        self.alive = False


class SchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_model_coalesces_and_switch_waits_for_drain(self):
        backend = FakeBackend()
        scheduler = Scheduler(backend)
        tier = get_tier("l1")
        async with scheduler.lease("a", tier), scheduler.lease("b", tier):
            self.assertEqual(scheduler.active, 2)
            async def switch():
                async with scheduler.lease("b", get_tier("l2")):
                    self.assertEqual(scheduler.active, 1)
            waiting = asyncio.create_task(switch())
            await asyncio.sleep(.02)
            self.assertFalse(waiting.done())
            self.assertEqual(backend.starts, ["l1"])
        await waiting
        self.assertEqual(backend.starts, ["l1", "l2"])
        self.assertFalse(scheduler.counts)

    async def test_cancellation_and_quota_then_idle_release(self):
        backend = FakeBackend()
        scheduler = Scheduler(backend, idle=.02, per_user=1)
        async with scheduler.lease("a", get_tier("l1")):
            with self.assertRaises(Capacity):
                async with scheduler.lease("a", get_tier("l1")):
                    self.fail("over quota")
            async def blocked():
                async with scheduler.lease("b", get_tier("l2")):
                    self.fail("busy model switched")
            task = asyncio.create_task(blocked())
            await asyncio.sleep(.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(dict(scheduler.counts), {"a": 1})
        task = asyncio.create_task(scheduler.reap())
        await asyncio.sleep(.11)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(backend.alive)
        self.assertIsNone(scheduler.tier)
