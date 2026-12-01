"""Local administrator credentials and private workspaces for the manager."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .config import load_tiers, run_dir
from .store import ConversationStore


def manager_root() -> Path:
    return Path(os.environ.get("QWEN_MANAGER_HOME", run_dir() / "manager"))


def valid_username(name) -> bool:
    return isinstance(name, str) and re.fullmatch(r"[\w.-]{1,64}", name) is not None and name not in (".", "..")


def workspace_path(root: Path, account_id: str) -> Path:
    if not isinstance(account_id, str) or not re.fullmatch("[a-f0-9]{32}", account_id):
        raise ValueError("用户 ID 无效")
    return root / "users" / account_id / "chat.sqlite3"


@dataclass(frozen=True)
class Account:
    id: str
    name: str
    models: tuple[str, ...] | None = None
    concurrency: int = 4
    device: str | None = None

    def permits(self, tier: str) -> bool:
        return self.models is None or tier in self.models


class Accounts:
    def __init__(self, root: Path | None = None):
        self.root = root or manager_root()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        self.path = self.root / "accounts.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL,
                digest TEXT UNIQUE)""")
            db.execute("""CREATE TABLE IF NOT EXISTS policies (
                account_id TEXT PRIMARY KEY, models TEXT, concurrency INTEGER NOT NULL DEFAULT 4)""")
            db.execute("""CREATE TABLE IF NOT EXISTS device_tokens (
                account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                label TEXT NOT NULL, digest TEXT UNIQUE, PRIMARY KEY(account_id,label))""")
            # Also applies to legacy administrator commands updating the primary credential directly.
            db.execute("""CREATE TRIGGER IF NOT EXISTS invalidate_device_tokens
                AFTER UPDATE OF digest ON accounts WHEN OLD.digest IS NOT NEW.digest
                BEGIN UPDATE device_tokens SET digest=NULL WHERE account_id=NEW.id AND digest IS NOT NULL; END""")
        self.path.chmod(0o600)

    def issue(self, name: str, *, rotate: bool = False) -> str:
        if not valid_username(name):
            raise ValueError("用户名限 1–64 个字母、数字、下划线、点或连字符")
        token = "qw_" + secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        with closing(sqlite3.connect(self.path)) as db, db:
            if rotate:
                if not db.execute("UPDATE accounts SET digest=? WHERE name=?", (digest, name)).rowcount:
                    raise ValueError("用户不存在")
            else:
                try:
                    db.execute("INSERT INTO accounts VALUES (?,?,?)", (uuid4().hex, name, digest))
                except sqlite3.IntegrityError as exc:
                    raise ValueError("用户已存在，可使用 rotate 换发令牌") from exc
        return token

    def revoke(self, name: str) -> bool:
        with closing(sqlite3.connect(self.path)) as db, db:
            return bool(db.execute("UPDATE accounts SET digest=NULL WHERE name=? AND digest IS NOT NULL",
                                   (name,)).rowcount)

    def issue_device(self, name: str, label: str, *, rotate: bool = False) -> str:
        if label != label.strip() or not re.fullmatch(r"[\w .-]{1,64}", label):
            raise ValueError("设备名限 1–64 个字母、数字、点、连字符、下划线或内部空格")
        token = "qwd_" + secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM accounts WHERE name=? AND digest IS NOT NULL", (name,)).fetchone()
            if row is None:
                raise ValueError("用户不存在或已撤销，请先启用账号")
            if rotate:
                changed = db.execute("UPDATE device_tokens SET digest=? WHERE account_id=? AND label=?",
                                     (digest, row[0], label))
                if not changed.rowcount:
                    raise ValueError("设备不存在")
            else:
                created = db.execute("""INSERT INTO device_tokens(account_id,label,digest) VALUES (?,?,?)
                                        ON CONFLICT(account_id,label) DO NOTHING""", (row[0], label, digest))
                if not created.rowcount:
                    raise ValueError("设备名已存在，可使用 device rotate 换发")
        return token

    def revoke_device(self, name: str, label: str) -> bool:
        with closing(sqlite3.connect(self.path)) as db, db:
            return bool(db.execute("""UPDATE device_tokens SET digest=NULL WHERE label=? AND digest IS NOT NULL
                                      AND account_id=(SELECT id FROM accounts WHERE name=?)""",
                                   (label, name)).rowcount)

    def list_devices(self, name: str):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""SELECT d.label, d.digest IS NOT NULL FROM accounts a
                                 LEFT JOIN device_tokens d ON d.account_id=a.id
                                 WHERE a.name=? ORDER BY d.label""", (name,)).fetchall()
        if not rows:
            raise ValueError("用户不存在")
        return [{"label":label, "enabled":bool(enabled)} for label,enabled in rows if label is not None]

    def lookup(self, token: str) -> Account | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("""SELECT a.id,a.name,p.models,COALESCE(p.concurrency,4),k.label
                FROM (SELECT id AS owner,NULL AS label FROM accounts WHERE digest=?
                      UNION ALL SELECT account_id,label FROM device_tokens WHERE digest=?) k
                JOIN accounts a ON a.id=k.owner LEFT JOIN policies p ON p.account_id=a.id
                WHERE a.digest IS NOT NULL""", (digest, digest)).fetchone()
        if row is None:
            return None
        return Account(row[0], row[1], tuple(json.loads(row[2])) if row[2] is not None else None, row[3], row[4])

    def configure(self, name: str, *, models: str | None = None, limit: int | None = None):
        if models is None and limit is None:
            raise ValueError("请指定模型列表或并发额度")
        if limit is not None and not 1 <= limit <= 32:
            raise ValueError("并发额度须在 1 到 32 之间")
        selection = None
        if models is not None and models != "all":
            names = [] if models == "none" else sorted(set(models.lower().split(",")))
            if set(names) - load_tiers().keys():
                raise ValueError("模型列表包含未知层级")
            selection = json.dumps(names)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM accounts WHERE name=?", (name,)).fetchone()
            if not row:
                raise ValueError("用户不存在")
            db.execute("INSERT OR IGNORE INTO policies(account_id) VALUES (?)", row)
            if models is not None:
                db.execute("UPDATE policies SET models=? WHERE account_id=?", (selection, row[0]))
            if limit is not None:
                db.execute("UPDATE policies SET concurrency=? WHERE account_id=?", (limit, row[0]))

    def list_users(self):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""SELECT a.name,a.digest IS NOT NULL,p.models,COALESCE(p.concurrency,4)
                FROM accounts a LEFT JOIN policies p ON p.account_id=a.id ORDER BY a.name""").fetchall()
        return [{"name":name,"enabled":bool(enabled),"models":json.loads(models) if models else None,
                 "concurrency":limit} for name,enabled,models,limit in rows]

    def workspace_path(self, account: Account) -> Path:
        return workspace_path(self.root, account.id)

    def workspace(self, account: Account) -> ConversationStore:
        return ConversationStore(self.workspace_path(account))
