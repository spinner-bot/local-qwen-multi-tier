"""Authenticated inference API backed by the local tier scheduler."""
import asyncio
import fcntl
import uuid
from pathlib import Path
from contextlib import AsyncExitStack, asynccontextmanager, suppress

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from .accounts import Accounts
from .backend import Backend, Unavailable
from .config import load_tiers
from .protocol import Completion
from .http_limits import RequestLimits
from .workspace_api import workspace_router
from .scheduler import Capacity, Scheduler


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
        return {"user": user.name, "user_limit": user.concurrency, **scheduler.status()}

    @app.get("/v1/models")
    async def models(user=Depends(identity)):
        return {"object": "list", "data": [{"id": t.name, "object": "model",
                "owned_by": "local", "created": 0} for t in tiers.values() if user.permits(t.name)]}

    async def forward(body, user, *, managed_history=False):
        tier = tiers.get(body.model)
        if not tier:
            raise HTTPException(404, "未知模型")
        if not user.permits(tier.name):
            raise HTTPException(403, "账号无权使用该模型")
        async with AsyncExitStack() as stack:
            engine = await stack.enter_async_context(scheduler.lease(user.id, tier, limit=user.concurrency))
            payload = body.model_dump(exclude_none=True)
            omitted = 0
            while True:
                request = app.state.client.build_request("POST", engine.url + "/chat/completions",
                                                         headers=engine.headers, json=payload)
                upstream = await app.state.client.send(request, stream=True)
                if not upstream.is_error:
                    stack.push_async_callback(upstream.aclose)
                    break
                try:
                    context_error = False
                    if upstream.status_code == 400:
                        detail = (await upstream.aread()).decode("utf-8", errors="replace").lower()
                        context_error = any(marker in detail for marker in
                            ("maximum context length", "context_length_exceeded",
                             "longer than the maximum model length"))
                finally:
                    await upstream.aclose()
                if not context_error:
                    raise HTTPException(upstream.status_code, "模型拒绝请求，请检查参数或模型状态")
                messages = payload["messages"]
                if not managed_history or len(messages) <= 2:
                    raise HTTPException(400, "输入超出模型窗口，请缩短问题、记忆或输出长度")
                # Managed input is [system, (user, assistant)*, current user].
                pairs = (len(messages) - 2) // 2
                drop = (pairs + 1) // 2
                del messages[1:1 + 2 * drop]
                omitted += drop
            if body.stream:
                return LeasedStream(upstream, stack.pop_all())
            return Response(await upstream.aread(), media_type="application/json",
                            headers={"X-Omitted-History-Turns":str(omitted)})

    @app.post("/v1/chat/completions")
    async def complete(body: Completion, user=Depends(identity)):
        response = await forward(body, user)
        response.headers["X-Request-ID"] = uuid.uuid4().hex
        return response

    app.include_router(workspace_router(accounts, identity, forward, tiers))
    assets = Path(__file__).with_name("web")
    app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(assets / "index.html", headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
            "Referrer-Policy": "no-referrer"})
    return app
