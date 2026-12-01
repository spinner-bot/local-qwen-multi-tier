"""Bound request bodies and end model work when an HTTP client leaves."""
import asyncio
import uuid

from starlette.datastructures import MutableHeaders

from starlette.responses import JSONResponse


class CompletionRequestID:
    """Use one server-generated ID from HTTP admission through scheduler and response."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        endpoint = "/v1/chat/completions"
        paths = (endpoint, scope.get("root_path", "").rstrip("/") + endpoint)
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] not in paths:
            await self.app(scope, receive, send)
            return
        request_id = uuid.uuid4().hex
        scope.setdefault("state", {})["completion_request_id"] = request_id

        async def identified(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        await self.app(scope, receive, identified)


IMPORT_PATHS = {"/api/sessions/import", "/api/memories/import"}


class RequestLimits:
    def __init__(self, app, limit=1024 * 1024):
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "").rstrip("/")
        prefix = scope.get("root_path", "").rstrip("/")
        if scope["method"] == "POST" and (path in IMPORT_PATHS or (prefix and path.startswith(prefix + "/")
                                                                   and path[len(prefix):] in IMPORT_PATHS)):
            # The import route authenticates before reading and bounds its own streamed upload.
            await self.app(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.limit:
                await JSONResponse({"detail": "请求体超过 1 MiB"}, 413)(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body"):
                break

        delivered = False
        disconnected = asyncio.Event()

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def watch():
            while (await receive())["type"] != "http.disconnect":
                pass
            disconnected.set()

        request = asyncio.create_task(self.app(scope, replay, send))
        watcher = asyncio.create_task(watch())
        try:
            await asyncio.wait((request, watcher), return_when=asyncio.FIRST_COMPLETED)
            if request.done():
                await request
        finally:
            request.cancel()
            watcher.cancel()
            await asyncio.gather(request, watcher, return_exceptions=True)
