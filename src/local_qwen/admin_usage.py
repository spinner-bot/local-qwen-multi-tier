"""Inspect existing accounts and committed usage ledgers without initializing a workspace."""
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

from .accounts import valid_username, workspace_path
from .store import database_busy, readonly
from .usage import add_counts, empty_totals, usage_period, usage_report


def account_roster(root, user):
    sql = "SELECT id, name, digest IS NOT NULL FROM accounts"
    params = ()
    if user is not None:
        sql += " WHERE name = ?"
        params = (user,)
    try:
        with closing(readonly(root / "accounts.sqlite3", timeout=1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            if db.execute("SELECT type FROM sqlite_master WHERE name='accounts'").fetchone() != ("table",):
                raise ValueError("账号注册表缺少账号表")
            rows = db.execute(sql + " ORDER BY name", params).fetchall()
    except (OSError, sqlite3.Error) as exc:
        raise ValueError("账号注册表不可读，请检查工作目录或稍后重试") from exc
    if any(not valid_username(name) for _, name, _ in rows):
        raise ValueError("账号注册表含无效用户名")
    if user is not None and not rows:
        raise ValueError("用户不存在")
    return rows


def ledger_state(db):
    # Only inspect the schema. A missing ledger in a post-upgrade database is unexpected.
    objects = {name: (kind, ddl or "") for name, kind, ddl in db.execute(
        "SELECT name,type,sql FROM sqlite_master WHERE name IN ('daily_usage','messages','sessions')"
    )}
    for kind, ddl in objects.values():
        if kind != "table" or ddl.upper().startswith("CREATE VIRTUAL TABLE"):
            raise ValueError("工作区表结构异常")
    if not {"sessions", "messages"} <= objects.keys():
        raise ValueError("工作区缺少会话表")
    if "daily_usage" in objects:
        return "ready"
    messages = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
    sessions = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
    if ({"id", "session_id", "role", "content", "created_at"} <= messages
            and {"id", "tier", "title", "created_at", "updated_at"} <= sessions
            and not messages.intersection(("prompt_tokens", "completion_tokens"))):
        return "legacy"
    raise ValueError("账本缺失或工作区结构无法识别")


def workspace_usage(root, account_id, through, days):
    try:
        path = workspace_path(root, account_id)
        try:
            path.stat()
        except FileNotFoundError:
            if path.is_symlink():
                raise ValueError("工作区链接失效")
            return {"state": "no_workspace"}
        with closing(readonly(path, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            state = ledger_state(db)
            if state == "legacy":
                return {"state": state}
            report = usage_report(db, through, days)
            return {"state": state, "totals": report["totals"], "by_model": report["by_model"]}
    except sqlite3.Error as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        if database_busy(exc):
            reason = "busy"
        elif code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_PERM, sqlite3.SQLITE_READONLY):
            reason = "cannot_read"
        else:
            reason = "invalid_workspace"
    except OSError:
        reason = "cannot_read"
    except ValueError:
        reason = "invalid_workspace"
    return {"state": "unavailable", "reason": reason}


def admin_usage(root: Path, days: int, through: date | None = None, user: str | None = None):
    through = through or datetime.now(timezone.utc).date()
    period = usage_period(through, days)
    coverage = dict.fromkeys(("ready", "no_workspace", "legacy", "unavailable"), 0)
    totals = empty_totals()
    groups = {}
    accounts = []
    for account_id, name, enabled in account_roster(root, user):
        result = workspace_usage(root, account_id, through, days)
        accounts.append({"name": name, "enabled": bool(enabled), **result})
        coverage[result["state"]] += 1
        if result["state"] == "ready":
            add_counts(totals, result["totals"])
            for item in result["by_model"]:
                key = (item["model"], item["source"])
                if key not in groups:
                    groups[key] = empty_totals()
                add_counts(groups[key], item)
    models = [{"model": model, "source": source, **groups[model, source]} for model, source in sorted(groups)]
    return {**period, "complete": coverage["unavailable"] == 0, "coverage": coverage,
            "totals": totals, "by_model": models, "accounts": accounts}
