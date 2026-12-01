"""Streaming resources and the committed-turn protocol used by the workbench."""
import asyncio
import json
import logging
import re
import sqlite3

import httpx
from starlette.responses import StreamingResponse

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


async def sse_lines(upstream):
    # Event streams use CR, LF or CRLF. Other Unicode line separators are answer text.
    pending = ""
    after_cr = False
    async for chunk in upstream.aiter_text():
        if not chunk:
            continue
        if after_cr and chunk.startswith("\n"):
            chunk = chunk[1:]
        after_cr = chunk.endswith("\r")
        lines = re.split(r"\r\n|\r|\n", chunk)
        pending += lines[0]
        for line in lines[1:]:
            yield pending
            pending = line
    if pending:
        yield pending


async def sse_data(upstream):
    fields = []
    async for line in sse_lines(upstream):
        if not line:
            if fields:
                yield "\n".join(fields)
                fields.clear()
        elif line == "data" or line.startswith("data:"):
            fields.append(line[5:].removeprefix(" "))
    # A partial event at EOF has no terminating blank line.


def turn_metadata(omitted, reason, history_context):
    fields = {"omitted_history_turns": omitted}
    if reason == "length":
        fields["finish_reason"] = reason
    if history_context is not None:
        fields["history_context"] = history_context
    return fields


async def answer_fragments(upstream):
    finished = False
    async for data in sse_data(upstream):
        if data == "[DONE]":
            if finished:
                return
            raise ValueError("missing finish reason")
        event = json.loads(data)
        if not isinstance(event, dict) or "error" in event:
            raise ValueError("invalid chunk")
        choices = event.get("choices")
        if choices == [] and "usage" in event:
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
        yield text, reason
    raise ValueError("missing end of stream")


async def stream_turn(upstream, save, omitted, *, history_context=None, persist=asyncio.to_thread):
    parts = []
    finish_reason = None
    try:
        async for text, reason in answer_fragments(upstream):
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
        await persist(save, answer, finish_reason)
    except sqlite3.Error as exc:
        if database_busy(exc):
            yield frame("error", detail="数据库正忙，回答尚未保存，可用原请求键重试。", code="database_busy")
            return
        logging.getLogger(__name__).exception("会话回答写入失败")
        yield frame("error", detail="回答保存失败，请重试此问题。")
        return
    yield frame("done", **turn_metadata(omitted, finish_reason, history_context))


def replay_turn(answer, omitted, finish_reason=None, history_context=None):
    return StreamingResponse(iter((frame("delta", text=answer),
                                   frame("done", **turn_metadata(omitted, finish_reason, history_context)))),
                             media_type=NDJSON, headers={"Cache-Control": "no-store"})
