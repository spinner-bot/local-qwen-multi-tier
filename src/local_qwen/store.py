from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import uuid
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from itertools import chain
from pathlib import Path
from typing import Iterator

from .memory_restore import compare_memories, commit_memories
from .usage import record_completion, usage_report
from .workspace_schema import OBJECTS, ensure_workspace_schema


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def database_busy(error: sqlite3.Error) -> bool:
    return (getattr(error, "sqlite_errorcode", 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def readonly(path: Path, *, timeout: float = 5) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)


def preview_memory_import(path, staged, owner, digest):
    """Inspect a committed workspace without creating or migrating it just to preview."""
    try:
        path.stat()
    except FileNotFoundError:
        connection = sqlite3.connect(":memory:")
    else:
        connection = readonly(path)
    with closing(connection) as db:
        db.execute("ATTACH DATABASE ? AS incoming", (str(staged),))
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
        for name in ("memories", "project_memories"):
            if name not in tables:
                db.execute(OBJECTS[name].replace("CREATE TABLE", "CREATE TEMP TABLE", 1))
        return compare_memories(db, owner, digest)


def read_session_head(db, session_id):
    row = db.execute(
        """SELECT s.id, s.title,
                  COALESCE((SELECT MAX(id) FROM messages WHERE session_id=s.id), 0) AS latest_id
           FROM sessions AS s WHERE s.id=?""", (session_id,)
    ).fetchone()
    return dict(row) if row else None


def session_head(path: Path, session_id: str) -> dict | None:
    if not path.is_file():
        return None
    with closing(readonly(path)) as db:
        db.row_factory = sqlite3.Row
        return read_session_head(db, session_id)


def recent_messages(db, session_id, limit, max_chars=None):
    if max_chars is None:
        rows = db.execute("SELECT role,content FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ?",
                          (session_id, limit))
    else:
        # SQLite can read the BLOB byte length without materializing a very large TEXT field.
        rows = db.execute("""SELECT role,CASE WHEN length(CAST(content AS BLOB)) <= ? THEN content END AS content
                             FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ?""",
                          (4 * max_chars, session_id, limit))
    return [dict(row) for row in reversed(rows.fetchall())]


def public_message(row):
    result = {name: value for name, value in dict(row).items() if value is not None}
    if "history_total_turns" in result:
        result["history_context"] = {"total_turns": result.pop("history_total_turns"),
                                     "included_turns": result.pop("history_included_turns")}
    if "prompt_tokens" in result:
        prompt = result.pop("prompt_tokens")
        completion = result.pop("completion_tokens")
        result["usage"] = {"prompt_tokens":prompt, "completion_tokens":completion, "total_tokens":prompt+completion}
    return result


class TitleChanged(ValueError):
    def __init__(self, current):
        super().__init__("会话标题已更改，请核对当前标题")
        self.current = current


class SessionChanged(ValueError):
    def __init__(self, head):
        super().__init__("会话已有变化，请核对最新标题和消息后再删除")
        self.head = head


class ForkConflict(ValueError):
    pass


class ForkDeleted(ValueError):
    pass


class ImportConflict(ValueError):
    pass


class ImportDeleted(ValueError):
    pass


class MemoryChanged(ValueError):
    pass


class MemoryFull(ValueError):
    pass


def memory_revision(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def check_memory_write(db, key, project, expected, limit=None):
    if expected is None and limit is None:
        return
    db.execute("BEGIN IMMEDIATE")
    table = "project_memories" if project else "memories"
    scope = "project=? AND " if project else ""
    params = (project,) if project else ()
    row = db.execute(f"SELECT value FROM {table} WHERE {scope}key=?", (*params, key)).fetchone()
    if expected is not None:
        current = memory_revision(row["value"]) if row else "absent"
        if expected != current:
            raise MemoryChanged("此记忆已在其他终端更改，请核对当前内容")
    if row is None and limit is not None:
        where = " WHERE project=?" if project else ""
        count = db.execute(f"SELECT count(*) FROM {table}{where}", params).fetchone()[0]
        if count >= limit:
            raise MemoryFull(f"此范围已保存 {limit} 条记忆")


class ConversationStore:
    """SQLite-backed chat history and explicitly saved local memories."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDONLY | os.O_CREAT, 0o600)
        try:
            if stat.S_IMODE(os.fstat(fd).st_mode) != 0o600:
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self._connect() as db:
            ensure_workspace_schema(db)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def create_session(self, tier: str, project: str = "") -> str:
        session_id = uuid.uuid4().hex[:12]
        now = _now()
        with self._connect() as db:
            db.execute(
                "INSERT INTO sessions(id, tier, created_at, updated_at, project) VALUES (?, ?, ?, ?, ?)",
                (session_id, tier.lower(), now, now, project),
            )
        return session_id

    def fork_session(self, source_id: str, tier: str, request_key: str = "") -> tuple[dict, bool] | None:
        """Create an independent committed snapshot, or return the branch from a prior request."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if request_key:
                receipt = db.execute("SELECT tier, branch_id FROM fork_receipts WHERE source_id=? AND request_key=?",
                                     (source_id, request_key)).fetchone()
                if receipt:
                    if receipt["tier"] != tier:
                        raise ForkConflict("这个分支请求键已用于其他模型")
                    if receipt["branch_id"] is None:
                        raise ForkDeleted("此请求创建的分支已删除")
                    row = db.execute("SELECT * FROM sessions WHERE id=?", (receipt["branch_id"],)).fetchone()
                    return dict(row), False

            branch_id = uuid.uuid4().hex[:12]
            now = _now()
            created = db.execute(
                """INSERT INTO sessions(id,tier,title,project,created_at,updated_at)
                   SELECT ?,?,title,project,?,? FROM sessions WHERE id=?""",
                (branch_id, tier, now, now, source_id),
            )
            if not created.rowcount:
                return None
            db.execute("""INSERT INTO messages(session_id,role,content,created_at,finish_reason,
                                             history_total_turns,history_included_turns,prompt_tokens,completion_tokens,origin_tier)
                          SELECT ?,m.role,m.content,m.created_at,m.finish_reason,
                                 m.history_total_turns,m.history_included_turns,m.prompt_tokens,m.completion_tokens,
                                 CASE WHEN m.role='assistant' THEN COALESCE(m.origin_tier,s.tier) END
                          FROM messages m JOIN sessions s ON s.id=m.session_id
                          WHERE m.session_id=? ORDER BY m.id""", (branch_id, source_id))
            if request_key:
                db.execute("INSERT INTO fork_receipts(source_id,request_key,tier,branch_id) VALUES (?,?,?,?)",
                           (source_id, request_key, tier, branch_id))
            row = db.execute("SELECT * FROM sessions WHERE id=?", (branch_id,)).fetchone()
            return dict(row), True

    def import_session(self, meta, rows, tier: str, digest: str, request_key: str):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if request_key:
                receipt = db.execute("SELECT * FROM import_receipts WHERE request_key=?", (request_key,)).fetchone()
                if receipt:
                    if (receipt["digest"], receipt["tier"]) != (digest, tier):
                        raise ImportConflict("这个导入请求键已用于其他文件或模型")
                    if receipt["session_id"] is None:
                        raise ImportDeleted("这个请求导入的会话已删除")
                    result = db.execute("SELECT * FROM sessions WHERE id=?", (receipt["session_id"],)).fetchone()
                    return dict(result), False

            sid = uuid.uuid4().hex[:12]
            db.execute("""INSERT INTO sessions(id,tier,title,project,created_at,updated_at) VALUES (?,?,?,?,?,?)""",
                       (sid, tier, meta.title, meta.project, meta.created_at, meta.updated_at))
            source = meta.tier if meta.tier != tier else None
            db.executemany("""INSERT INTO messages(session_id,role,content,created_at,origin_tier,finish_reason,
                              history_total_turns,history_included_turns) VALUES (?,?,?,?,?,?,?,?)""",
                           ((sid, role, content, stamp, origin or (source if role == "assistant" else None),
                             reason, total, included) for role, content, stamp, origin, reason, total, included in rows))
            if request_key:
                db.execute("INSERT INTO import_receipts(request_key,digest,tier,session_id) VALUES (?,?,?,?)",
                           (request_key,digest,tier,sid))
            result = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        return dict(result), True

    def session(self, session_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return dict(row) if row else None

    def rename_session(self, session_id: str, title: str, expected: str) -> dict | None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT title FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                return None
            if row["title"] != title:
                if row["title"] != expected:
                    raise TitleChanged(row["title"])
                db.execute("UPDATE sessions SET title=? WHERE id=?", (title, session_id))
        return {"id": session_id, "title": title}

    def projects(self, limit: int, after: str | None = None) -> list[dict]:
        where = "WHERE project > :after" if after is not None else ""
        with self._connect() as db:
            rows = db.execute(f"""SELECT project,COUNT(*) AS session_count FROM sessions {where}
                                  GROUP BY project ORDER BY project LIMIT :limit""",
                              {"after": after, "limit": limit})
            return [dict(row) for row in rows]

    def list_sessions(self, limit: int = 20, offset: int = 0, project: str | None = None) -> list[dict]:
        return self.search_sessions("", limit, offset, project)

    def search_sessions(self, query: str, limit: int, offset: int, project: str | None = None) -> list[dict]:
        query = query.strip()
        # Only fixed SQL fragments are combined. Bind every user-supplied value.
        fields = ["s.*", "(SELECT count(*) FROM messages WHERE session_id=s.id) AS message_count"]
        conditions = []
        join = ""
        if project is not None:
            conditions.append("s.project = :project")
        if query:
            fields += ["hit.id AS match_id",
                       """substr(hit.content, max(1, instr(lower(hit.content), lower(:q)) - 20),
                                 length(:q) + 60) AS match_excerpt"""]
            join = """LEFT JOIN messages AS hit ON hit.id = (
                          SELECT m.id FROM messages AS m
                          WHERE m.session_id=s.id AND instr(lower(m.content), lower(:q)) > 0
                          ORDER BY m.id DESC LIMIT 1)"""
            conditions.append("""(instr(lower(s.title), lower(:q)) > 0
                                OR instr(lower(s.project), lower(:q)) > 0 OR hit.id IS NOT NULL)""")
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        with self._connect() as db:
            rows = db.execute(f"""SELECT {", ".join(fields)} FROM sessions AS s {join} {where}
                                  ORDER BY s.updated_at DESC, s.rowid DESC LIMIT :limit OFFSET :offset""",
                              {"project":project, "q":query, "limit":limit, "offset":offset})
            return [dict(row) for row in rows]

    def receipt(self, session_id: str, request_key: str):
        with self._connect() as db:
            row = db.execute("""SELECT r.fingerprint, r.omitted_turns, m.content, m.finish_reason, m.prompt_tokens, m.completion_tokens,
                m.history_total_turns, m.history_included_turns FROM turn_receipts r
                JOIN messages m ON m.id=r.answer_id WHERE r.session_id=? AND r.request_key=?""", (session_id, request_key)).fetchone()
        return public_message(row) if row else None

    def append_turn(self, session_id: str, user_text: str, assistant_text: str,
                    *, request_key: str = "", fingerprint: str = "", omitted_turns: int = 0,
                    finish_reason: str | None = None, history_context: dict[str, int] | None = None,
                    usage_model: str | None = None, usage: dict | None = None) -> None:
        now = _now()
        total = history_context["total_turns"] if history_context is not None else None
        included = history_context["included_turns"] if history_context is not None else None
        with self._connect() as db:
            updated = db.execute("""UPDATE sessions
                                    SET title=CASE WHEN title='' THEN ? ELSE title END, updated_at=?
                                    WHERE id=?""", (" ".join(user_text.split())[:100], now, session_id))
            if not updated.rowcount:
                raise KeyError(f"unknown conversation session {session_id}")
            db.executemany(
                """INSERT INTO messages(session_id, role, content, created_at, finish_reason,
                                        history_total_turns, history_included_turns, prompt_tokens, completion_tokens)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (session_id, "user", user_text, now, None, None, None, None, None),
                    (session_id, "assistant", assistant_text, now, finish_reason, total, included,
                     usage["prompt_tokens"] if usage else None, usage["completion_tokens"] if usage else None),
                ],
            )
            if request_key:
                db.execute("""INSERT INTO turn_receipts(session_id,request_key,fingerprint,answer_id,omitted_turns)
                    VALUES (?,?,?,last_insert_rowid(),?)""", (session_id, request_key, fingerprint, omitted_turns))

            if usage_model is not None:
                record_completion(db, now[:10], usage_model, "workspace", usage)

    def record_api_completion(self, model: str, usage: dict | None):
        with self._connect() as db:
            record_completion(db, _now()[:10], model, "api", usage)

    def personal_usage(self, days: int, through: date | None = None):
        with self._connect() as db:
            return usage_report(db, through or datetime.now(timezone.utc).date(), days)

    def history(self, session_id: str, limit: int = 40) -> list[dict[str, str]]:
        with self._connect() as db:
            return recent_messages(db, session_id, limit)

    def history_for_turn(self, session_id: str, max_chars=None):
        """Read the newest representable suffix and the total from a single snapshot."""
        with self._connect() as db:
            db.execute("BEGIN")
            rows = recent_messages(db, session_id, 40, max_chars)
            count = len(rows)
            if count == 40:
                count = db.execute("SELECT COUNT(*) FROM messages WHERE session_id=?", (session_id,)).fetchone()[0]
        if max_chars is not None:
            for index in range(len(rows) - 1, -1, -1):
                content = rows[index]["content"]
                if content is None or len(content) > max_chars:
                    rows = rows[(index // 2 + 1) * 2:]
                    break
        return rows, count // 2

    def messages_after(self, session_id: str, after: int, limit: int) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("""SELECT id, role, content, created_at, origin_tier, finish_reason, prompt_tokens, completion_tokens,
                                     history_total_turns, history_included_turns FROM messages
                WHERE session_id=? AND id>? ORDER BY id LIMIT ?""",
                (session_id, after, limit)).fetchall()
        return [public_message(row) for row in rows]

    def history_page(self, session_id: str, limit: int, *, before=None, after=None, through=None):
        """Read metadata, an indexed message window and its boundaries in one snapshot."""
        bounds = [(operator, value) for operator, value in (("<", before), (">", after), ("<=", through))
                  if value is not None]
        if len(bounds) > 1:
            raise ValueError("每次只能指定一个历史游标")
        with self._connect() as db:
            db.execute("BEGIN")
            session = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if session is None:
                return None
            predicate = "session_id=?"
            params = [session_id]
            if bounds:
                operator, cursor = bounds[0]
                if not db.execute("SELECT 1 FROM messages WHERE session_id=? AND id=?",
                                  (session_id, cursor)).fetchone():
                    return None
                predicate += f" AND id {operator} ?"
                params.append(cursor)
            order = "ASC" if after is not None else "DESC"
            rows = db.execute("SELECT id,role,content,created_at,origin_tier,finish_reason,prompt_tokens,completion_tokens,"
                              f"history_total_turns,history_included_turns FROM messages WHERE {predicate} "
                              f"ORDER BY id {order} LIMIT ?", [*params, limit]).fetchall()
            if after is None:
                rows.reverse()
            if rows:
                older, newer = db.execute(
                    """SELECT EXISTS(SELECT 1 FROM messages WHERE session_id=? AND id<?),
                              EXISTS(SELECT 1 FROM messages WHERE session_id=? AND id>?)""",
                    (session_id, rows[0]["id"], session_id, rows[-1]["id"])).fetchone()
            else:
                older, newer = after is not None, before is not None
        return {**dict(session), "messages": [public_message(row) for row in rows],
                "has_older": bool(older), "has_newer": bool(newer)}

    @contextmanager
    def transcript(self, session_id: str):
        """Iterate the selected session and its committed messages at one read snapshot."""
        with closing(readonly(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            meta = db.execute("SELECT id, tier, title, project, created_at, updated_at "
                              "FROM sessions WHERE id=?", (session_id,)).fetchone()
            if meta is None:
                yield None
                return
            rows = db.execute("SELECT id, role, content, created_at, origin_tier, finish_reason, "
                              "history_total_turns, history_included_turns FROM messages WHERE session_id=? ORDER BY id", (session_id,))
            yield dict(meta), map(public_message, rows)

    def delete_session(self, session_id: str, expected: tuple[str, int] | None = None) -> bool:
        with self._connect() as db:
            if expected is not None:
                db.execute("BEGIN IMMEDIATE")
                head = read_session_head(db, session_id)
                if head is None:
                    return False
                if (head["title"], head["latest_id"]) != expected:
                    raise SessionChanged(head)
            return bool(db.execute("DELETE FROM sessions WHERE id=?", (session_id,)).rowcount)

    def clear_history(self, session_id: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            db.execute("UPDATE sessions SET title = '', updated_at = ? WHERE id = ?", (_now(), session_id))

    def remember(self, key: str, value: str, project: str = "", *, expected=None, limit=None) -> None:
        key, value = key.strip(), value.strip()
        if not key or not value:
            raise ValueError("memory key and value must both be non-empty")
        now = _now()
        with self._connect() as db:
            check_memory_write(db, key, project, expected, limit)
            if project:
                db.execute("""INSERT INTO project_memories VALUES (?,?,?)
                    ON CONFLICT(project,key) DO UPDATE SET value=excluded.value""",
                    (project, key, value))
                return
            db.execute(
                """INSERT INTO memories(key, value, created_at, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                (key, value, now, now),
            )

    def forget(self, key: str, project: str = "", *, expected=None) -> bool:
        key = key.strip()
        with self._connect() as db:
            check_memory_write(db, key, project, expected)
            if project:
                return bool(db.execute("DELETE FROM project_memories WHERE project=? AND key=?",
                                       (project, key)).rowcount)
            cursor = db.execute("DELETE FROM memories WHERE key = ?", (key,))
        return cursor.rowcount > 0

    def restore_memories(self, staged, owner, digest, expected, request_key, authorize):
        with self._connect() as db:
            db.execute("ATTACH DATABASE ? AS incoming", (str(staged),))
            return commit_memories(db, owner, digest, expected, request_key, _now(), authorize)

    @contextmanager
    def memory_snapshot(self):
        """Iterate all explicit memories in one committed snapshot, including projects without sessions."""
        with closing(readonly(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            personal = db.execute("SELECT '' AS project, key, value FROM memories ORDER BY key")
            projects = db.execute("SELECT project, key, value FROM project_memories ORDER BY project, key")
            yield map(dict, chain(personal, projects))

    def memory_scopes(self, query: str, after: str | None, limit: int) -> dict:
        """Page through nonempty memory scopes without reading memory values or conversation rows."""
        scopes = []
        with self._connect() as db:
            db.execute("BEGIN")
            if after is None and query in "个人":
                count = db.execute("SELECT count(*) FROM memories").fetchone()[0]
                if count:
                    scopes.append({"project": "", "memory_count": count})
            rows = db.execute("""SELECT project, count(*) AS memory_count FROM project_memories
                                 WHERE project > ? AND instr(project, ?) > 0
                                 GROUP BY project ORDER BY project LIMIT ?""",
                              (after or "", query, limit + 1 - len(scopes)))
            scopes.extend(dict(row) for row in rows)
        return {"scopes": scopes[:limit], "next_after": scopes[limit-1]["project"] if len(scopes) > limit else None}

    def memories(self, project: str = "") -> list[dict[str, str]]:
        with self._connect() as db:
            if project:
                rows = db.execute("SELECT key,value FROM project_memories WHERE project=? ORDER BY key",
                                  (project,)).fetchall()
            else:
                rows = db.execute("SELECT key, value FROM memories ORDER BY key COLLATE NOCASE").fetchall()
        return [{"key": row["key"], "value": row["value"]} for row in rows]
