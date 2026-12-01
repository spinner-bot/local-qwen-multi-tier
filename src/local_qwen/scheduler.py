import asyncio
import time
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field


class Capacity(RuntimeError):
    pass


class QueueWithdrawn(RuntimeError):
    pass


class AlreadyAdmitted(RuntimeError):
    pass


@dataclass
class InferenceRequest:
    user: str
    model: str
    session_id: str | None
    started: float
    state: str = "queued"
    admission_task: asyncio.Task | None = None
    withdrawn: bool = False
    released: asyncio.Event = field(default_factory=asyncio.Event)


class Scheduler:
    """One warm tier per gateway, with FIFO admission during tier changes."""
    def __init__(self, backend, idle=60, per_user=4, total=32):
        self.backend = backend
        self.idle = idle
        self.per_user = per_user
        self.total = total
        self.requests = {}
        self.tier = None
        self.admission = asyncio.Lock()
        self.drained = asyncio.Event()
        self.drained.set()
        self.last_use = 0.0

    @property
    def counts(self):
        return Counter(request.user for request in self.requests.values())

    @property
    def active(self):
        return sum(request.state == "running" for request in self.requests.values())

    def status(self, user=None):
        own = []
        position = 0
        loading = None
        now = time.monotonic()
        for request_id, request in self.requests.items():
            if request.state == "queued":
                position += 1
            elif request.state == "loading":
                loading = request.model
            if request.user == user:
                own.append({"id": request_id, "model": request.model, "session_id": request.session_id,
                            "state": request.state, "elapsed_seconds": int(now - request.started),
                            "queue_position": position if request.state == "queued" else None})
        active = self.active
        return {"model": self.tier, "loading": loading, "active": active,
                "waiting": len(self.requests) - active, "idle_seconds": self.idle, "requests": own}

    async def withdraw(self, user, request_id):
        request = self.requests.get(request_id)
        if request is None or request.user != user:
            return False
        if request.state != "queued":
            raise AlreadyAdmitted(request.state)
        if not request.withdrawn:
            request.withdrawn = True
            request.admission_task.cancel()
        await request.released.wait()
        return True

    async def _admit(self, request, tier):
        async with self.admission:
            if self.tier != tier.name or not self.backend.alive:
                await self.drained.wait()
                request.state = "loading"
                await self.backend.stop()
                self.tier = None
                try:
                    await self.backend.start(tier)
                    self.tier = tier.name
                except BaseException:
                    await self.backend.stop()
                    raise
            request.state = "running"
            self.drained.clear()

    @asynccontextmanager
    async def lease(self, user, tier, *, limit=None, request_id=None, session_id=None):
        user_limit = self.per_user if limit is None else limit
        if self.counts[user] >= user_limit or len(self.requests) >= self.total:
            raise Capacity("请求已达并发上限，请稍后重试")
        request_id = request_id or uuid.uuid4().hex
        request = InferenceRequest(user, tier.name, session_id, time.monotonic())
        self.requests[request_id] = request
        try:
            request.admission_task = asyncio.create_task(self._admit(request, tier))
            try:
                await request.admission_task
            except asyncio.CancelledError:
                if request.withdrawn and not asyncio.current_task().cancelling():
                    raise QueueWithdrawn("排队请求已由本账号撤回") from None
                raise
            finally:
                request.admission_task = None
            yield self.backend
        finally:
            del self.requests[request_id]
            if request.state == "running":
                self.last_use = asyncio.get_running_loop().time()
                if not self.active:
                    self.drained.set()
            request.released.set()

    async def reap(self):
        while True:
            await asyncio.sleep(min(1, max(.05, self.idle)))
            async with self.admission:
                age = asyncio.get_running_loop().time() - self.last_use
                if self.tier and not self.active and age >= self.idle:
                    await self.backend.stop()
                    self.tier = None
