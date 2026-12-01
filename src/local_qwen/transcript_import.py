"""Validate a v1 conversation export without loading the entire message array in memory."""
import sqlite3
from contextlib import closing, contextmanager
from typing import Annotated, Literal

import ijson
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class InvalidTranscript(ValueError):
    pass


class ArchiveObject(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Timestamp = Annotated[str, Field(min_length=1, max_length=100)]
TierName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")]
Counter = Annotated[int, Field(ge=0, le=2**63-1)]


class ArchiveSession(ArchiveObject):
    id: Annotated[str, Field(min_length=1, max_length=256)]
    tier: TierName
    title: Annotated[str, Field(max_length=100)]
    project: Annotated[str, Field(max_length=80)]
    created_at: Timestamp
    updated_at: Timestamp


class HistoryContext(ArchiveObject):
    total_turns: Counter
    included_turns: Counter


class ArchiveMessage(ArchiveObject):
    id: Annotated[int, Field(ge=1, le=2**63-1)]
    role: Literal["user","assistant"]
    content: Annotated[str, Field(min_length=1, max_length=200000)]
    created_at: Timestamp
    origin_tier: TierName | None = None
    finish_reason: Literal["length"] | None = None
    history_context: HistoryContext | None = None


def object_fields(events, model):
    values = {}
    for event, key in events:
        if event == "end_map":
            return values
        if event != "map_key" or key not in model.model_fields or key in values:
            raise InvalidTranscript("对象含未知或重复的字段")
        event, value = next(events)
        if event == "start_map" and model is ArchiveMessage and key == "history_context":
            value = object_fields(events, HistoryContext)
        elif event not in ("string", "number", "null", "boolean"):
            raise InvalidTranscript("导出字段的类型不正确")
        values[key] = value
    raise InvalidTranscript("导出对象不完整")


def message_rows(events):
    previous = 0
    expected = "user"
    for event, _ in events:
        if event == "end_array":
            if expected != "user":
                raise InvalidTranscript("导出含有未配对的问题")
            return
        if event != "start_map":
            raise InvalidTranscript("消息必须是对象")
        row = ArchiveMessage.model_validate(object_fields(events, ArchiveMessage))
        if row.id <= previous or row.role != expected:
            raise InvalidTranscript("消息编号应递增，问答应成对排列")
        scope = row.history_context
        if row.role == "user" and any(v is not None for v in (row.origin_tier, row.finish_reason, scope)):
            raise InvalidTranscript("用户消息含有助手专用字段")
        if scope and scope.included_turns > scope.total_turns:
            raise InvalidTranscript("带入的历史轮数超过总轮数")
        yield (row.role, row.content, row.created_at, row.origin_tier, row.finish_reason,
               scope.total_turns if scope else None, scope.included_turns if scope else None)
        previous = row.id
        expected = "assistant" if row.role == "user" else "user"
    raise InvalidTranscript("导出的消息数组不完整")


def read_archive(source, db):
    source.seek(0)
    if source.read(3) != b"\xef\xbb\xbf":
        source.seek(0)
    events = iter(ijson.basic_parse(source, use_float=True))
    if next(events)[0] != "start_map":
        raise InvalidTranscript("需要第 1 版会话 JSON 导出")
    seen = set()
    session = None
    for event, key in events:
        if event == "end_map":
            break
        if event != "map_key" or key in seen:
            raise InvalidTranscript("导出文件含重复或无效的字段")
        seen.add(key)
        event, value = next(events)
        if key == "schema_version" and event == "number" and type(value) is int and value == 1:
            continue
        if key == "session" and event == "start_map":
            session = ArchiveSession.model_validate(object_fields(events, ArchiveSession))
        elif key == "messages" and event == "start_array":
            db.executemany("INSERT INTO staged VALUES (?,?,?,?,?,?,?)", message_rows(events))
        else:
            raise InvalidTranscript("导出版本或顶层字段无效")
    if seen != {"schema_version","session","messages"} or next(events, None) is not None:
        raise InvalidTranscript("需要一份完整的第 1 版会话导出")
    return session


@contextmanager
def staged_transcript(source):
    with closing(sqlite3.connect("")) as staged:
        staged.execute("""CREATE TABLE staged(role,content,created_at,origin_tier,finish_reason,
                                              history_total_turns,history_included_turns)""")
        try:
            session = read_archive(source, staged)
        except ValidationError as exc:
            field = ".".join(map(str, exc.errors(include_input=False, include_url=False)[0]["loc"]))
            raise InvalidTranscript(f"导出字段无效：{field}") from None
        except (ijson.JSONError, StopIteration, UnicodeError, OverflowError) as exc:
            raise InvalidTranscript("文件不是完整的 UTF-8 会话 JSON") from exc
        staged.commit()
        yield session, staged.execute("SELECT * FROM staged ORDER BY rowid")
