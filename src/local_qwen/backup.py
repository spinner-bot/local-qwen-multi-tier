"""Local administrator snapshots of identities, permissions and private SQLite workspaces."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .store import readonly


ACCOUNTS = "accounts.sqlite3"
MANIFEST = "manifest.json"
FORMAT = "local-qwen-workspaces/1"


def check_database(path):
    with closing(readonly(path)) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite 数据库完整性检查失败")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("SQLite 数据库含无效引用")


def has_device_table(db):
    row = db.execute("""SELECT 1 FROM sqlite_master
                        WHERE type='table' AND name='device_tokens' COLLATE NOCASE""").fetchone()
    return row is not None


def account_ids(path):
    with closing(readonly(path)) as db:
        rows = db.execute("SELECT id, digest IS NOT NULL FROM accounts ORDER BY id").fetchall()
        if has_device_table(db) and db.execute("SELECT 1 FROM device_tokens WHERE digest IS NOT NULL LIMIT 1").fetchone():
            raise ValueError("备份包含仍可使用的设备凭据")
    if any(not isinstance(uid, str) or not re.fullmatch("[a-f0-9]{32}", uid) or has_token
           for uid, has_token in rows):
        raise ValueError("备份中的账号标识或令牌状态无效")
    return [uid for uid, _ in rows]


def member(uid):
    return "users/" + uid + "/chat.sqlite3"


def copy_database(source, target, *, clear_tokens=False):
    with closing(readonly(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst, pages=256, sleep=.025)
        dst.execute("PRAGMA journal_mode=DELETE")
        if clear_tokens:
            dst.execute("PRAGMA secure_delete=ON")
            with dst:
                dst.execute("UPDATE accounts SET digest=NULL")
                if has_device_table(dst):
                    dst.execute("UPDATE device_tokens SET digest=NULL WHERE digest IS NOT NULL")
            dst.execute("VACUUM")
    check_database(target)


def copy_and_hash(source, target):
    digest = hashlib.sha256()
    while data := source.read(1024 * 1024):
        target.write(data)
        digest.update(data)
    return digest.hexdigest()


def write_member(archive, name, path):
    with path.open("rb") as src, archive.open(name, "w", force_zip64=True) as dst:
        return copy_and_hash(src, dst)


def backup(root: Path, target: Path):
    if not (root / ACCOUNTS).is_file():
        raise ValueError("找不到管理工作区账号库")
    if os.path.lexists(target):
        raise ValueError("备份目标已存在")
    with tempfile.TemporaryDirectory(prefix=".qwen-backup-", dir=target.parent) as tmp:
        stage = Path(tmp)
        payload = stage / "backup.zip"
        with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            clean_accounts = stage / ACCOUNTS
            copy_database(root / ACCOUNTS, clean_accounts, clear_tokens=True)
            files = {ACCOUNTS: write_member(archive, ACCOUNTS, clean_accounts)}
            for uid in account_ids(clean_accounts):
                name = member(uid)
                source = root / name
                if not source.exists():
                    continue  # Newly issued accounts may have no workspace yet.
                snapshot = stage / "chat.sqlite3"
                copy_database(source, snapshot)
                files[name] = write_member(archive, name, snapshot)
                snapshot.unlink()
            info = {"format": FORMAT, "created_at": datetime.now(timezone.utc).isoformat(),
                    "files": files}
            archive.writestr(MANIFEST, json.dumps(info, sort_keys=True))
        payload.chmod(0o600)
        with payload.open("rb") as completed:
            os.fsync(completed.fileno())
        # Publish only after flushing the archive, without replacing a racing writer.
        os.link(payload, target)
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    return target


def read_manifest(archive):
    names = archive.namelist()
    if MANIFEST not in names or len(names) != len(set(names)):
        raise ValueError("备份缺少清单或存在重复成员")
    manifest = json.loads(archive.read(MANIFEST))
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise ValueError("无法识别的备份版本")
    files = manifest.get("files")
    if not isinstance(files, dict) or ACCOUNTS not in files or set(names) != set(files) | {MANIFEST}:
        raise ValueError("备份成员与清单不一致")
    for name, digest in files.items():
        if name != ACCOUNTS and not re.fullmatch(r"users/[a-f0-9]{32}/chat\.sqlite3", name):
            raise ValueError("工作区成员名称无效")
        if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("备份中的校验值无效")
    return files


def restore(archive_path: Path, parent: Path):
    with zipfile.ZipFile(archive_path) as archive:
        files = read_manifest(archive)
        root = Path(tempfile.mkdtemp(prefix="qwen-restored-", dir=parent))
        try:
            for name in sorted(files):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as src, path.open("xb") as dst:
                    actual = copy_and_hash(src, dst)
                if actual != files[name]:
                    raise ValueError("数据库 SHA-256 校验失败")
                path.chmod(0o600)
                check_database(path)
            allowed = {member(uid) for uid in account_ids(root / ACCOUNTS)}
            if set(files) - {ACCOUNTS} - allowed:
                raise ValueError("个人工作区没有对应账号")
        except BaseException:
            shutil.rmtree(root)
            raise
    return root
