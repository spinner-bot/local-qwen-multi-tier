"""Local management commands."""
import argparse
import json
import sqlite3
import zipfile
from datetime import date
from pathlib import Path

from .accounts import Accounts, manager_root
from .admin_usage import admin_usage
from .backup import backup, restore


def report_date(value):
    try:
        day = date.fromisoformat(value)
        if day.isoformat() == value:
            return day
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("截止日期使用 YYYY-MM-DD")


def print_usage(report):
    states = {"ready": "可统计", "no_workspace": "尚无工作区", "legacy": "旧版无账本", "unavailable": "读取失败"}
    reasons = {"busy": "数据库忙", "invalid_workspace": "工作区异常", "cannot_read": "无法读取"}
    print(f"UTC {report['from_date']} 至 {report['through_date']}")
    print("账号覆盖", "  ".join(f"{states[key]} {n}" for key, n in report["coverage"].items()))
    fields = ("requests", "reported_requests", "prompt_tokens", "completion_tokens", "total_tokens")
    header = ("完成次数", "有效回执", "输入 token", "输出 token", "合计 token")
    print("账号", "凭据状态", "工作区", *header, sep="\t")
    for row in report["accounts"]:
        state = states[row["state"]]
        if "reason" in row:
            state += f"（{reasons[row['reason']]}）"
        counts = [row["totals"][key] for key in fields] if "totals" in row else ["—"] * len(fields)
        print(row["name"], "启用" if row["enabled"] else "已撤销", state, *counts, sep="\t")
    if report["coverage"]["ready"]:
        print("可统计账号小计", "", "", *(report["totals"][key] for key in fields), sep="\t")
    else:
        print("本次范围内没有可统计的账号。")
    if report["by_model"]:
        print("模型", "入口", *header, sep="\t")
        for row in report["by_model"]:
            print(row["model"], row["source"], *(row[key] for key in fields), sep="\t")
    if not report["complete"]:
        print("部分账号读取失败，小计仅含可统计账号。")


def main():
    parser = argparse.ArgumentParser(description="本地 Qwen 管理系统")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in [("issue", "创建用户并签发令牌"), ("rotate", "换发令牌"),
                            ("revoke", "撤销访问权限")]:
        commands.add_parser(name, help=help_text).add_argument("user")
    device = commands.add_parser("device", help="管理同一账号的命名设备令牌")
    actions = device.add_subparsers(dest="device_action", required=True)
    for name, help_text in [("list", "查看设备名和状态"), ("issue", "签发新设备"),
                            ("rotate", "换发已有设备"), ("revoke", "停用一台设备")]:
        action = actions.add_parser(name, help=help_text)
        action.add_argument("user")
        if name != "list":
            action.add_argument("label", help="本账号内唯一的设备名称")
    commands.add_parser("users", help="列出用户、授权模型与并发额度")
    usage = commands.add_parser("usage", help="只读汇总本机账号推理用量")
    usage.add_argument("--user", help="仅查询此账号，默认查询全部账号")
    usage.add_argument("--days", type=int, default=30, help="UTC 日期数，1 到 365，默认 30")
    usage.add_argument("--through", type=report_date, help="包含的最后一天，默认 UTC 今天")
    usage.add_argument("--json", action="store_true", help="输出带覆盖状态的 JSON")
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
    serve.add_argument("--import-max-mib", type=int, default=256, help="单份会话或记忆导入上限（MiB）")
    args = parser.parse_args()
    if args.command == "serve":
        import uvicorn
        from .gateway import create_app
        if (not 1 <= args.port <= 65535 or not 1 <= args.backend_port <= 65535
                or args.port == args.backend_port or args.idle_seconds < 0):
            parser.error("请指定不同的有效端口和非负空闲秒数")
        if args.import_max_mib < 1:
            parser.error("--import-max-mib 应为正整数")
        app = create_app(idle=args.idle_seconds, backend_port=args.backend_port, import_max_mib=args.import_max_mib)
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
        if args.command == "usage":
            report = admin_usage(manager_root(), args.days, args.through, args.user)
            if args.json:
                print(json.dumps(report, ensure_ascii=False))
            else:
                print_usage(report)
            if not report["complete"]:
                parser.exit(3)
            return
        accounts = Accounts()
        if args.command == "users":
            for user in accounts.list_users():
                models = user["models"]
                print(user["name"], "启用" if user["enabled"] else "已撤销",
                      "all" if models is None else ",".join(models) or "none",
                      user["concurrency"], sep="\t")
        elif args.command == "device":
            if args.device_action == "list":
                for item in accounts.list_devices(args.user):
                    print(item["label"], "启用" if item["enabled"] else "已撤销", sep="\t")
            elif args.device_action == "revoke":
                if not accounts.revoke_device(args.user, args.label):
                    parser.exit(1, "设备没有有效令牌\n")
            else:
                print(accounts.issue_device(args.user, args.label, rotate=args.device_action == "rotate"))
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
