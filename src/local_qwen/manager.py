"""Local management commands."""
import argparse
import sqlite3
import zipfile
from pathlib import Path

from .accounts import Accounts, manager_root
from .backup import backup, restore


def main():
    parser = argparse.ArgumentParser(description="本地 Qwen 管理系统")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in [("issue", "创建用户并签发令牌"), ("rotate", "换发令牌"),
                            ("revoke", "撤销访问权限")]:
        commands.add_parser(name, help=help_text).add_argument("user")
    commands.add_parser("users", help="列出用户、授权模型与并发额度")
    access = commands.add_parser("access", help="设置用户可用模型与并发额度")
    access.add_argument("user")
    access.add_argument("--models", help="逗号分隔模型列表，或 all / none")
    access.add_argument("--limit", type=int, help="1 到 32")
    snapshot = commands.add_parser("backup", help="把账号配置、会话和记忆备份到新文件")
    snapshot.add_argument("archive", type=Path)
    recover = commands.add_parser("restore", help="校验备份并恢复到新的私有工作区")
    recover.add_argument("archive", type=Path)
    recover.add_argument("--into", type=Path, required=True, help="用于创建新工作区的父目录")
    serve = commands.add_parser("serve", help="启动本地管理网关")
    serve.add_argument("--port", type=int, default=8120)
    serve.add_argument("--backend-port", type=int, default=8129)
    serve.add_argument("--idle-seconds", type=int, default=60)
    args = parser.parse_args()
    if args.command == "serve":
        import uvicorn
        from .gateway import create_app
        if (not 1 <= args.port <= 65535 or not 1 <= args.backend_port <= 65535
                or args.port == args.backend_port or args.idle_seconds < 0):
            parser.error("请指定不同的有效端口和非负空闲秒数")
        app = create_app(idle=args.idle_seconds, backend_port=args.backend_port)
        uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False,
                    proxy_headers=False, limit_concurrency=128)
        return
    try:
        if args.command == "backup":
            print(backup(manager_root(), args.archive).resolve())
            return
        if args.command == "restore":
            print(restore(args.archive, args.into).resolve())
            return
        accounts = Accounts()
        if args.command == "users":
            for user in accounts.list_users():
                models = user["models"]
                print(user["name"], "启用" if user["enabled"] else "已撤销",
                      "all" if models is None else ",".join(models) or "none",
                      user["concurrency"], sep="\t")
        elif args.command == "access":
            accounts.configure(args.user, models=args.models, limit=args.limit)
        elif args.command == "revoke":
            if not accounts.revoke(args.user):
                parser.exit(1, "用户没有有效令牌\n")
        else:
            print(accounts.issue(args.user, rotate=args.command == "rotate"))
    except (ValueError, OSError, sqlite3.Error, zipfile.BadZipFile) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
