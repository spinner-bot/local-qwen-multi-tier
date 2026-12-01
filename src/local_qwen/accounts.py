"""Local administrator credentials and private workspaces for the manager."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .config import run_dir
from .store import ConversationStore


@dataclass(frozen=True)
class Account:
    id: str
    name: str


class Accounts:
    def __init__(self, root: Path | None = None):
        self.root = root or Path(os.environ.get("QWEN_MANAGER_HOME", run_dir() / "manager"))
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        self.path = self.root / "accounts.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL,
                digest TEXT UNIQUE)""")
        self.path.chmod(0o600)

    def issue(self, name: str, *, rotate: bool = False) -> str:
        if not re.fullmatch(r"[\w.-]{1,64}", name) or name in (".", ".."):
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

    def lookup(self, token: str) -> Account | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT id,name FROM accounts WHERE digest=?", (digest,)).fetchone()
        return Account(*row) if row else None

    def workspace(self, account: Account) -> ConversationStore:
        if not re.fullmatch("[a-f0-9]{32}", account.id):
            raise ValueError("用户 ID 无效")
        return ConversationStore(self.root / "users" / account.id / "chat.sqlite3")
