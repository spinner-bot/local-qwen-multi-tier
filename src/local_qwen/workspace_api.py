import asyncio
import hashlib
import json
import re
import tempfile
from contextlib import AsyncExitStack, ExitStack, contextmanager
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, StreamingResponse

from .import_upload import received_upload, validate_upload
from .memory_export import write_memories
from .memory_import import InvalidMemoryFile, staged_memories
from .memory_restore import ReviewChanged, RestoreCapacity, RestoreConflict, SCOPE_LIMIT
from .protocol import MAX_MESSAGE_CHARS, Completion
from .store import (ForkConflict, ForkDeleted, ImportConflict, ImportDeleted, MemoryChanged, MemoryFull,
                    SessionChanged, TitleChanged, memory_revision, preview_memory_import)
from .transcript import write_transcript
from .transcript_import import InvalidTranscript, staged_transcript
from .usage import token_usage
from .turn_stream import NDJSON, OwnedStream, replay_turn, stream_turn, turn_metadata


Project = Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)]
Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Content = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=24000)]
Cursor = Annotated[int | None, Query(ge=1, le=2**63 - 1)]
ExpectedRevision = Annotated[str | None, Header(alias="X-Memory-Revision", pattern=r"^(absent|[0-9a-f]{64})$")]


RequestKey = Annotated[str, Header(alias="Idempotency-Key", max_length=96, pattern=r"^[A-Za-z0-9._-]*$")]


class ForkSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str


class RenameSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100,
                                           pattern=r"^[^\p{Cc}\p{Zl}\p{Zp}]+$")]
    expected_title: str


class DeleteReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str
    latest_id: int = Field(ge=0, le=2**63 - 1)


class NewSession(BaseModel):
    model: str
    project: Project = ""


class Turn(BaseModel):
    content: Content
    max_tokens: int = Field(1024, ge=1, le=8192)


class Memory(BaseModel):
    key: Key
    value: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    project: Project = ""


