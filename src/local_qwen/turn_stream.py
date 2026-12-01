"""Streaming resources and the committed-turn protocol used by the workbench."""
import asyncio
import json
import logging
import sqlite3

import httpx
from starlette.responses import StreamingResponse

from .sse import EventData
from .usage import token_usage
from .store import database_busy


NDJSON = "application/x-ndjson"


class OwnedStream(StreamingResponse):
    def __init__(self, chunks, resources, *, media_type):
        super().__init__(chunks, media_type=media_type,
                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        self.resources = resources

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.resources.aclose()


def frame(kind, **fields):
    return (json.dumps({"type": kind, **fields}, ensure_ascii=False) + "\n").encode()


async def sse_data(upstream):
    events = EventData()
    async for chunk in upstream.aiter_bytes():
        for data in events.feed(chunk):
            yield data


def turn_metadata(omitted, reason, history_context, usage=None):
    fields = {"omitted_history_turns": omitted}
    if reason == "length":
        fields["finish_reason"] = reason
    if history_context is not None:
        fields["history_context"] = history_context
    if usage is not None:
        fields["usage"] = usage
    return fields


async def answer_fragments(upstream):
    finished = False
    async for data in sse_data(upstream):
        if data == b"[DONE]":
            if finished:
                return
            raise ValueError("missing finish reason")
        event = json.loads(data)
        if not isinstance(event, dict) or "error" in event:
            raise ValueError("invalid chunk")
        choices = event.get("choices")
        if choices == [] and "usage" in event:
            if finished:
                yield None, None, token_usage(event["usage"])
            continue
        if not isinstance(choices, list) or len(choices) != 1 or finished:
            raise ValueError("unexpected choices")
        choice = choices[0]
        delta = choice["delta"]
        text = delta.get("content")
        if text is not None and not isinstance(text, str):
            raise ValueError("invalid content")
        reason = choice.get("finish_reason")
        if reason is not None:
            if reason not in ("stop", "length"):
                raise ValueError("incomplete answer")
            finished = True
        yield text, reason, token_usage(event.get("usage")) if finished else None
    raise ValueError("missing end of stream")


async def stream_turn(upstream, save, omitted, *, history_context=None, persist=asyncio.to_thread):
    parts = []
    finish_reason = None
    usage = None
    try:
        async for text, reason, measured in answer_fragments(upstream):
            if measured is not None:
                usage = measured
            if reason is not None:
                finish_reason = reason
            if text:
                parts.append(text)
                yield frame("delta", text=text)
        answer = "".join(parts)
        if not answer.strip():
            raise ValueError("empty answer")
    except (httpx.TransportError, ValueError, AttributeError, TypeError, KeyError):
        yield frame("error", detail="模型回复中断，请重试此问题。")
        return
    try:
        if usage is None:
            await persist(save, answer, finish_reason)
        else:
            await persist(save, answer, finish_reason, usage)
    except sqlite3.Error as exc:
        if database_busy(exc):
            yield frame("error", detail="数据库正忙，回答尚未保存，可用原请求键重试。", code="database_busy")
            return
        logging.getLogger(__name__).exception("会话回答写入失败")
        yield frame("error", detail="回答保存失败，请重试此问题。")
        return
    yield frame("done", **turn_metadata(omitted, finish_reason, history_context, usage))


def replay_turn(answer, omitted, finish_reason=None, history_context=None, usage=None):
    return StreamingResponse(iter((frame("delta", text=answer),
                                   frame("done", **turn_metadata(omitted, finish_reason, history_context, usage)))),
                             media_type=NDJSON, headers={"Cache-Control": "no-store"})
