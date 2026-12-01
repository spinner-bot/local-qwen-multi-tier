import asyncio
from collections import Counter
from contextlib import asynccontextmanager

from .backend import Unavailable


class Capacity(RuntimeError):
    pass


class Scheduler:
    """One warm tier per gateway, with FIFO admission during tier changes."""
    def __init__(self, backend, idle=60, per_user=4, total=32):
        self.backend = backend
        self.idle = idle
        self.per_user = per_user
        self.total = total
        self.counts = Counter()
        self.active = 0
        self.tier = None
        self.loading = None
        self.admission = asyncio.Lock()
        self.drained = asyncio.Event()
        self.drained.set()
        self.last_use = 0.0

    def status(self):
        return {"model": self.tier, "loading": self.loading, "active": self.active,
                "waiting": sum(self.counts.values()) - self.active,
                "idle_seconds": self.idle}

    @asynccontextmanager
    async def lease(self, user, tier, *, limit=None):
        user_limit = self.per_user if limit is None else limit
        if self.counts[user] >= user_limit or sum(self.counts.values()) >= self.total:
            raise Capacity("请求已达并发上限，请稍后重试")
        self.counts[user] += 1
        try:
            async with self.admission:
                if self.tier != tier.name or not self.backend.alive:
                    await self.drained.wait()
                    await self.backend.stop()
                    self.tier = None
                    self.loading = tier.name
                    try:
                        await self.backend.start(tier)
                        self.tier = tier.name
                    except BaseException:
                        await self.backend.stop()
                        raise
                    finally:
                        self.loading = None
                self.active += 1
                self.drained.clear()
            try:
                yield self.backend
            finally:
                self.active -= 1
                self.last_use = asyncio.get_running_loop().time()
                if not self.active:
                    self.drained.set()
        finally:
            self.counts[user] -= 1
            if not self.counts[user]:
                del self.counts[user]

    async def reap(self):
        while True:
            await asyncio.sleep(min(1, max(.05, self.idle)))
            async with self.admission:
                age = asyncio.get_running_loop().time() - self.last_use
                if self.tier and not self.active and age >= self.idle:
                    await self.backend.stop()
                    self.tier = None
