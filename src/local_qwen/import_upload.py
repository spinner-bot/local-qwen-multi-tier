"""Receive authenticated JSON archive uploads without buffering their bodies in memory."""
import hashlib
import tempfile
from contextlib import asynccontextmanager

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect


def validate_upload(request, limit, kind):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, f"请选择工作台导出的 JSON {kind}文件")
    detail = f"{kind}导入超过服务器的 {limit} 字节上限"
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdigit() or len(length) > 20:
            raise HTTPException(400, "无效的文件长度")
        if int(length) > limit:
            raise HTTPException(413, detail)
    return detail


@asynccontextmanager
async def received_upload(request, limit, detail):
    with tempfile.TemporaryFile() as source:
        digest = hashlib.sha256()
        size = 0
        try:
            async for block in request.stream():
                size += len(block)
                if size > limit:
                    raise HTTPException(413, detail)
                if block:
                    digest.update(block)
                    await run_in_threadpool(source.write, block)
        except ClientDisconnect:
            raise HTTPException(400, "导入连接已断开") from None
        source.seek(0)
        yield source, digest.hexdigest()
