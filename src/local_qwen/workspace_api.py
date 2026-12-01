import hashlib
import json
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints

from .protocol import Completion


Project = Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)]
Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Content = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=24000)]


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


def workspace_router(accounts, identity, forward, tiers):
    router = APIRouter(prefix="/api")
    writing = set()

    def space(user=Depends(identity)):
        return accounts.workspace(user)

    def find(store, sid):
        session = store.session(sid)
        if session is None:
            raise HTTPException(404, "会话不存在")
        return session

    @router.get("/sessions")
    def sessions(limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0),
                 store=Depends(space)):
        return store.list_sessions(limit, offset)

    @router.post("/sessions", status_code=201)
    def create(body: NewSession, user=Depends(identity), store=Depends(space)):
        if body.model not in tiers:
            raise HTTPException(404, "未知模型")
        if not user.permits(body.model):
            raise HTTPException(403, "账号无权使用该模型")
        return store.session(store.create_session(body.model, body.project))

    @router.get("/sessions/{sid}")
    def detail(sid: str, after: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200),
               store=Depends(space)):
        session = find(store, sid)
        rows = store.messages_after(sid, after, limit + 1)
        return {**session, "messages":rows[:limit], "has_more":len(rows) > limit}

    @router.delete("/sessions/{sid}", status_code=204)
    async def remove(sid: str, user=Depends(identity), store=Depends(space)):
        if (user.id, sid) in writing:
            raise HTTPException(409, "此对话正在生成")
        if not store.delete_session(sid):
            raise HTTPException(404, "会话不存在")

    @router.post("/sessions/{sid}/turns")
    async def turn(sid: str, body: Turn, user=Depends(identity), store=Depends(space),
                   request_key: str = Header("", alias="Idempotency-Key", max_length=96,
                                             pattern=r"^[A-Za-z0-9._-]*$")):
        session = find(store, sid)
        fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
        if request_key:
            receipt = store.receipt(sid, request_key)
            if receipt:
                if receipt["fingerprint"] != fingerprint:
                    raise HTTPException(409, "相同请求键已经用于其他内容")
                return {"role":"assistant", "content":receipt["content"],
                        "omitted_history_turns":receipt["omitted_turns"]}
        key = user.id, sid
        if key in writing:
            raise HTTPException(409, "此对话正在生成")
        writing.add(key)
        try:
            notes = {x["key"]: x["value"] for x in store.memories()}
            if session["project"]:
                notes.update({x["key"]: x["value"] for x in store.memories(session["project"])})
            prompt = "你是本地中文助手。"
            if notes:
                prompt += "以下是用户保存的背景资料。\n" + json.dumps(notes, ensure_ascii=False)
            messages = [{"role":"system","content":prompt}, *store.history(sid),
                        {"role":"user","content":body.content}]
            result = await forward(Completion(model=session["tier"], messages=messages,
                                              max_tokens=body.max_tokens), user, managed_history=True)
            try:
                answer = json.loads(result.body)["choices"][0]["message"]["content"]
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError("empty")
            except (ValueError, TypeError, KeyError, IndexError):
                raise HTTPException(502, "模型返回了空白或无效回答")
            omitted = int(result.headers.get("X-Omitted-History-Turns", 0))
            store.append_turn(sid, body.content, answer, request_key=request_key,
                              fingerprint=fingerprint, omitted_turns=omitted)
            return {"role":"assistant","content":answer,
                    "omitted_history_turns":omitted}
        finally:
            writing.discard(key)

    @router.get("/memories")
    def memories(project: Project = "", store=Depends(space)):
        return store.memories(project)

    @router.put("/memories")
    async def save(body: Memory, store=Depends(space)):
        items = store.memories(body.project)
        if len(items) >= 32 and all(it["key"] != body.key for it in items):
            raise HTTPException(409, "此范围已保存 32 条记忆")
        store.remember(body.key, body.value, body.project)
        return body

    @router.delete("/memories", status_code=204)
    def forget(key: Key, project: Project = "", store=Depends(space)):
        if not store.forget(key, project):
            raise HTTPException(404, "记忆不存在")

    return router
