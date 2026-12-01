"""Authenticated inference API backed by the local tier scheduler."""
import asyncio
import fcntl
import uuid
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .accounts import Accounts
from .backend import Backend, Unavailable
from .config import load_tiers
from .http_limits import RequestLimits
from .scheduler import Capacity, Scheduler


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(max_length=200000)


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    model: str
    messages: list[Message] = Field(min_length=1, max_length=128)
    stream: bool = False
    max_tokens: int = Field(default=1024, gt=0, le=65536)
    temperature: float = Field(default=.7, ge=0, le=2)
    top_p: float = Field(default=1, gt=0, le=1)
    stop: str | list[str] | None = None
    stream_options: dict[Literal["include_usage"], bool] | None = None
    chat_template_kwargs: dict[Literal["enable_thinking"], bool] = Field(
        default_factory=lambda: {"enable_thinking": False})


class LeasedStream(StreamingResponse):
    def __init__(self, upstream, stack):
        super().__init__(upstream.aiter_bytes(), media_type="text/event-stream",
                         headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        self.stack = stack

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.stack.aclose()


def create_app(accounts=None, backend=None, *, idle=60, transport=None, backend_port=8129):
    accounts = accounts or Accounts()
    scheduler = Scheduler(backend or Backend(accounts.root, backend_port), idle=idle)
    tiers = load_tiers()

    @asynccontextmanager
    async def lifespan(app):
        with (accounts.root / "gateway.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            async with httpx.AsyncClient(trust_env=False, transport=transport,
                                         timeout=httpx.Timeout(300, connect=5)) as client:
                app.state.client = client
                reaper = asyncio.create_task(scheduler.reap())
                try:
                    yield
                finally:
                    reaper.cancel()
                    with suppress(asyncio.CancelledError):
                        await reaper
                    await scheduler.backend.stop()

    app = FastAPI(title="本地 Qwen", lifespan=lifespan, docs_url=None, redoc_url=None)

    app.add_middleware(RequestLimits)

    def identity(request: Request):
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        account = accounts.lookup(token) if scheme.lower() == "bearer" and token else None
        if not account:
            raise HTTPException(401, "访问令牌无效", headers={"WWW-Authenticate": "Bearer"})
        return account

    @app.exception_handler(Capacity)
    async def capacity(request, exc):
        return JSONResponse({"detail": str(exc)}, 429, headers={"Retry-After": "2"})

    @app.exception_handler(Unavailable)
    async def unavailable(request, exc):
        return JSONResponse({"detail": str(exc)}, 503)

    @app.exception_handler(httpx.TransportError)
    async def transport_error(request, exc):
        return JSONResponse({"detail": "模型连接中断，请重试"}, 502)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/status")
    async def status(user=Depends(identity)):
        return {"user": user.name, **scheduler.status()}

    @app.get("/v1/models")
    async def models(user=Depends(identity)):
        return {"object": "list", "data": [{"id": t.name, "object": "model",
                "owned_by": "local", "created": 0} for t in tiers.values()]}

    async def forward(body, user):
        tier = tiers.get(body.model)
        if not tier:
            raise HTTPException(404, "未知模型")
        async with AsyncExitStack() as stack:
            engine = await stack.enter_async_context(scheduler.lease(user.id, tier))
            upstream = await stack.enter_async_context(app.state.client.stream(
                "POST", engine.url + "/chat/completions", headers=engine.headers,
                json=body.model_dump(exclude_none=True)))
            if upstream.is_error:
                raise HTTPException(upstream.status_code, "模型拒绝请求，请检查上下文长度和参数")
            if body.stream:
                return LeasedStream(upstream, stack.pop_all())
            return Response(await upstream.aread(), media_type="application/json")

    @app.post("/v1/chat/completions")
    async def complete(body: Completion, user=Depends(identity)):
        response = await forward(body, user)
        response.headers["X-Request-ID"] = uuid.uuid4().hex
        return response

    return app