def workspace_router(accounts, identity, open_completion, tiers, *, import_max_bytes):
    router = APIRouter(prefix="/api")
    writing = set()

    @contextmanager
    def claim(key):
        if key in writing:
            raise HTTPException(409, "此会话正在写入")
        writing.add(key)
        pending = None

        async def persist(method, *args):
            nonlocal pending
            pending = asyncio.create_task(asyncio.to_thread(method, *args))
            return await asyncio.shield(pending)

        def release(task):
            writing.discard(key)
            if task is not None and not task.cancelled():
                task.exception()  # Also retrieve failures after a client disconnects.

        try:
            yield persist
        finally:
            # An already-started SQLite transaction can outlive its HTTP client.
            if pending is not None and not pending.done():
                pending.add_done_callback(release)
            else:
                release(pending)

    def space(user=Depends(identity)):
        return accounts.workspace(user)

    def find(store, sid):
        session = store.session(sid)
        if session is None:
            raise HTTPException(404, "会话不存在")
        return session

    def turn_messages(store, session, content):
        notes = {x["key"]: x["value"] for x in store.memories()}
        if session["project"]:
            notes.update({x["key"]: x["value"] for x in store.memories(session["project"])})
        prompt = "你是本地中文助手。"
        if notes:
            prompt += "以下是用户保存的背景资料。\n" + json.dumps(notes, ensure_ascii=False)
        history, total = store.history_for_turn(session["id"], MAX_MESSAGE_CHARS)
        messages = [{"role":"system","content":prompt}, *history, {"role":"user","content":content}]
        return messages, total

    @router.get("/sessions")
    def sessions(response: Response, limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0),
                 q: str = Query("", max_length=128), project: str | None = Query(None, max_length=80),
                 store=Depends(space)):
        response.headers["Cache-Control"] = "private, no-store"
        if project is not None:
            response.headers["X-Qwen-Project-Filter"] = "exact"
        return store.search_sessions(q, limit, offset, project)

    @router.get("/usage")
    def usage(response: Response, days: int = Query(30, ge=1, le=365), through: date | None = None,
              store=Depends(space)):
        response.headers["Cache-Control"] = "private, no-store"
        return store.personal_usage(days, through)

    @router.get("/projects")
    def projects(response: Response, limit: int = Query(100, ge=1, le=200),
                 after: str | None = Query(None, max_length=80), store=Depends(space)):
        response.headers["Cache-Control"] = "private, no-store"
        return store.projects(limit, after)

    def permit_model(model, user):
        if model not in tiers:
            raise HTTPException(404, "未知模型")
        if not user.permits(model):
            raise HTTPException(403, "账号无权使用该模型")

    @router.post("/sessions", status_code=201)
    def create(body: NewSession, user=Depends(identity), store=Depends(space)):
        permit_model(body.model, user)
        return store.session(store.create_session(body.model, body.project))

    @router.post("/sessions/import", status_code=201, responses={200: {"description":"取回同一导入会话"}},
                 openapi_extra={"requestBody":{"required":True,"content":{"application/json":{"schema":{"type":"object"}}}}})
    async def import_session(request: Request, response: Response, model: str | None = Query(None, max_length=100),
                             user=Depends(identity), store=Depends(space), request_key: RequestKey = ""):
        detail = validate_upload(request, import_max_bytes, "会话")
        if model is not None:
            permit_model(model, user)

        def restore(source, digest):
            with staged_transcript(source) as (meta, rows):
                tier = model if model is not None else meta.tier
                permit_model(tier, identity(request))
                return store.import_session(meta, rows, tier, digest, request_key)

        async with received_upload(request, import_max_bytes, detail) as (source, digest):
            try:
                restored, created = await run_in_threadpool(restore, source, digest)
            except InvalidTranscript as exc:
                raise HTTPException(422, str(exc)) from None
            except ImportConflict as exc:
                raise HTTPException(409, str(exc)) from None
            except ImportDeleted as exc:
                raise HTTPException(410, str(exc)) from None
        response.status_code = 201 if created else 200
        response.headers["Cache-Control"] = "private, no-store"
        return restored

    @router.post("/sessions/{sid}/fork", status_code=201, responses={200: {"description": "取回同一分支"}})
    def fork(sid: str, body: ForkSession, response: Response, request_key: RequestKey = "",
             user=Depends(identity), store=Depends(space)):
        permit_model(body.model, user)
        try:
            result = store.fork_session(sid, body.model, request_key)
        except ForkConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ForkDeleted as exc:
            raise HTTPException(410, str(exc)) from exc
        if result is None:
            raise HTTPException(404, "源会话不存在")
        branch, created = result
        response.status_code = 201 if created else 200
        response.headers["Cache-Control"] = "private, no-store"
        return branch

    @router.patch("/sessions/{sid}", responses={412: {"description":"其他终端已更新标题"}})
    def rename(sid: str, body: RenameSession, response: Response, store=Depends(space)):
        headers = {"Cache-Control": "private, no-store"}
        try:
            result = store.rename_session(sid, body.title, body.expected_title)
        except TitleChanged as exc:
            return JSONResponse({"code":"title_changed", "detail":str(exc), "current_title":exc.current},
                                status_code=412, headers=headers)
        if result is None:
            raise HTTPException(404, "会话不存在", headers=headers)
        response.headers.update(headers)
        return result

    @router.get("/sessions/{sid}")
    def detail(sid: str, after: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200),
               store=Depends(space)):
        session = find(store, sid)
        rows = store.messages_after(sid, after, limit + 1)
        return {**session, "messages":rows[:limit], "has_more":len(rows) > limit}

    @router.get("/sessions/{sid}/history")
    def history(sid: str, limit: int = Query(40, ge=1, le=200), before: Cursor = None,
                after: Cursor = None, through: Cursor = None, store=Depends(space)):
        try:
            page = store.history_page(sid, limit, before=before, after=after, through=through)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if page is None:
            raise HTTPException(404, "会话或消息不存在")
        return page

    def file_response(filename, media_type, write, *args):
        with ExitStack() as files:
            archive = files.enter_context(tempfile.SpooledTemporaryFile(max_size=256 * 1024, mode="w+b"))
            write(archive, *args)
            size = archive.tell()
            archive.seek(0)
            resources = AsyncExitStack()
            response = OwnedStream(iter(lambda: archive.read(128 * 1024), b""), resources, media_type=media_type)
            response.headers.update({"Content-Disposition": f'attachment; filename="{filename}"',
                                     "Cache-Control": "private, no-store", "Content-Length": str(size),
                                     "X-Content-Type-Options": "nosniff"})
            resources.callback(files.pop_all().close)
            return response

    @router.get("/sessions/{sid}/export", response_class=StreamingResponse,
                responses={200: {"content": {"text/plain": {"schema": {"type": "string"}},
                                             "application/json": {"schema": {"type": "object"}}}}})
    def export_session(sid: str, file_format: Literal["txt", "json"] = Query("txt", alias="format"),
                       store=Depends(space)):
        with store.transcript(sid) as snapshot:
            if snapshot is None:
                raise HTTPException(404, "会话不存在")
            name = re.sub(r"[^a-zA-Z0-9_-]", "_", sid)[:64]
            media = "text/plain" if file_format == "txt" else "application/json"
            return file_response(f"qwen-{name}.{file_format}", media, write_transcript, *snapshot, file_format)

    @router.delete("/sessions/{sid}", status_code=204)
    async def remove(sid: str, user=Depends(identity), store=Depends(space)):
        with claim((user.id, sid)) as persist:
            if not await persist(store.delete_session, sid):
                raise HTTPException(404, "会话不存在")

    @router.post("/sessions/{sid}/delete", status_code=204,
                 responses={412: {"description":"会话与核对时不同"}})
    async def remove_reviewed(sid: str, body: DeleteReview, user=Depends(identity), store=Depends(space)):
        headers = {"Cache-Control": "private, no-store"}
        with claim((user.id, sid)) as persist:
            try:
                removed = await persist(store.delete_session, sid, (body.title, body.latest_id))
            except SessionChanged as exc:
                return JSONResponse({"code":"session_changed", "detail":str(exc), "current":exc.head},
                                    status_code=412, headers=headers)
        if not removed:
            return JSONResponse({"code":"session_not_found", "detail":"会话不存在"}, status_code=404, headers=headers)
        return Response(status_code=204, headers=headers)

    @router.post("/sessions/{sid}/turns", responses={200: {"content": {NDJSON: {}}}})
    async def turn(sid: str, body: Turn, user=Depends(identity), store=Depends(space),
                   accept: str = Header("application/json"),
                   request_key: RequestKey = ""):
        streaming = accept.strip().lower() == NDJSON
        key = user.id, sid
        fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
        async with AsyncExitStack() as resources:
            # Reserve before yielding so a simultaneous retry cannot pass an outdated receipt check.
            persist = resources.enter_context(claim(key)) if key not in writing else None
            if persist is None and not request_key:
                raise HTTPException(409, "此会话正在写入")
            session = await asyncio.to_thread(find, store, sid)
            if request_key:
                receipt = await asyncio.to_thread(store.receipt, sid, request_key)
                if receipt:
                    if receipt["fingerprint"] != fingerprint:
                        raise HTTPException(409, "相同请求键已经用于其他内容")
                    reason = receipt.get("finish_reason")
                    context = receipt.get("history_context")
                    measured = receipt.get("usage")
                    if streaming:
                        return replay_turn(receipt["content"], receipt["omitted_turns"], reason, context, measured)
                    return {"role":"assistant", "content":receipt["content"],
                            **turn_metadata(receipt["omitted_turns"], reason, context, measured)}
            if persist is None:
                raise HTTPException(409, "此会话正在写入")
            messages, total = await asyncio.to_thread(turn_messages, store, session, body.content)
            completion = Completion(model=session["tier"], messages=messages, max_tokens=body.max_tokens,
                                    stream=streaming, stream_options={"include_usage":True} if streaming else None)
            upstream, omitted = await resources.enter_async_context(
                open_completion(completion, user, session_id=sid))
            context = {"total_turns": total, "included_turns": (len(messages) - 2) // 2 - omitted}

            def save(answer, reason, measured=None):
                store.append_turn(sid, body.content, answer, request_key=request_key,
                                  fingerprint=fingerprint, omitted_turns=omitted, history_context=context,
                                  finish_reason="length" if reason == "length" else None,
                                  usage_model=session["tier"], usage=measured)

            if streaming:
                events = stream_turn(upstream, save, omitted, history_context=context, persist=persist)
                return OwnedStream(events, resources.pop_all(), media_type=NDJSON)
            try:
                result = json.loads(await upstream.aread())
                choice = result["choices"][0]
                measured = token_usage(result.get("usage"))
                answer = choice["message"]["content"]
                reason = choice.get("finish_reason")
                if reason not in (None, "stop", "length"):
                    raise ValueError("unsupported finish reason")
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError("empty")
            except (ValueError, TypeError, KeyError, IndexError):
                raise HTTPException(502, "模型返回了空白或无效回答")
            await persist(save, answer, reason, measured)
            return {"role":"assistant","content":answer, **turn_metadata(omitted, reason, context, measured)}

    @router.post("/memories/import",
                 openapi_extra={"requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object"}}}}})
    async def import_memories(request: Request, response: Response, mode: Literal["preview", "apply"] = "preview",
                              revision: str | None = Query(None, pattern=r"^[0-9a-f]{64}$"),
                              request_key: RequestKey = "", user=Depends(identity)):
        detail = validate_upload(request, import_max_bytes, "记忆")
        if mode == "apply" and (not revision or not request_key):
            raise HTTPException(422, "确认恢复需要预览 revision 和 Idempotency-Key")
        def process(source, digest):
            with staged_memories(source) as staged:
                identity(request)
                if mode == "preview":
                    result = preview_memory_import(accounts.workspace_path(user), staged, user.id, digest)
                    identity(request)
                    return result
                return accounts.workspace(user).restore_memories(staged, user.id, digest, revision, request_key,
                                                               lambda: identity(request))

        async with received_upload(request, import_max_bytes, detail) as (source, digest):
            try:
                result = await run_in_threadpool(process, source, digest)
            except InvalidMemoryFile as exc:
                raise HTTPException(422, str(exc)) from None
            except ReviewChanged as exc:
                raise HTTPException(412, str(exc)) from None
            except (RestoreCapacity, RestoreConflict) as exc:
                raise HTTPException(409, str(exc)) from None
        response.headers["Cache-Control"] = "private, no-store"
        return result

    @router.get("/memories/export", response_class=StreamingResponse,
                responses={200: {"content": {"application/json": {"schema": {"type": "object"}}}}})
    def export_memories(store=Depends(space)):
        with store.memory_snapshot() as rows:
            return file_response("qwen-memories.json", "application/json", write_memories, rows)

    @router.get("/memory-scopes")
    def memory_scopes(response: Response, q: str = Query("", max_length=80),
                      after: str | None = Query(None, max_length=80), limit: int = Query(50, ge=1, le=200),
                      store=Depends(space)):
        response.headers["Cache-Control"] = "private, no-store"
        return store.memory_scopes(q, after, limit)

    @router.get("/memories")
    def memories(project: Project = "", store=Depends(space)):
        return [{**row, "revision": memory_revision(row["value"])} for row in store.memories(project)]

    @router.put("/memories")
    def save(body: Memory, expected: ExpectedRevision = None, store=Depends(space)):
        try:
            store.remember(body.key, body.value, body.project, expected=expected, limit=SCOPE_LIMIT)
        except MemoryChanged as exc:
            raise HTTPException(412, str(exc)) from exc
        except MemoryFull as exc:
            raise HTTPException(409, str(exc)) from exc
        return {**body.model_dump(), "revision": memory_revision(body.value)}

    @router.delete("/memories", status_code=204)
    def forget(key: Key, project: Project = "", expected: ExpectedRevision = None, store=Depends(space)):
        try:
            removed = store.forget(key, project, expected=expected)
        except MemoryChanged as exc:
            raise HTTPException(412, str(exc)) from exc
        if not removed:
            raise HTTPException(404, "记忆不存在")

    return router
