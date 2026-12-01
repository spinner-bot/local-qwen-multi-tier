"""Authenticated inference API backed by the local tier scheduler."""
import asyncio
import fcntl
import logging
import sqlite3
from pathlib import Path
from contextlib import AsyncExitStack, asynccontextmanager, suppress

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response

from .accounts import Accounts
from .backend import Backend, Unavailable
from .config import load_tiers
from .context_window import discard_old_pairs, exceeded
from .model_catalogue import ModelCatalogue
from .protocol import Completion
from .http_limits import CompletionRequestID, RequestLimits
from .turn_stream import OwnedStream
from .usage import observe_api_stream, record_json_response
from .workspace_api import workspace_router
from .scheduler import AlreadyAdmitted, Capacity, QueueWithdrawn, Scheduler
from .store import database_busy, session_head


def create_app(accounts=None, backend=None, *, idle=60, transport=None, backend_port=8129, import_max_mib=256):
    accounts = accounts or Accounts()
    scheduler = Scheduler(backend or Backend(accounts.root, backend_port), idle=idle)
    tiers = load_tiers()
    catalogue = ModelCatalogue()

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
    app.add_middleware(CompletionRequestID)

    def identity(request: Request):
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        account = accounts.lookup(token) if scheme.lower() == "bearer" and token else None
        if not account:
            raise HTTPException(401, "访问令牌无效", headers={"WWW-Authenticate": "Bearer"})
        return account

    @app.exception_handler(sqlite3.OperationalError)
    async def database_error(request, exc):
        if database_busy(exc):
            return JSONResponse({"detail": "数据库正忙，请稍后重试", "code": "database_busy"}, 503,
                                headers={"Retry-After": "1"})
        raise exc

    @app.exception_handler(QueueWithdrawn)
    async def withdrawn(request, exc):
        return JSONResponse({"detail": str(exc), "code": "request_withdrawn"}, 409,
                            headers={"Cache-Control": "private, no-store"})

    @app.exception_handler(Capacity)
    async def capacity(request, exc):
        return JSONResponse({"detail": str(exc), "code": "queue_full"}, 429, headers={"Retry-After": "2"})

    @app.exception_handler(Unavailable)
    async def unavailable(request, exc):
        return JSONResponse({"detail": str(exc), "code": exc.code}, 503)

    @app.exception_handler(httpx.TransportError)
    async def transport_error(request, exc):
        return JSONResponse({"detail": "模型连接中断，请重试"}, 502)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    def selected_session(session_id: str | None = Query(None, min_length=1, max_length=64),
                         user=Depends(identity)):
        if session_id is None:
            return {}
        return {"session": session_head(accounts.workspace_path(user), session_id)}

    @app.get("/api/status")
    async def status(response: Response, user=Depends(identity), selected=Depends(selected_session)):
        response.headers["Cache-Control"] = "private, no-store"
        return {"user": user.name, "device": user.device, "user_limit": user.concurrency,
                **scheduler.status(user.id), **selected}

    @app.delete("/api/queue/{request_id}")
    async def withdraw_request(request_id: str, user=Depends(identity)):
        headers = {"Cache-Control": "private, no-store"}
        try:
            removed = await scheduler.withdraw(user.id, request_id)
        except AlreadyAdmitted as exc:
            return JSONResponse({"detail":"请求已开始加载或推理", "code":"request_already_admitted",
                                 "state":str(exc)}, 409, headers=headers)
        if not removed:
            return JSONResponse({"detail":"未找到本账号的在途请求", "code":"request_not_found"}, 404,
                                headers=headers)
        return JSONResponse({"id":request_id, "state":"withdrawn"}, headers=headers)

    @app.get("/api/models")
    async def model_details(response: Response, user=Depends(identity)):
        response.headers["Cache-Control"] = "private, no-store"
        permitted = [tier for tier in tiers.values() if user.permits(tier.name)]
        return await catalogue.read(permitted, scheduler)

    @app.get("/v1/models")
    async def models(user=Depends(identity)):
        return {"object": "list", "data": [{"id": t.name, "object": "model",
                "owned_by": "local", "created": 0} for t in tiers.values() if user.permits(t.name)]}

    @asynccontextmanager
    async def open_completion(body, user, *, session_id=None, request_id=None):
        tier = tiers.get(body.model)
        if not tier:
            raise HTTPException(404, "未知模型")
        if not user.permits(tier.name):
            raise HTTPException(403, "账号无权使用该模型")
        async with AsyncExitStack() as stack:
            engine = await stack.enter_async_context(scheduler.lease(
                user.id, tier, limit=user.concurrency, session_id=session_id, request_id=request_id))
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
                    context_error = upstream.status_code == 400 and exceeded(await upstream.aread())
                finally:
                    await upstream.aclose()
                if not context_error:
                    raise HTTPException(upstream.status_code, "模型拒绝请求，请检查参数或模型状态")
                drop = discard_old_pairs(payload["messages"]) if session_id is not None else 0
                if not drop:
                    raise HTTPException(400, "输入超出模型窗口，请缩短问题、记忆或输出长度")
                omitted += drop
            yield upstream, omitted

    @app.post("/v1/chat/completions")
    async def complete(body: Completion, request: Request, user=Depends(identity)):
        request_id = request.state.completion_request_id

        def record(measured):
            try:
                accounts.workspace(user).record_api_completion(body.model, measured)
            except (sqlite3.Error, OSError):
                # An accounting failure must not turn a completed stateless generation into a retry.
                logging.getLogger(__name__).exception("无状态推理用量保存失败，请求编号 %s", request_id)

        async with AsyncExitStack() as resources:
            upstream, _ = await resources.enter_async_context(open_completion(body, user, request_id=request_id))
            if body.stream:
                response = OwnedStream(observe_api_stream(upstream, record), resources.pop_all(),
                                       media_type="text/event-stream")
            else:
                data = await upstream.aread()
                response = Response(data, media_type="application/json")
        if not body.stream:
            await asyncio.to_thread(record_json_response, data, record)
        return response

    if import_max_mib < 1:
        raise ValueError("会话导入大小上限必须为正数")
    app.include_router(workspace_router(accounts, identity, open_completion, tiers,
                                        import_max_bytes=import_max_mib * 1024 * 1024))
    assets = Path(__file__).with_name("web")
    app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(assets / "index.html", headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
            "Referrer-Policy": "no-referrer"})
    return app
