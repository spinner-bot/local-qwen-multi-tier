"""Validate an exported memory file before comparing it with the destination workspace."""
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from ijson import JSONError
from ijson.backends.python import basic_parse


class InvalidMemoryFile(ValueError):
    pass


def memory_rows(events):
    for event, _ in events:
        if event == "end_array":
            return
        if event != "start_map":
            raise InvalidMemoryFile("记忆条目必须是对象")
        fields = {}
        for event, name in events:
            if event == "end_map":
                break
            if event != "map_key" or name not in ("project", "key", "value") or name in fields:
                raise InvalidMemoryFile("记忆条目含未知或重复字段")
            kind, text = next(events)
            if kind != "string":
                raise InvalidMemoryFile("项目、名称和内容必须是字符串")
            fields[name] = text
        if set(fields) != {"project", "key", "value"}:
            raise InvalidMemoryFile("记忆条目缺少项目、名称或内容")
        project, key, value = fields["project"], fields["key"], fields["value"]
        if (len(project) > 80 or project != project.strip() or not 1 <= len(key) <= 100
                or key != key.strip() or not 1 <= len(value) <= 2000 or not value.strip()):
            raise InvalidMemoryFile("记忆项目、名称或内容超出允许范围")
        yield project, key, value
    raise InvalidMemoryFile("记忆列表不完整")


def read_memory_file(source, db):
    if source.read(3) != b"\xef\xbb\xbf":
        source.seek(0)
    events = iter(basic_parse(source))
    if next(events)[0] != "start_map":
        raise InvalidMemoryFile("需要第 1 版记忆 JSON 文件")
    seen = set()
    for event, name in events:
        if event == "end_map":
            break
        if event != "map_key" or name in seen:
            raise InvalidMemoryFile("记忆文件含重复或无效字段")
        seen.add(name)
        kind, value = next(events)
        if name == "format" and kind == "string" and value == "local-qwen-memories":
            continue
        if name == "schema_version" and kind == "number" and type(value) is int and value == 1:
            continue
        if name == "memories" and kind == "start_array":
            db.executemany("INSERT INTO items VALUES(?,?,?)", memory_rows(events))
        else:
            raise InvalidMemoryFile("文件格式、版本或字段无效")
    if seen != {"format", "schema_version", "memories"} or next(events, None) is not None:
        raise InvalidMemoryFile("需要完整的第 1 版记忆文件")


@contextmanager
def staged_memories(source):
    with tempfile.TemporaryDirectory(prefix="qwen-memory-import-") as folder:
        path = Path(folder) / "items.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE items(project TEXT, key TEXT, value TEXT NOT NULL, "
                       "PRIMARY KEY(project,key)) WITHOUT ROWID")
            try:
                read_memory_file(source, db)
            except sqlite3.IntegrityError:
                raise InvalidMemoryFile("同一范围内存在重复的记忆名称") from None
            except (JSONError, UnicodeError, StopIteration, RuntimeError, OverflowError) as exc:
                raise InvalidMemoryFile("文件不是完整的 UTF-8 记忆 JSON") from exc
        yield path
